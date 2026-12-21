"""Seller inventory controls. Physical approval and storefront media stay gated."""
from __future__ import annotations

import hashlib
import json
import os
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from .access_control import is_founder, require_owner_portal_request
from .auth import AuthenticatedUser, require_user
from .catalogue_artwork import browse_reference_image, reference_thumbnail
from .language import clean_language
from .recognition_games import SYSTEM_BY_GAME
from .channel_sync_wakeup import request_shopify_sync
from .inventory_display_groups import display_key_sql
from .db import user_connection
from .inventory_sale_intent import change_inventory_sale_intent
from .recognition_images import _trusted_reference_url
from .schemas import InventorySaleIntentChange
from .grading_worth import BASIS_LABEL, add_grading_checks, policy_from
from .settings import get_settings
from .seller_inventory_policy import sealed_seller_candidate, ebay_preparation
from .physical_state import CARD_CONDITIONS, validate_physical_state
from .comic_identity import BOOK_CONDITIONS
from .manual_collectible_identity import FIGURE_CONDITIONS
from .inventory_reference_values import add_shared_reference_values
from .drop_rate_estimate_display import add_to_inventory_items
from .inventory_reference_media import add_shared_inventory_media, is_graded_item
from . import slab_display
from .book_research import add_saved_book_artwork
from .media_resolver import resolve_storefront_media
from .shopify_completeness import shipping_profile_key
from .shopify_pipeline import push_listing_price_now
from .listing_shipping import ensure_listing_profile, missing_shipping_profile
from .postage_profiles import seller_postage

router = APIRouter(prefix="/api/v1/owner/inventory", tags=["owner-inventory"])
ACTIVE = {"DRAFT", "INSPECTION", "APPROVED"}
GAME_CASE = "case r.system_code " + " ".join(
    "when '" + system + "' then '" + game.replace("'", "''") + "'"
    for game, system in SYSTEM_BY_GAME.items()) + " else r.system_code end"

# A source must identify the exact printing, not merely share a card number or
# set. These images are private collection references, never publication media.
REFERENCE_ART_SQL = f"""
select p.id,p.language as catalogue_language,array_agg(distinct art.url) filter(where nullif(btrim(art.url),'') is not null) as urls,
 (select pr.attributes->>'reference_key' from tcg.catalogue_product_profiles pr
   where pr.catalogue_id=p.id and pr.system_code='SPORTS_CARDS'
     and pr.attributes->>'reference_provider'='sportscardchecklist') as football_reference_key
from tcg.catalogue_products p
left join lateral (
 select r.image_url as url from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 where p.product_type='CARD' and p.game=({GAME_CASE}) and r.language=p.language
   and p.variant=r.provider_id and p.name=r.name and p.set_name=s.name
   and p.card_number=r.card_number and p.rarity=coalesce(nullif(r.rarity,''),'Unknown')
 union
 select r.image_url from tcg.provider_catalogue_mappings m
 join tcg.reference_cards r on m.source_provider=r.provider and m.system_code=r.system_code
   and m.provider_language=r.language and m.provider_id=r.provider_id
 where m.catalogue_id=p.id and p.product_type='CARD' and p.game=({GAME_CASE}) and r.language=p.language
   and m.provider_entity_type='CARD_PRINTING' and m.provider_variant_key in ('',p.variant) and m.match_status='VERIFIED'
 union
 select r.image_url from tcg.reference_sealed_products r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 where p.product_type='SEALED' and p.game=({GAME_CASE}) and p.variant=r.provider_id and p.name=r.name and p.set_name=s.name
   and (p.language=r.language or r.language='Unknown') and p.rarity=r.product_type
 union
 select pr.attributes->>'inventory_reference_image_url' from tcg.catalogue_product_profiles pr
 where pr.catalogue_id=p.id and pr.identity_status='VERIFIED'
   and pr.attributes->'inventory_reference_identity'=jsonb_build_object(
     'name',p.name,'set_name',p.set_name,'variant',p.variant,'language',p.language,'product_type',p.product_type)
) art on true
where p.id=any($1::uuid[]) group by p.id
"""


def japanese_stand_in_enabled() -> bool:
    """The same switch as the scanner's (recognition.japanese_stand_in_enabled): off by default."""
    import os  # noqa: PLC0415
    return (os.getenv("TCG_JAPANESE_STAND_IN_PICTURE_ENABLED") or "").strip().casefold() in {"1", "true", "yes", "on"}


# 12 Dec 2026 (owner's delegation, via the lead): an English One Piece card with no English picture anywhere shows the
# Japanese base printing of its number on the collection screen, labelled "Japanese version shown". Kept in its own
# fields (stand_in_*), never in reference_image_url, so nothing that builds listing pictures can pick it up.
STAND_IN_SQL = r"""
select p.id, r.image_url
  from tcg.catalogue_products p
  join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id and pr.system_code='ONE_PIECE_CARD_GAME'
  join lateral (
      select r.image_url from tcg.reference_cards r
       where r.system_code='ONE_PIECE_CARD_GAME' and r.language='Japanese' and r.image_url like 'https://%'
         and upper(btrim(r.card_number))=upper(btrim(p.card_number)) and r.provider_id=upper(btrim(p.card_number))
       order by r.provider limit 1) r on true
 where p.id=any($1::uuid[]) and p.product_type='CARD' and lower(coalesce(p.language,''))='english'
   and coalesce(p.variant,'') || ' ' || coalesce(p.name,'') || ' ' || coalesce(p.rarity,'')
       !~* '(parallel|alternate|alt[ .-]?art|\ysp\y|manga|_p[0-9])'
"""


async def add_japanese_stand_in(connection, raw_items) -> None:
    if not japanese_stand_in_enabled():
        return
    for item in raw_items:
        item.pop("stand_in_image_path", None)
        item.pop("stand_in_language", None)
    wanted = [item for item in raw_items if item.get("catalogue_id") and item.get("id") and not item.get("reference_image_path")]
    if not wanted:
        return
    rows = await connection.fetch(STAND_IN_SQL, list({item["catalogue_id"] for item in wanted}))
    found = {row["id"] for row in rows if _trusted_reference_url(row["image_url"])}
    for item in wanted:
        if item["catalogue_id"] in found:
            item["stand_in_image_path"] = f"/api/v1/owner/inventory/{item['id']}/reference-image?stand_in=japanese"
            item["stand_in_language"] = "Japanese"


async def japanese_stand_in_url(connection, catalogue_id) -> str | None:
    if not japanese_stand_in_enabled() or not catalogue_id:
        return None
    rows = await connection.fetch(STAND_IN_SQL, [catalogue_id])
    url = rows[0]["image_url"] if rows else None
    return url if url and _trusted_reference_url(url) else None


def _football_language(item) -> bool:
    """The checklist is English; a copy recorded in another language never shows its picture."""
    return clean_language(item.get("language")) in (None, "English")


async def add_football_artwork(connection, raw_items, linked_ids=None) -> None:
    """A football card added from the checklist shows our copy of exactly that card's picture.

    Only the path is set (never ``reference_image_url``, which listing pictures read: they take
    the football picture through stock_listing_image, from our stored copy). In a list the path
    is offered only once our copy exists; a single item (the item screen) may copy it on demand.
    """
    wanted = [item for item in raw_items if item.get("catalogue_id") and item.get("id")
              and (linked_ids is None or item["catalogue_id"] in linked_ids)
              and not item.get("reference_image_path") and _football_language(item)]
    if not wanted:
        return
    from .football_checklist_api import linked_pictures
    pictures = await linked_pictures(connection, [item["catalogue_id"] for item in wanted])
    from .football_cardsight_live import LiveConfig
    live = LiveConfig.from_env()
    for item in wanted:
        picture = pictures.get(item["catalogue_id"])
        if picture and (picture["copied"] or len(raw_items) == 1):
            item["reference_image_path"] = f"/api/v1/owner/inventory/{item['id']}/reference-image"
        elif (not picture and live.pictures and live.api_key
              and (len(raw_items) == 1 or live.grid_pictures)):
            # No checklist picture: CardSight's picture of exactly this card is tried when the item
            # is shown (football_cardsight_api.inventory_picture). Never a listing picture.
            item["reference_image_path"] = f"/api/v1/owner/inventory/{item['id']}/reference-image"


async def add_reference_artwork(connection, items, *, football: bool = True):
    for item in items:
        item.pop('reference_image_url', None)
        item.pop('reference_image_path', None)
    # Catalogue artwork and book covers never depict a graded physical copy.
    raw_items = [item for item in items if not is_graded_item(item)]
    ids = list({item["catalogue_id"] for item in raw_items if item.get("catalogue_id")})
    if not ids:
        return items
    rows = await connection.fetch(REFERENCE_ART_SQL, ids)
    by_id = {row["id"]: dict(row) for row in rows}
    for item in raw_items:
        artwork = by_id.get(item.get("catalogue_id"), {})
        urls = artwork.get("urls") or []
        physical_language = clean_language(item.get("language"))
        catalogue_language = clean_language(artwork.get("catalogue_language"))
        item.pop("reference_image_url", None)
        item.pop("reference_image_path", None)
        if physical_language and catalogue_language and physical_language != catalogue_language:
            continue
        # Conflicting references remain unavailable; do not guess the picture.
        if len(urls) == 1 and _trusted_reference_url(urls[0]):
            item["reference_image_url"] = urls[0]
            item["reference_image_path"] = f"/api/v1/owner/inventory/{item['id']}/reference-image"
    linked = {cid for cid, row in by_id.items() if row.get("football_reference_key")}
    if football and linked:   # only football cards linked to the checklist (football_checklist_api)
        await add_football_artwork(connection, raw_items, linked)
    await add_japanese_stand_in(connection, raw_items)
    await add_saved_book_artwork(connection, raw_items)
    return items


DETAIL_SQL = """
select i.id,i.inventory_code,i.catalogue_id,i.version,i.status,i.sale_intent,
 i.condition,i.seal_status,i.grading_company,i.grade,i.certificate_number,i.condition_review_status,
 to_jsonb(i)->'source_record'->'slab_verification' as slab_verification,
 o.owner_type,p.language as catalogue_language,pr.identity_status as catalogue_identity_status,
 pr.attributes->'sports_card' as sports_card,pr.attributes->'figure_details' as figure_details,
 pr.attributes->>'identity_source' as identity_source,
 coalesce(i.language,p.language) as language,i.store_price_minor,i.market_value_minor,
 case when p.product_type='COMIC' then i.acquisition_cost_minor else null end as comic_acquisition_cost_minor,
 to_jsonb(i)->'source_record'->'comic_listing_preparation' as comic_listing_preparation,
 i.recommended_retail_minor,i.pricing_updated_at,p.product_type,p.game,p.name,p.set_name,
 p.card_number,p.variant,p.rarity,
 i.identity_confirmed as identity_ready,
 (i.acquisition_cost_minor is not null) as cost_recorded,
 (i.storage_location_id is not null) as location_recorded,
 (i.storage_location_id is not null) as intake_ready,
 (select count(distinct m.side)=2 from tcg.media_assets m
   where m.owner_id=i.owner_id and m.inventory_id=i.id and m.scope='INVENTORY_ITEM'
     and m.media_kind='IMAGE' and m.side in ('FRONT','BACK')
     and m.rights_tier='FIRST_PARTY_CAPTURE'
     and m.source_type in ('FOUNDER_UPLOAD','CONSIGNOR_UPLOAD')
     and ((coalesce(i.grade,'')='' and coalesce(i.grading_company,'')='')
       or m.capture_context='GRADED_SLAB')
     and m.rights_status='VERIFIED' and m.approval_status='APPROVED'
     and m.shopify_file_status='READY' and m.shopify_cdn_url is not null
     and m.source_status='ACTIVE' and m.revoked_at is null) as ebay_photos_ready,
 exists(select 1 from tcg.shopify_shipping_profiles sp where sp.owner_id=i.owner_id
   and sp.active and sp.profile_key=case when coalesce(i.grade,'')<>'' or coalesce(i.grading_company,'')<>''
     then 'GRADED_CARD' else 'RAW_CARD' end) as ebay_shipping_ready,
 (select ps.evidence->>'method' from tcg.pricing_snapshots ps
   where ps.id=i.latest_pricing_snapshot_id and ps.owner_id=i.owner_id
     and ps.inventory_id=i.id and ps.catalogue_id=i.catalogue_id) as pricing_method,
 (select l.sync_state from tcg.shopify_inventory_links l
   where l.inventory_id=i.id and l.owner_id=i.owner_id and not l.test_mode
   order by l.last_synced_at desc limit 1) as shopify_state,
 -- TCGplayer / football checklist stock pictures are shown only from Shopify's copy (made from our
 -- stored copy), never by their source address (stock_listing_image.COPY_SOURCES).
 (select coalesce(nullif(m.shopify_cdn_url,''),case when m.public_source_url ~
     '^https://(tcgplayer-cdn[.]tcgplayer[.]com|stock-photos[.]gletech[.]com)/' then null
     else m.public_source_url end) from tcg.media_assets m
   where ((m.scope='INVENTORY_ITEM' and m.inventory_id=i.id and m.owner_id=i.owner_id
           and m.rights_tier='FIRST_PARTY_CAPTURE')
       or (m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT') and m.inventory_id is null
           and m.catalogue_id=i.catalogue_id and m.rights_tier='STOREFRONT_ALLOWED'
           and lower(btrim(coalesce(m.media_language,'')))=lower(btrim(coalesce(i.language,p.language,'')))
           and lower(btrim(coalesce(m.media_variant,'')))=lower(btrim(coalesce(p.variant,'')))))
     and m.side='FRONT' and m.media_kind='IMAGE' and m.approval_status='APPROVED'
     and m.rights_status='VERIFIED' and m.source_status='ACTIVE' and m.revoked_at is null
   order by (m.inventory_id=i.id) desc,m.approved_at desc nulls last,m.id limit 1) as image_url
from tcg.inventory_items i join tcg.catalogue_products p on p.id=i.catalogue_id
join tcg.owners o on o.id=i.owner_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
where i.id=$1 and i.owner_id=$2
"""

COPIES_SQL = f"""
select c.id,c.inventory_code,c.status,c.version,c.sale_intent
from tcg.inventory_items i
join tcg.catalogue_products p on p.id=i.catalogue_id
join tcg.inventory_items c on c.owner_id=i.owner_id and c.catalogue_id=i.catalogue_id
  and ({display_key_sql('c')})=({display_key_sql('i')})
where i.id=$1 and i.owner_id=$2
order by c.created_at,c.id
"""


def public_collectible_identity(item):
    """Keep typed edition details, excluding submitter IDs and private metadata."""
    fields = {
        "sports_card": ("sport", "league", "release_year", "season", "manufacturer", "set_name",
                        "subject_name", "team", "card_number", "parallel", "print_run"),
        "figure_details": ("manufacturer", "franchise", "character", "product_line", "edition",
                           "scale", "release_year", "manufacturer_sku", "barcode_gtin"),
    }
    for name, allowed in fields.items():
        values = item.pop(name, None)
        if isinstance(values, str):
            try:
                values = json.loads(values)
            except (TypeError, ValueError):
                values = None
        expected_type = "FIGURE" if name == "figure_details" else "CARD"
        if isinstance(values, dict) and item.get("product_type") == expected_type:
            item[name] = {key: values[key] for key in allowed if key in values
                          and isinstance(values[key], (str, int)) and not isinstance(values[key], bool)}
    if item.get("identity_source") != "SELLER_ENTERED":
        item.pop("identity_source", None)
    return item


def approval_blockers(item):
    missing = []
    if not item.get("identity_ready") and not sealed_seller_candidate(item):
        missing.append("Drop Rate selling review: confirm the exact printing before publication")
    if not item.get("location_recorded") and not sealed_seller_candidate(item):
        missing.append("Storage / dispatch location needs recording by Drop Rate")
    if not item.get("language"):
        missing.append("Product language")
    if not item.get("store_price_minor") or item["store_price_minor"] < 100:
        missing.append("A selling price of at least £1")
    if item["product_type"] in {"CARD", "COMIC"}:
        if not ((item.get("grading_company") and item.get("grade")) or item.get("condition")):
            missing.append("Book condition or grade" if item["product_type"] == "COMIC" else "Card condition or grade")
    elif item["product_type"] == "FIGURE":
        if item.get("condition") not in FIGURE_CONDITIONS:
            missing.append("Figure condition")
    elif not item.get("seal_status"):
        missing.append("Seal status")
    if item.get("product_type") == "COMIC":
        for reason in item.get("shopify_media_blockers") or []:
            missing.append(f"Shopify media: {reason}")
        if item.get("shopify_shipping_ready") is False:
            missing.append(f"Drop Rate must configure shipping profile {item['shopify_shipping_profile_key']}")
    elif not item.get("image_url"):
        missing.append("Catalogue image is being prepared" if sealed_seller_candidate(item) else "Listing image approval / preparation (separate from collection artwork)")
    return missing


GRADING_ITEMS_SQL = """
select i.id,i.inventory_code,i.catalogue_id,i.status,i.sale_intent,i.condition,i.seal_status,
 i.grading_company,i.grade,coalesce(i.language,p.language) as language,p.language as catalogue_language,
 i.store_price_minor,i.recommended_retail_minor,p.product_type,p.game,p.name,p.set_name,p.card_number,
 p.variant,p.rarity
 from tcg.inventory_items i join tcg.catalogue_products p on p.id=i.catalogue_id
 where i.owner_id=$1 and i.status in ('DRAFT','INSPECTION','APPROVED')
  and i.grading_company is null and p.product_type='CARD'
 order by i.id limit 3000
"""
_GRADING_ORDER = ("WORTH_GRADING", "ONLY_IF_FLAWLESS", "OUT_OF_DATE", "RAW_VALUE_UNKNOWN",
                  "PRINTING_UNSUPPORTED", "NOT_WORTH_IT", "NO_GRADED_LISTINGS", "NOT_CHECKED")


@router.get("/grading-candidates")
async def grading_candidates(request: Request,
                             user: Annotated[AuthenticatedUser, Depends(require_user)],
                             access: Annotated[dict, Depends(require_owner_portal_request)],
                             include_all: bool = False):
    """This owner's raw cards with the worth-grading band, numbers and evidence.

    Read-only. It flags cards; it never withdraws, re-prices or changes one.
    By default only cards worth a look are listed; ``include_all`` adds the rest.
    """
    settings = get_settings()
    policy = policy_from(settings)
    assumptions = {key: policy[key] for key in
                   ("grading_cost_minor", "selling_fee_bps", "asking_discount_bps", "min_profit_minor")}
    if not settings.grading_check_enabled:
        return {"enabled": False, "basis_label": BASIS_LABEL, "assumptions": assumptions,
                "counts": {}, "items": []}
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        items = [dict(row) for row in await connection.fetch(GRADING_ITEMS_SQL, access["owner_id"])]
        await add_shared_reference_values(connection, items)
        await add_grading_checks(connection, items, settings)
    checked = [item for item in items if item.get("grading_check")]
    counts: dict[str, int] = {}
    for item in checked:
        band = item["grading_check"]["band"]
        counts[band] = counts.get(band, 0) + 1
    shown = [item for item in checked
             if include_all or item["grading_check"]["band"] in ("WORTH_GRADING", "ONLY_IF_FLAWLESS", "OUT_OF_DATE")]
    shown.sort(key=lambda item: (_GRADING_ORDER.index(item["grading_check"]["band"]),
                                 -(item["grading_check"]["psa10_gain_minor"] or 0), str(item["id"])))
    keep = ("id", "inventory_code", "catalogue_id", "status", "sale_intent", "name", "set_name", "card_number",
            "variant", "language", "game", "store_price_minor", "grading_check")
    return jsonable_encoder({"enabled": True, "basis_label": BASIS_LABEL, "assumptions": assumptions,
                             "counts": counts, "items": [{key: item.get(key) for key in keep} for item in shown]})


@router.get("/{inventory_id:uuid}")    # a UUID only: "/photo-actions" and other words reach their own routes
async def details(inventory_id: UUID, request: Request,
                  user: Annotated[AuthenticatedUser, Depends(require_user)],
                  access: Annotated[dict, Depends(require_owner_portal_request)]):
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        row = await connection.fetchrow(DETAIL_SQL, inventory_id, access["owner_id"])
        if row is None:
            raise HTTPException(404, "Inventory item not found")
        item = public_collectible_identity(dict(row))
        if item["product_type"] == "FIGURE":
            item["postage"] = seller_postage(shipping_profile_key(row))
        if item["product_type"] == "COMIC":
            # The seller sees the same physical-copy media and shipping gates
            # the Shopify publisher enforces, before requesting another sync.
            # Only this owner's exact copy is queried; catalogue cover art is
            # not allowed to stand in for a printing-specific physical photo.
            media = await connection.fetch("""select * from tcg.media_assets
                where owner_id=$1 and inventory_id=$2 and scope='INVENTORY_ITEM'
                order by created_at,id limit 50""",access["owner_id"],inventory_id)
            item["comic_photos"] = [{
                "id": str(asset["id"]), "side": asset["side"],
                "approval_status": asset["approval_status"],
                "shopify_file_status": asset["shopify_file_status"],
                "photo_url": asset["shopify_cdn_url"] if asset["shopify_file_status"] == "READY" else None,
                "retake_reason": asset["revocation_reason"] if asset["approval_status"] == "REJECTED" else None,
                "created_at": asset["created_at"],
            } for asset in media]
            item["shopify_media_blockers"] = resolve_storefront_media(
                item,[dict(asset) for asset in media])["blockers"]
            profile_key = shipping_profile_key(item)
            item["shopify_shipping_profile_key"] = profile_key
            item["shopify_shipping_ready"] = await missing_shipping_profile(
                connection, access["owner_id"], item) is None
            item["postage"] = seller_postage(profile_key)
            book = await connection.fetchrow("""select b.*,i.notes from tcg.comic_printing_details b
                join tcg.inventory_items i on i.catalogue_id=b.catalogue_id
                where i.id=$1 and i.owner_id=$2""", inventory_id, access["owner_id"])
            item["comic_printing"] = dict(book) if book else None
            if book:
                attributes = book["attributes"]
                if isinstance(attributes, str):
                    attributes = json.loads(attributes)
                item["comic_printing"]["attributes"] = {key: attributes.get(key) for key in ("publisher", "book_format")}
        item["approval_blockers"] = approval_blockers(item)
        item["ebay_preparation"] = ebay_preparation(item)
        await add_reference_artwork(connection, [item])
        await add_shared_inventory_media(connection, [item])
        await add_shared_reference_values(connection, [item])
        # Display only (TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED): never a sell or listing prefill.
        await add_to_inventory_items(connection, [item])
        # Football copies: their printing's figure, display only (TCG_FOOTBALL_PRICES_DISPLAY_ENABLED).
        from .football_prices import add_to_held_items
        await add_to_held_items(connection, [item])
        await add_grading_checks(connection, [item], getattr(request.app.state, "settings", None))
        # 21 Dec 2026 (slab_display.py, both switches default off): a slab with no real photo is
        # drawn as one, and a raw card offers "see it as PSA 10". Display only.
        await slab_display.add_slab_illustrations(connection, [item])
        await slab_display.add_grade_choices(connection, [item])
        copies = await connection.fetch(COPIES_SQL, inventory_id, access["owner_id"])
    item["seller_approval_available"] = sealed_seller_candidate(item)
    item["is_consignment"] = access.get("owner_type", item.get("owner_type")) == "CONSIGNOR"
    for key in ("owner_type", "catalogue_language", "catalogue_identity_status"):
        item.pop(key, None)
    item.pop("identity_ready", None)
    item.pop("intake_ready", None)
    settings = get_settings()
    item["shopify_sync_enabled"] = settings.shopify_seller_sync_enabled and settings.shopify_publish_enabled
    return jsonable_encoder({"item": item, "copies": [dict(row) for row in copies]})


@router.get("/{inventory_id}/reference-image")
async def reference_image(inventory_id: UUID, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)],
                          access: Annotated[dict, Depends(require_owner_portal_request)],
                          stand_in: Literal["japanese"] | None = None,
                          slab_illustration: Literal["1"] | None = None):
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        row = await connection.fetchrow("""select i.id,i.catalogue_id,i.language,p.product_type,
            i.grading_company,i.grade,i.certificate_number
            from tcg.inventory_items i join tcg.catalogue_products p on p.id=i.catalogue_id
            where i.id=$1 and i.owner_id=$2""",
                                        inventory_id, access["owner_id"])
        if row is None:
            raise HTTPException(404, "Inventory item not found")
        item = dict(row)
        await add_reference_artwork(connection, [item], football=False)
        stand_in_url = football = None
        # 21 Dec 2026: the card art behind a drawn slab (slab_display.py; switch default off).
        # Asked for by name only, for a graded card; it never becomes reference_image_url.
        illustration_url = (await slab_display.illustration_art_url(connection, item)
                            if slab_illustration == "1" and is_graded_item(item) else None)
        if not item.get("reference_image_url") and stand_in == "japanese" and not is_graded_item(item):
            stand_in_url = await japanese_stand_in_url(connection, item.get("catalogue_id"))
        if (not item.get("reference_image_url") and not stand_in_url and not is_graded_item(item)
                and _football_language(item)):
            from .football_checklist_api import exact_linked_picture
            football = await exact_linked_picture(connection, item.get("catalogue_id"))
            if not football:
                # CardSight's picture of exactly this copy's card and parallel (switch default off).
                from .football_cardsight_api import inventory_picture
                response = await inventory_picture(connection, item.get("catalogue_id"))
                if response is not None:
                    return response
    if football:
        # Our stored copy of exactly this card's checklist picture (copied now if this is the
        # first look); never the provider's address.
        from .football_checklist_api import copy_picture
        data = await copy_picture(request.app.state.db_pool, user.user_id, request.state.request_id,
                                  football["key"])
        if data is None:
            raise HTTPException(404, "No exact reference image is available")
        return Response(data, media_type="image/webp", headers={
            "Cache-Control": "private, max-age=300", "Vary": "Authorization",
            "X-Drop-Rate-Image": "REFERENCE_ONLY", "X-Content-Type-Options": "nosniff"})
    if not item.get("reference_image_url") and not stand_in_url and not illustration_url:
        raise HTTPException(404, "No exact reference image is available")
    payload, failure = await browse_reference_image(
        item.get("reference_image_url") or stand_in_url or illustration_url, size="grid",
                                                    thumbnail_fetch=reference_thumbnail)
    if payload is None:
        # The provider has no usable picture: the same answer as no reference at all (20 Dec 2026).
        if failure is not None and failure.missing:
            raise HTTPException(404, "No exact reference image is available")
        raise HTTPException(502, "Reference image is temporarily unavailable",
                            headers={"Retry-After": str(failure.retry_after if failure else 2)})
    headers = {"Cache-Control": "private, max-age=300", "Vary": "Authorization", "X-Drop-Rate-Image": "REFERENCE_ONLY"}
    if illustration_url and not item.get("reference_image_url"):
        headers["X-Drop-Rate-Image"] = "SLAB_ILLUSTRATION_ART"   # drawn in a slab by the app; never listing media
    if stand_in_url and not item.get("reference_image_url"):
        headers["X-Picture-Language"] = "Japanese"      # the collection labels it "Japanese version shown"
    return Response(payload.data, media_type=payload.content_type, headers=headers)


class VersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, strict=True)


class SellingPrice(VersionRequest):
    store_price_minor: int = Field(ge=100, le=100_000_000, strict=True)


class ListingRequest(SellingPrice):
    condition: str | None = Field(default=None, max_length=80)


class AddCopy(VersionRequest):
    confirmed: Literal[True]


async def locked_item(connection, inventory_id, owner_id):
    row = await connection.fetchrow("select * from tcg.inventory_items where id=$1 and owner_id=$2 for update",
                                    inventory_id, owner_id)
    if row is None:
        raise HTTPException(404, "Inventory item not found")
    return dict(row)


def require_editable(item, version):
    if item["version"] != version:
        raise HTTPException(409, "This copy changed. Refresh its details and try again.")
    if item["status"] not in ACTIVE:
        raise HTTPException(409, "Sold, reserved or withdrawn copies cannot be changed here.")


async def save_selling_price(inventory_id, payload, request, user, access, *, approval_request):
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        item = await locked_item(connection, inventory_id, access["owner_id"])
        # Owner, 7 Dec 2026: a Korean item is never FOR_SALE; the database refuses it (migration
        # 20261207140000) and the API answers 409 with the plain message (main.py).
        require_editable(item, payload.version)
        if approval_request:
            proposed_condition = getattr(payload, "condition", None)
            if proposed_condition is not None:
                if item["status"] not in {"DRAFT", "INSPECTION"}:
                    raise HTTPException(409, "Condition changes on approved stock need Drop Rate review")
                kind = await connection.fetchval("select product_type from tcg.catalogue_products where id=$1", item["catalogue_id"])
                allowed = {"COMIC": BOOK_CONDITIONS, "FIGURE": FIGURE_CONDITIONS}.get(kind, CARD_CONDITIONS)
                if proposed_condition not in allowed:
                    raise HTTPException(422, {"COMIC": "Choose a valid book condition", "FIGURE": "Choose a valid figure condition"}.get(kind, "Choose a valid raw-card condition"))
                try:
                    validate_physical_state(product_type=kind, condition=proposed_condition,
                        seal_status=item.get("seal_status"), grading_company=item.get("grading_company"),
                        grade=item.get("grade"), certificate_number=item.get("certificate_number"))
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            context = await connection.fetchrow(DETAIL_SQL, inventory_id, access["owner_id"])
            if (context and context["product_type"] in {"CARD", "COMIC", "FIGURE"} and not context.get("grading_company")
                    and not (proposed_condition or context.get("condition"))):
                raise HTTPException(422, "Choose the condition for this listing; your item is already saved")
            if context and item["status"] != "APPROVED":
                # Comics, sealed and figures have no Drop Rate default postage;
                # refuse now rather than approve something that can never publish.
                missing = await missing_shipping_profile(connection, access["owner_id"], dict(context))
                if missing is not None:
                    raise HTTPException(422, missing[1])
                await ensure_listing_profile(connection, access["owner_id"], user.user_id, dict(context))
            if context and sealed_seller_candidate(dict(context)):
                if not context["image_url"]:
                    raise HTTPException(422, "The exact catalogue image is being prepared. Your own photo is not required.")
                approval = {"owner_id": str(access["owner_id"]), "catalogue_id": str(item["catalogue_id"]),
                            "actor_user_id": str(user.user_id), "language": context["language"],
                            "name": context["name"], "set_name": context["set_name"], "variant": context["variant"]}
                row = await connection.fetchrow("""update tcg.inventory_items set
                    store_price_minor=$4,status='APPROVED',sale_intent='FOR_SALE',identity_confirmed=true,
                    source_record=coalesce(source_record,'{}'::jsonb) || jsonb_build_object('seller_held_approval',$5::jsonb),
                    version=version+1,updated_at=clock_timestamp()
                    where id=$1 and owner_id=$2 and version=$3
                    returning id,inventory_code,status,sale_intent,version,store_price_minor
                    """, inventory_id, access["owner_id"], payload.version,payload.store_price_minor,json.dumps(approval))
                if row is None:
                    raise HTTPException(409, "Inventory changed. Refresh and try again.")
                result = jsonable_encoder({"item": dict(row), "message": "Approved for Shopify using the catalogue image. Your stock stays with you; automatic sync is queued."})
            else:
                result = None
        else:
            result = None
        if result is None:
            result = await _save_review_price(connection, inventory_id, payload, item, access, approval_request)
    # The price is saved and committed. A card that was already on sale is sent
    # to the shop now instead of waiting for the next background pass.
    await _send_saved_price_to_shop(request, user, access, inventory_id, item, result)
    request_shopify_sync(request)
    return result


# What the seller is told about the shop after changing the price of a card
# that is on sale. ``shop_price`` in the answer carries the key.
SHOP_PRICE_MESSAGES = {
    "UPDATED": "Price saved. The shop shows the new price now.",
    "PENDING": "Price saved. The shop will show it within a few minutes.",
    # Only a card on a listing shared with other copies: one copy's price is never written to it.
    "NOT_UPDATED": "Price saved. The shop still shows the old price.",
}


def _shop_price_push_enabled(settings) -> bool:
    # All three switches: publishing, seller sync, and the automatic pass that
    # retries a failed push. With any of them off nothing changes here.
    return all(getattr(settings, name, False) is True for name in (
        "shopify_publish_enabled", "shopify_seller_sync_enabled", "shopify_auto_sync_enabled"))


async def _send_saved_price_to_shop(request, user, access, inventory_id, before, result) -> None:
    """Push one on-sale listing's new price to Shopify and say truthfully what happened.

    Never raises and never undoes the save. Adds ``shop_price`` and replaces
    ``message`` only when it knows what the shop shows; otherwise the answer
    is exactly what it was before this step existed.
    """

    saved = result.get("item") or {}
    if before.get("status") != "APPROVED" or before.get("sale_intent") != "FOR_SALE":
        return      # not on sale before this change: publication carries the price
    if saved.get("status") != "APPROVED" or saved.get("sale_intent") != "FOR_SALE":
        return
    price = saved.get("store_price_minor")
    if price is None or price == before.get("store_price_minor"):
        return
    if not _shop_price_push_enabled(get_settings()):
        return
    pool = request.app.state.db_pool
    outcome = await push_listing_price_now(
        pool, inventory_id=inventory_id, inventory_version=saved["version"],
        price_minor=price, request_id=request.state.request_id)
    if outcome in SHOP_PRICE_MESSAGES:
        result["shop_price"] = outcome
        result["message"] = SHOP_PRICE_MESSAGES[outcome]


# Mirrors quick_sell.SELLER_CONFIRMATION_LIMIT_MINOR / SELLER_BASIS_UNDER_LIMIT
# (quick_sell imports this module, so the values are repeated, and a test
# pins them together).
SELLER_CONFIRMATION_LIMIT_MINOR = 5_000
SELLER_BASIS_UNDER_LIMIT = "SELLER_CONFIRMED_UNDER_LIMIT"


def seller_confirmed_price_over_limit(item, access, store_price_minor) -> bool:
    """A live card confirmed only by its seller (under £50) may not be re-priced to £50+."""

    if is_founder(access):
        return False
    if os.getenv("TCG_SELLER_LISTING_CHECK_ENABLED", "false").strip().lower() != "true":
        # Plan 18 WP-A, owner decision 29 Nov 2026: no £50 check for sellers.
        return False
    if item.get("status") != "APPROVED" or store_price_minor is None:
        return False
    if int(store_price_minor) < SELLER_CONFIRMATION_LIMIT_MINOR:
        return False
    source = item.get("source_record") or {}
    if isinstance(source, str):
        try:
            source = json.loads(source)
        except ValueError:
            return False
    quick = source.get("quick_sell") if isinstance(source, dict) else None
    return isinstance(quick, dict) and quick.get("identity_basis") == SELLER_BASIS_UNDER_LIMIT


async def _save_review_price(connection, inventory_id, payload, item, access, approval_request):
    if seller_confirmed_price_over_limit(item, access, payload.store_price_minor):
        raise HTTPException(409, "Cards priced at £50 or more are checked by Drop Rate first. "
                                 "Stop selling this card, then sell it again at the new price.")
    target = "INSPECTION" if approval_request and item["status"] == "DRAFT" else item["status"]
    row = await connection.fetchrow("""update tcg.inventory_items
        set store_price_minor=$4,status=$5,sale_intent=$6,condition=coalesce($7::text,condition),version=version+1,updated_at=clock_timestamp()
        where id=$1 and owner_id=$2 and version=$3 returning id,inventory_code,status,sale_intent,version,store_price_minor
        """, inventory_id, access["owner_id"], payload.version, payload.store_price_minor, target,
        "FOR_SALE" if approval_request else item["sale_intent"], getattr(payload, "condition", None) if approval_request else None)
    if row is None:
        raise HTTPException(409, "Inventory changed. Refresh and try again.")
    return jsonable_encoder({"item": dict(row), "message":
    "Your listing request is saved. Drop Rate will review this copy before Shopify publication."
    if approval_request and target != "APPROVED" else "Selling price saved. Approved For Sale stock will sync automatically."})

@router.patch("/{inventory_id}/selling-price")
async def selling_price(inventory_id: UUID, payload: SellingPrice, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)],
                        access: Annotated[dict, Depends(require_owner_portal_request)]):
    return await save_selling_price(inventory_id, payload, request, user, access, approval_request=False)


@router.post("/{inventory_id}/approval-request")
async def approval_request(inventory_id: UUID, payload: ListingRequest, request: Request,
                           user: Annotated[AuthenticatedUser, Depends(require_user)],
                           access: Annotated[dict, Depends(require_owner_portal_request)]):
    # 24-G (4 Dec 2026): cards sell only through the Sell sheet
    # (quick_sell.sell). The old listing form's card path is gone; a page
    # still running the old script is told to refresh. Comics, figures and
    # sealed keep the listing-preparation path below.
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        row = await connection.fetchrow(
            "select * from tcg.inventory_items where id=$1 and owner_id=$2", inventory_id, access["owner_id"])
        kind = None if row is None else await connection.fetchval(
            "select product_type from tcg.catalogue_products where id=$1", row["catalogue_id"])
    if kind == "CARD":
        raise HTTPException(410, CARD_LISTING_FORM_GONE)
    return await save_selling_price(inventory_id, payload, request, user, access, approval_request=True)


CARD_LISTING_FORM_GONE = "Please refresh the page. Cards are now sold with the Sell button."


@router.post("/{inventory_id}/copies", status_code=201)
async def add_copy(inventory_id: UUID, payload: AddCopy, request: Request,
                   user: Annotated[AuthenticatedUser, Depends(require_user)],
                   access: Annotated[dict, Depends(require_owner_portal_request)],
                   idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")]):
    digest = hashlib.sha256(f"seller-copy:{inventory_id}:{payload.version}".encode()).hexdigest()
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        # Serialise retries before checking the shared receipt table.
        await connection.execute("select pg_advisory_xact_lock(hashtextextended($1,0))",
                                 f"seller-copy:{access['owner_id']}:{idempotency_key}")
        receipt = await connection.fetchrow("select payload_hash,response from tcg.request_receipts where owner_id=$1 and request_key=$2",
                                           access["owner_id"], idempotency_key)
        if receipt:
            if receipt["payload_hash"] != digest:
                raise HTTPException(409, "This addition was already used with different details")
            response = receipt["response"]
            return {**(json.loads(response) if isinstance(response, str) else response), "replayed": True}
        item = await locked_item(connection, inventory_id, access["owner_id"])
        require_editable(item, payload.version)
        if item.get("grading_company") or item.get("grade") or item.get("certificate_number"):
            raise HTTPException(422, "Add each graded slab through Scan with its own certificate.")
        new_id = uuid4()
        row = await connection.fetchrow("""insert into tcg.inventory_items(
             id,inventory_code,owner_id,catalogue_id,language,condition,seal_status,
             currency,status,sale_intent,identity_confirmed,intake_request_key,source_record)
             values($1,$2,$3,$4,$5,$6,$7,'GBP','DRAFT','PERSONAL_COLLECTION',false,$8,$9::jsonb)
             on conflict(intake_request_key) do nothing
             returning id,inventory_code,status,sale_intent,version
             """, new_id, f"INV-{new_id.hex.upper()}", access["owner_id"], item["catalogue_id"],
             item["language"], item["condition"], item["seal_status"], idempotency_key,
             json.dumps({"source": "SELLER_QUANTITY", "source_inventory_id": str(inventory_id), "seller_confirmed": True}))
        if row is None:
            raise HTTPException(409, "This addition key is already in use. Refresh before adding another copy.")
        result = jsonable_encoder({"item": dict(row), "replayed": False,
                                   "message": "One copy added. Review and approve it separately before selling."})
        await connection.execute("insert into tcg.request_receipts(owner_id,request_key,payload_hash,response) values($1,$2,$3,$4::jsonb)",
                                 access["owner_id"], idempotency_key, digest, json.dumps(result))
    return result


@router.post("/{inventory_id}/withdraw")
async def withdraw_copy(inventory_id: UUID, payload: VersionRequest, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)],
                        access: Annotated[dict, Depends(require_owner_portal_request)]):
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        item = await locked_item(connection, inventory_id, access["owner_id"])
        if item["status"] == "WITHDRAWN":
            return {"message": "This copy is already withdrawn.", "replayed": True}
        require_editable(item, payload.version)
    # Existing fail-closed allocation and remote withdrawal rules apply before
    # lowering active stock. A failed remote withdrawal remains retryable.
    await change_inventory_sale_intent(inventory_id,
        InventorySaleIntentChange(version=payload.version, sale_intent="PERSONAL_COLLECTION"), request, user)
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        item = await locked_item(connection, inventory_id, access["owner_id"])
        if item["status"] == "WITHDRAWN":
            return {"message": "This copy is already withdrawn.", "replayed": True}
        if item["status"] not in ACTIVE or item["sale_intent"] != "PERSONAL_COLLECTION":
            raise HTTPException(409, "This copy changed during withdrawal. Refresh its details.")
        await connection.execute("""update tcg.inventory_items set status='WITHDRAWN',version=version+1,updated_at=clock_timestamp()
                                  where id=$1 and owner_id=$2 and version=$3""", inventory_id, access["owner_id"], item["version"])
    return {"message": "Copy withdrawn. Its history is retained.", "replayed": False}

