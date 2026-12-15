"""Move held copies off a duplicate catalogue row onto the row already linked to the same printing (15 Dec 2026).

Why: tcg.provider_catalogue_mappings allows one catalogue row per library printing. Where a second,
unlinked row exists for a printing that another row already holds (unlinked_stock_links verdict
PRINTING_LINKED_TO_ANOTHER_ROW), its stock never gets the library price or picture. The owner approved
moving that stock onto the linked row. This module does it one named copy at a time, without
disturbing a live Shopify listing.

What a move must not change, and how each is held:

* identity_confirmed. The trigger inventory_identity_invalidation clears it on any catalogue_id change,
  and these readers then block the copy: shopify_pipeline._test_sync_missing (relist / publish),
  ebay_sales and whatnot_sales listing checks, live_market_refresh.eligibility (no price refresh),
  cardmarket_valuations (no stored value), shopify_pooling / shopify_published_pooling /
  shopify_pool_join (no pooling), media_resolver (asks for a physical photo). The SQL function
  tcg.repoint_copy_to_linked_row restores it only when it was true and records why (method
  SAME_PRINTING_REPOINT: the unique library link proves both rows are that printing; nobody claims to
  have looked at the card again).
* The live Shopify product. Nothing here calls Shopify. A PUBLISHED single-copy product is not
  rewritten by the automatic sync (catalogue_maintenance.SHOPIFY_CANDIDATES takes only unlinked,
  DRAFT, ERROR or quick-sell ARCHIVED links; publish_inventory_to_shopify answers ALREADY_LINKED for a
  PUBLISHED link), and the price sync follows store_price_minor only (tcg.shopify_price_sync_candidates),
  which a move leaves alone. But a relist after archiving, the founder listing / SEO re-sync
  (shopify_seo_resync, scope "listing" or "seo") and the small-picture tool rebuild the title, handle,
  description, tags, SEO text and picture from the catalogue row the copy is on
  (tcg.shopify_publication_context). Since 15 Dec those builders read the card through
  listing_names.listing_view (owner decision "Yes, English titles"). The listing as it is now (today's
  builders on the duplicate row) is compared with the listing the English-name rule builds on the
  linked row. A copy moves when they are equal, or when every difference is only the owner-approved
  English name / set wording: the same bare card name, printing treatment, set, number, finish,
  rarity, language and grade once wording is normalised, and the same picture. Every difference is
  listed (old -> new); anything else (an 'Unknown' finish, a lost or other picture, a lost rarity)
  refuses the copy. The only catalogue write is filling the linked row's rarity when it is blank or
  'Unknown' and the duplicate row states one (a printing's rarity is the printing's, so it is the same
  card); it is audited in the same transaction.

Left as they are, by design: pricing_snapshots are immutable history; the copy's latest snapshot keeps
pointing at the snapshot made on the duplicate row (owner_inventory.pricing_method then shows no method
label until the next pricing run). The product's drop_rate.catalogue_id metafield keeps the duplicate
row's id until the next copy-group sync of the linked row (shopify_copy_groups; no backend reader).

Report: GET  /api/v1/founder/catalogue/library-links/duplicate-row-stock/report   (read only)
Apply:  POST /api/v1/founder/catalogue/library-links/duplicate-row-stock/apply
        {"inventory_codes": ["INV-..."], "confirm": "REPOINT_HELD_COPIES_TO_LINKED_ROW"}
"""
from __future__ import annotations

import json
import logging
from typing import Annotated, Any, Literal, Mapping
from uuid import uuid4

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .media_resolver import DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR, resolve_media
from .settings import get_settings
from .listing_names import LIBRARY_COLUMN, legacy, listing_view
from .one_piece_market import normalized
from .recognition_games import collector_key
from .shopify_completeness import build_shopify_product_plan, product_handle
from .tcg_series import rarity_long_name
from .unlinked_stock_links import load_plan, read_name

logger = logging.getLogger(__name__)

RULE = "DUPLICATE_ROW_REPOINT_20261215"
CONFIRMATION = "REPOINT_HELD_COPIES_TO_LINKED_ROW"
VERDICT = "PRINTING_LINKED_TO_ANOTHER_ROW"
MAX_PER_CALL = 20
HELD_STATUSES = ("APPROVED", "DRAFT", "INSPECTION")
CATALOGUE_FIELDS = ("product_type", "game", "name", "set_name", "card_number", "variant", "rarity", "language")
# Everything a later Shopify rebuild writes from the catalogue row (shopify_completeness).
PLAN_FIELDS = ("title", "descriptionHtml", "category", "vendor", "productType", "tags", "seo",
               "requiredCollections", "metafields", "googleMetafields", "mediaPolicy", "shippingProfileKey")
# The one field that is meant to change: it names the catalogue row.
MOVING_METAFIELDS = {"catalogue_id"}

ITEM_SQL = """select i.*,sl.id as registered_location_id,sl.active as registered_location_active,o.owner_type
from tcg.inventory_items i
join tcg.owners o on o.id=i.owner_id
left join tcg.storage_locations sl on sl.id=i.storage_location_id
where i.inventory_code=any($1::text[])"""
HELD_ON_SQL = """select i.inventory_code from tcg.inventory_items i
where i.catalogue_id=any($1::uuid[]) and i.status=any($2::text[]) order by i.catalogue_id,i.inventory_code"""
ROWS_SQL = "select p.*," + LIBRARY_COLUMN + " from tcg.catalogue_products p where p.id=any($1::uuid[])"
# Same eligibility as tcg.shopify_publication_context's media_assets.
MEDIA_SQL = """select ma.* from tcg.media_assets ma
where ma.approval_status='APPROVED' and ma.rights_status='VERIFIED' and ma.shopify_file_status='READY'
  and ((ma.scope='INVENTORY_ITEM' and ma.inventory_id=any($1::uuid[]))
    or (ma.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT') and ma.catalogue_id=any($2::uuid[])))
order by ma.scope,ma.side,ma.created_at,ma.id"""
LINKS_SQL = """select 'SHOPIFY' as channel,l.inventory_id,l.sync_state as state,l.listing_key,l.shopify_product_gid,
  l.test_mode,l.sold_at,(l.reserved_order_reference is not null or l.reserved_line_reference is not null) as reserved
from tcg.shopify_inventory_links l where l.inventory_id=any($1::uuid[])
union all select 'EBAY',l.inventory_id,l.state,null,null,false,l.sold_at,false
from tcg.ebay_inventory_links l where l.inventory_id=any($1::uuid[])
union all select 'WHATNOT',l.inventory_id,l.state,null,null,false,l.sold_at,false
from tcg.whatnot_inventory_links l where l.inventory_id=any($1::uuid[])
union all select 'POOL',m.inventory_id,m.state,null,null,false,null,false
from tcg.listing_inventory_members m where m.inventory_id=any($1::uuid[])"""
MAPPINGS_SQL = """select m.catalogue_id,m.source_provider,m.provider_id,m.provider_language,m.provider_variant_key,
  m.provider_entity_type,m.match_status,m.id
from tcg.provider_catalogue_mappings m where m.catalogue_id=any($1::uuid[])"""
# tcg_api may not read tcg.audit_events (production grants): moves already made are read through the
# founder-only SECURITY DEFINER function of migration 20261215160000 (15 Dec 2026, live 42501).
DONE_SQL = """select inventory_id as entity_id, from_catalogue_id::text as from_id, to_catalogue_id::text as to_id
from tcg.repointed_copies($1::uuid[])"""
DONE_FUNCTION_SQL = "select to_regprocedure('tcg.repointed_copies(uuid[])') is not null"
APPLY_SQL = "select tcg.repoint_copy_to_linked_row($1,$2,$3,$4,$5::jsonb,$6::jsonb)"


# --- Pure checks ---------------------------------------------------------------------------------

def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _finish(value: object) -> str:
    return _text(value).casefold()


def same_finish(source: object, target: object) -> bool:
    """identity_review._variant_equivalent, and never onto an unknown finish."""
    a, b = _finish(source), _finish(target)
    if b in {"", "unknown"}:
        return False
    return a == b or (a in {"foil", "holofoil"} and b in {"foil", "holofoil"})


def catalogue_view(row: Mapping[str, Any]) -> dict[str, Any]:
    return {field: row.get(field) for field in CATALOGUE_FIELDS}


def as_listed(item: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
    """The item as tcg.shopify_publication_context would give it on catalogue row ``row``."""
    return {**dict(item), "catalogue_id": str(row["id"]), "product_type": row.get("product_type"),
            "game": row.get("game"), "name": row.get("name"), "set_name": row.get("set_name"),
            "card_number": row.get("card_number"), "variant": row.get("variant"), "rarity": row.get("rarity"),
            "catalogue_language": row.get("language"), "library": row.get("library")}


UNKNOWN_RARITY = {"", "unknown"}


def filled_rarity(source: Mapping[str, Any], target: Mapping[str, Any]) -> str | None:
    """The duplicate row's rarity when the linked row has none ('Unknown' or blank), else None."""
    if _finish(target.get("rarity")) in UNKNOWN_RARITY and _finish(source.get("rarity")) not in UNKNOWN_RARITY:
        return _text(source.get("rarity"))
    return None


def _rarity_key(game: object, rarity: object) -> str:
    text = _text(rarity)
    long = rarity_long_name(game, text) if text else ""
    return normalized(long.split(" (")[0] if long else text)


def wording_key(item: Mapping[str, Any]) -> tuple:
    """What a listing says once name and set wording is normalised (owner-approved differences)."""
    view = listing_view(item)
    bare, treatment, _ = read_name(view.get("name"), view.get("card_number"))
    return (normalized(bare), treatment, normalized(view.get("set_name")), collector_key(view.get("card_number")),
            _finish(view.get("variant")).replace("holofoil", "foil"), _rarity_key(view.get("game"), view.get("rarity")),
            _text(view.get("language")), _text(view.get("condition")), _text(view.get("grading_company")),
            _text(view.get("grade")))


def _media_for(item: Mapping[str, Any], row_id: str, media: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    out = []
    for asset in media:
        scope = str(asset.get("scope") or "")
        if scope == "INVENTORY_ITEM" and str(asset.get("inventory_id")) == str(item["id"]):
            out.append(asset)
        elif scope in {"CANONICAL_CARD", "CANONICAL_PRODUCT"} and str(asset.get("catalogue_id")) == row_id:
            out.append(asset)
    return out


def listing_from(item: Mapping[str, Any], media: list[Mapping[str, Any]], *,
                 threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR) -> dict[str, Any]:
    """What a later Shopify rebuild would write for this item (title, handle, text, tags, picture)."""
    plan = build_shopify_product_plan(item, physical_photo_threshold_minor=threshold_minor)
    out = {field: plan.get(field) for field in PLAN_FIELDS}
    out["metafields"] = [m for m in plan.get("metafields") or [] if m.get("key") not in MOVING_METAFIELDS]
    out["handle"] = product_handle(item)
    resolved = resolve_media(item, list(media), channel="SHOPIFY", purpose="LISTING", threshold_minor=threshold_minor)
    out["picture"] = {"complete": bool(resolved.get("complete")),
                      "shopifyFileIds": list(resolved.get("shopifyFileIds") or [])}
    return out


def listing_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{"field": field, "now": before.get(field), "after_move": after.get(field)}
            for field in before if before.get(field) != after.get(field)]


def assess(item: Mapping[str, Any], *, source: Mapping[str, Any] | None, target: Mapping[str, Any] | None,
           verdict: Mapping[str, Any] | None, links: list[Mapping[str, Any]],
           source_mappings: list[Mapping[str, Any]], target_mappings: list[Mapping[str, Any]],
           media: list[Mapping[str, Any]],
           threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR) -> dict[str, Any]:
    """One copy's verdict. Pure. ``verdict`` is the unlinked_stock_links entry of the copy's row."""
    refusals: list[str] = []
    entry: dict[str, Any] = {"inventory_code": item["inventory_code"], "inventory_id": str(item["id"]),
                             "status": item.get("status"), "identity_confirmed": item.get("identity_confirmed"),
                             "version": item.get("version"), "store_price_minor": item.get("store_price_minor"),
                             "from_catalogue_id": str(item["catalogue_id"]),
                             "to_catalogue_id": str(target["id"]) if target else None,
                             "from": catalogue_view(source) if source else None,
                             "to": catalogue_view(target) if target else None, "links": [dict(l) for l in links]}
    if verdict is None or verdict.get("reason") != VERDICT:
        refusals.append("NOT_VERDICT_PRINTING_LINKED_TO_ANOTHER_ROW")
    elif len(verdict.get("linked_rows") or []) != 1 or target is None \
            or str(target["id"]) != str((verdict.get("linked_rows") or [None])[0]):
        refusals.append("TARGET_IS_NOT_THE_ONE_LINKED_ROW")
    if item.get("status") not in HELD_STATUSES:
        refusals.append(f"STATUS_{item.get('status')}")
    by_channel: dict[str, list[Mapping[str, Any]]] = {}
    for link in links:
        by_channel.setdefault(str(link["channel"]), []).append(link)
    if by_channel.get("POOL"):
        refusals.append("POOLED_LISTING_MEMBER")
    if by_channel.get("EBAY"):
        refusals.append("EBAY_LINK")
    if by_channel.get("WHATNOT"):
        refusals.append("WHATNOT_LINK")
    shopify = by_channel.get("SHOPIFY") or []
    if len(shopify) > 1:
        refusals.append("SEVERAL_SHOPIFY_LINKS")
    for link in shopify:
        if (str(link.get("listing_key") or "").startswith("shopify-pool:") or link.get("reserved")
                or link.get("sold_at") or link.get("state") == "SOLD" or link.get("test_mode")):
            refusals.append("SHOPIFY_LINK_POOLED_RESERVED_SOLD_OR_TEST")
    if source_mappings:
        refusals.append("DUPLICATE_ROW_HAS_A_LIBRARY_LINK")
    printing = [m for m in target_mappings if m.get("provider_entity_type") == "CARD_PRINTING"
                and m.get("match_status") == "VERIFIED" and not m.get("provider_variant_key")]
    if target is not None and (len(printing) != 1 or any(
            m.get("match_status") in {"REVIEW", "REJECTED"} for m in target_mappings)):
        refusals.append("TARGET_NOT_LINKED_TO_ONE_PRINTING")
    entry["printing"] = (f'{printing[0]["source_provider"]}:{printing[0]["provider_language"]}:'
                         f'{printing[0]["provider_id"]}' if len(printing) == 1 else None)
    if source is not None and target is not None:
        if source.get("product_type") != "CARD" or target.get("product_type") != "CARD" \
                or source.get("game") != target.get("game"):
            refusals.append("NOT_THE_SAME_GAME_CARD")
        language = target.get("language")
        if (not language or language == "Korean" or (source.get("language") or item.get("language")) != language
                or (item.get("language") and item.get("language") != language)
                or (len(printing) == 1 and printing[0].get("provider_language") != language)):
            refusals.append("LANGUAGE_DIFFERS")
        if not same_finish(source.get("variant"), target.get("variant")):
            refusals.append("FINISH_DIFFERS")
        rarity = filled_rarity(source, target)
        moved = {**dict(target), "rarity": rarity} if rarity else target
        entry["fills_target_rarity"] = rarity
        live = legacy(as_listed(item, source))  # the listing as today's builders made it
        rebuilt = as_listed(item, moved)          # what the English-name rule builds after the move
        before = listing_from(live, _media_for(item, str(source["id"]), media), threshold_minor=threshold_minor)
        after = listing_from(rebuilt, _media_for(item, str(target["id"]), media), threshold_minor=threshold_minor)
        entry["listing_changes"] = listing_changes(before, after)
        entry["listing_title_now"] = before["title"]
        entry["listing_title_after_move"] = after["title"]
        entry["picture_same"] = before["picture"] == after["picture"]
        entry["wording_only"] = wording_key(live) == wording_key(rebuilt)
        if entry["listing_changes"] and not (entry["picture_same"] and entry["wording_only"]):
            refusals.append("LISTING_WOULD_CHANGE_ON_A_LATER_SHOPIFY_REBUILD")
    entry["refusals"] = list(dict.fromkeys(refusals))
    entry["verdict"] = "WOULD_REPOINT" if not entry["refusals"] else "REFUSED"
    return entry


def expected_fingerprint(source: Mapping[str, Any], target: Mapping[str, Any],
                         media: list[Mapping[str, Any]]) -> dict[str, Any]:
    """What tcg.repoint_copy_to_linked_row re-reads before moving (rows + their catalogue pictures)."""
    def canonical(row_id: str) -> list[str]:
        return sorted(str(a["id"]) for a in media if str(a.get("catalogue_id")) == row_id
                      and a.get("scope") in {"CANONICAL_CARD", "CANONICAL_PRODUCT"})
    return {"from": catalogue_view(source), "to": catalogue_view(target),
            "media_from": canonical(str(source["id"])), "media_to": canonical(str(target["id"]))}


# --- Database ------------------------------------------------------------------------------------

def _jsonable(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: (str(v) if k.endswith("id") and v is not None else v) for k, v in dict(row).items()}


async def load_assessments(connection: Any, inventory_codes: list[str] | None = None, *,
                           threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR) -> list[dict[str, Any]]:
    """Assess the named copies, or every held copy on a PRINTING_LINKED_TO_ANOTHER_ROW row. Read only."""
    entries = await load_plan(connection)
    verdicts = {str(e["catalogue_id"]): e for e in entries}
    if inventory_codes is None:
        duplicate_rows = [e["catalogue_id"] for e in entries if e.get("reason") == VERDICT]
        if not duplicate_rows:
            return []
        inventory_codes = [r["inventory_code"] for r in
                           await connection.fetch(HELD_ON_SQL, duplicate_rows, list(HELD_STATUSES))]
    items = [_jsonable(r) for r in await connection.fetch(ITEM_SQL, list(inventory_codes))]
    found = {i["inventory_code"] for i in items}
    out: list[dict[str, Any]] = [{"inventory_code": code, "verdict": "REFUSED", "refusals": ["COPY_NOT_FOUND"]}
                                 for code in inventory_codes if code not in found]
    if not items:
        return out
    item_ids = [i["id"] for i in items]
    done: dict[str, dict[str, Any]] = {}
    if await connection.fetchval(DONE_FUNCTION_SQL):
        done = {str(r["entity_id"]): dict(r) for r in await connection.fetch(DONE_SQL, item_ids)}
    # Before that migration is applied no move is reported as done; a copy already moved is then on its
    # linked row, which is no duplicate, so it is refused (NOT_VERDICT...) and nothing is written.
    targets: dict[str, str | None] = {}
    for item in items:
        record = done.get(item["id"])
        if record and record["to_id"] == item["catalogue_id"]:
            targets[item["id"]] = None
            continue
        rows = (verdicts.get(item["catalogue_id"]) or {}).get("linked_rows") or []
        targets[item["id"]] = rows[0] if len(rows) == 1 else None
    row_ids = sorted({i["catalogue_id"] for i in items} | {t for t in targets.values() if t})
    rows = {str(r["id"]): _jsonable(r) for r in await connection.fetch(ROWS_SQL, row_ids)}
    media = [_jsonable(r) for r in await connection.fetch(MEDIA_SQL, item_ids, row_ids)]
    links: dict[str, list[dict[str, Any]]] = {}
    for row in await connection.fetch(LINKS_SQL, item_ids):
        links.setdefault(str(row["inventory_id"]), []).append(_jsonable(row))
    mappings: dict[str, list[dict[str, Any]]] = {}
    for row in await connection.fetch(MAPPINGS_SQL, row_ids):
        mappings.setdefault(str(row["catalogue_id"]), []).append(_jsonable(row))
    for item in items:
        record = done.get(item["id"])
        if record and record["to_id"] == item["catalogue_id"]:
            out.append({"inventory_code": item["inventory_code"], "inventory_id": item["id"],
                        "verdict": "ALREADY_REPOINTED", "refusals": [], "from_catalogue_id": record["from_id"],
                        "to_catalogue_id": item["catalogue_id"], "identity_confirmed": item["identity_confirmed"]})
            continue
        target_id = targets[item["id"]]
        source, target = rows.get(item["catalogue_id"]), rows.get(target_id) if target_id else None
        entry = assess(item, source=source, target=target, verdict=verdicts.get(item["catalogue_id"]),
                       links=links.get(item["id"], []), source_mappings=mappings.get(item["catalogue_id"], []),
                       target_mappings=mappings.get(target_id, []) if target_id else [], media=media,
                       threshold_minor=threshold_minor)
        if source is not None and target is not None:
            entry["expected"] = expected_fingerprint(source, target, media)
        out.append(entry)
    return out


async def apply_codes(connection: Any, inventory_codes: list[str], *,
                      threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR) -> dict[str, Any]:
    """Move each named WOULD_REPOINT copy, one savepoint each. Never calls Shopify."""
    results = []
    for entry in await load_assessments(connection, inventory_codes, threshold_minor=threshold_minor):
        if entry["verdict"] != "WOULD_REPOINT":
            results.append({key: entry.get(key) for key in (
                "inventory_code", "verdict", "refusals", "listing_changes", "from_catalogue_id", "to_catalogue_id")})
            continue
        evidence = {"rule": RULE, "verdict": VERDICT, "printing": entry["printing"],
                    "listing_checked": "every Shopify rebuild field equal on both rows",
                    "shopify_called": False}
        try:
            async with connection.transaction():
                done = await connection.fetchval(
                    APPLY_SQL, entry["inventory_id"], entry["version"], entry["from_catalogue_id"],
                    entry["to_catalogue_id"], json.dumps(entry["expected"]), json.dumps(evidence))
        except asyncpg.PostgresError as exc:
            results.append({"inventory_code": entry["inventory_code"], "verdict": "REFUSED",
                            "refusals": [str(getattr(exc, "message", "") or exc).split("\n")[0]],
                            "sqlstate": exc.sqlstate})
            continue
        done = json.loads(done) if isinstance(done, (str, bytes)) else dict(done)
        results.append({"inventory_code": entry["inventory_code"], "verdict": done["status"], **done})
        logger.info("DUPLICATE_ROW_REPOINT inventory=%s from=%s to=%s printing=%s", entry["inventory_code"],
                    entry["from_catalogue_id"], entry["to_catalogue_id"], entry["printing"])
    counts: dict[str, int] = {}
    for row in results:
        counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
    return {"mode": "APPLY", "counts": counts, "results": results, "shopify_called": False}


# --- Founder routes ------------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1/founder/catalogue/library-links/duplicate-row-stock", tags=["catalogue"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/report")
async def duplicate_row_stock_report(request: Request,
                                     user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: every held copy on a duplicate row, what a move would do to it and its Shopify listing."""
    request_id = getattr(request.state, "request_id", None) or f"duplicate-row-stock:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = await load_assessments(
            connection, threshold_minor=get_settings().media_physical_photo_threshold_minor)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
    return jsonable_encoder({"mode": "DRY_RUN", "counts": counts, "rows": rows,
                             "apply": {"confirm": CONFIRMATION, "body": "inventory_codes + confirm"},
                             "note": "Nothing was changed and Shopify was not called."})


class RepointApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inventory_codes: list[str] = Field(min_length=1, max_length=MAX_PER_CALL)
    confirm: Literal["REPOINT_HELD_COPIES_TO_LINKED_ROW"]

    @field_validator("inventory_codes")
    @classmethod
    def _codes(cls, value: list[str]) -> list[str]:
        codes = [" ".join(str(code).split()).upper() for code in value]
        if any(not code.startswith("INV-") for code in codes) or len(set(codes)) != len(codes):
            raise ValueError("inventory_codes must be distinct INV- codes")
        return codes


@router.post("/apply")
async def duplicate_row_stock_apply(payload: RepointApply, request: Request,
                                    user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Move the named copies that the report shows as WOULD_REPOINT. Shopify is never called."""
    request_id = getattr(request.state, "request_id", None) or f"duplicate-row-stock-apply:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        return jsonable_encoder(await apply_codes(
            connection, payload.inventory_codes,
            threshold_minor=get_settings().media_physical_photo_threshold_minor))
