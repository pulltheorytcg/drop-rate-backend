"""Account-scoped catalogue browsing. Reference facts never approve physical stock."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from functools import wraps
from urllib.parse import urlencode, urlsplit

import asyncpg

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import english_display
from . import japanese_language_display
from .access_control import current_access_context, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .inventory_intake import (
    create_inventory_intake, _create_inventory_intake,
)
from .physical_state import CARD_CONDITIONS
from .slab_evidence import slab_candidate_rank, slab_candidate_supported
from .recognition_games import SYSTEM_BY_GAME, collector_key
from .reference_market import read_cached_reference_prices
from .regional_catalogue_prices import attach_cached_regional_prices, attach_persisted_cardmarket_prices, regional_prices_for_reference
from .recognition_images import reference_image_bytes
from .recognition_picks import store_slab_candidates_safely
from .catalogue_artwork import browse_reference_image, reference_host, reference_thumbnail, reference_version
from .book_artwork import book_cover_reference
from .catalogue_set_artwork import resolve_set_artwork, artwork_coverage
from .cardtrader_recognition import _cardtrader_image_url
from .schemas import ManualCatalogueCreate, ManualInventoryCreate
from .unlinked_items import UNLINKED_VARIANTS, UNLINKED_VARIANTS_SQL
from .catalogue_display_prices import read_shared_prices, with_shared_price
from .catalogue_price_history import add_reference_history
from .reference_asking_display import add_asking_estimates
from .uk_eu_reference_display import add_uk_eu_estimates
from .drop_rate_estimates import add_drop_rate_estimates
from .book_catalogue import with_book_details
from .catalogue_collectibles import with_collectible_details
from .catalogue_browse_groups import group_predicate, validate_browse_group
from .r2_media import with_signed_mirror
from . import browse_order, browse_pictures, catalogue_r2_live, catalogue_shown_prices, comic_crossover, comic_scope, r2_first_service
from .catalogue_r2_cache import (
    delivery_enabled, price_joins_with_snapshot, read_reference_snapshot, reference_scope,
    source_cte_with_snapshot,
)

router = APIRouter(prefix="/api/v1/catalogue-browser", tags=["catalogue-browser"])
logger = logging.getLogger(__name__)
GAME_BY_SYSTEM = {**{system: game for game, system in SYSTEM_BY_GAME.items()},
                  **r2_first_service.TCG_GAMES}
# A browse family only: printing identities retain their original system.
BROWSE_FAMILIES = {"NARUTO": ("NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY"),
                   "COMICS": ("MARVEL_COMICS", "DC_COMICS", "OTHER_COMICS"),
                   "MANGA": ("MANGA",)}


def one_piece_artwork_url(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return (url.scheme == 'https' and url.netloc in {'en.onepiece-cardgame.com','www.onepiece-cardgame.com','onepiece-cardgame.com'}
            and not url.fragment and re.fullmatch(r'/images/cardlist/card/[A-Za-z0-9_-]+\.(png|webp|jpg|jpeg)',url.path) is not None)


# Reference art remains distinct from approved seller/Shopify photography.
# Provider + game are fixed by the exact database identity, never by client URL.
# Do not relay card marketplace listings or fan-archive scans through this path.
REFERENCE_IMAGE_PROVIDER_HOSTS = {
    ('TCGdex', 'POKEMON_TCG'): frozenset({'assets.tcgdex.net', 'cardtrader.com'}),
    ('Bandai Official', 'DRAGON_BALL_SUPER_MASTERS'): frozenset({'www.dbs-cardgame.com'}),
    ('Bandai Official', 'DRAGON_BALL_SUPER_FUSION_WORLD'): frozenset({'www.dbs-cardgame.com'}),
    ('Naruto Card Game Archive', 'NARUTO_BANDAI_LEGACY'): frozenset({'narutocardgame.gg'}),
    ('Naruto Card Game Archive', 'NARUTO_KAYOU'): frozenset({'narutocardgame.gg'}),
    # Football checklist front pictures (football_checklist.py), copied on demand only.
    ('sportscardchecklist', 'SPORTS_CARDS'): frozenset({'stock-photos.gletech.com'}),
}


def provider_reference_artwork_url(value, provider: str, system_code: str) -> bool:
    from .pokemon_official_artwork import official_image_url
    if (provider, system_code) == ('TCGdex', 'POKEMON_TCG') and official_image_url(value):
        return True
    from .tcgcsv_pokemon_artwork import tcgplayer_image_url
    if (provider, system_code) == ('TCGdex', 'POKEMON_TCG') and tcgplayer_image_url(value):
        # Only the exact TCGplayer product-picture path; the host is not
        # otherwise trusted, and the R2 mirror serves our own copy.
        return True
    if system_code == 'ONE_PIECE_CARD_GAME' and provider in {'Punk Records', 'Bandai Official'}:
        return one_piece_artwork_url(value)
    allowed = REFERENCE_IMAGE_PROVIDER_HOSTS.get((provider, system_code))
    if not allowed or not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.hostname == 'cardtrader.com' and not re.fullmatch(
                r'/uploads/blueprints/image/[0-9]+/[A-Za-z0-9_.()-]+\.(?:png|webp|jpg|jpeg)', parsed.path, flags=re.I):
            return False
        if parsed.hostname == 'stock-photos.gletech.com' and not re.fullmatch(
                r'/Soccer/[0-9]{4}(?:-[0-9]{2})?/[1-9][0-9]{0,9}/front_[1-9][0-9]{0,11}\.jpg', parsed.path):
            return False
        if parsed.hostname == 'narutocardgame.gg':
            directory = 'classic' if system_code == 'NARUTO_BANDAI_LEGACY' else 'kayou'
            if not parsed.path.startswith('/images/'+directory+'/'):
                return False
        return (parsed.scheme == 'https' and parsed.hostname in allowed
                and parsed.port in (None, 443) and parsed.username is None
                and parsed.password is None and not parsed.fragment
                and re.fullmatch(r'/[A-Za-z0-9_./()-]+\.(?:png|webp|jpg|jpeg)', parsed.path, flags=re.I) is not None
                and '..' not in parsed.path.split('/') and not parsed.query)
    except (TypeError, ValueError):
        return False


def with_artwork_path(row):
    item = dict(row)
    mapped = {name: item.pop('mapped_' + name, None) for name in ('provider', 'language', 'provider_id', 'image_url')}
    if (item.get('source_kind') == 'CATALOGUE' and not item.get('display_image_url') and mapped['image_url']
            and provider_reference_artwork_url(mapped['image_url'], mapped['provider'], item.get('system_code'))):
        item['reference_image_path'] = '/api/v1/catalogue-browser/reference-image?' + urlencode({
            'provider': mapped['provider'], 'system_code': item.get('system_code'), 'language': mapped['language'],
            'provider_id': mapped['provider_id'], 'v': reference_version(mapped['image_url'])})
    sealed=item.get('source_kind')=='SEALED_REFERENCE'
    if ((item.get('source_kind') == 'REFERENCE' and provider_reference_artwork_url(
            item.get('image_url'), item.get('provider'), item.get('system_code')))
            or (sealed and _cardtrader_image_url(item.get('image_url')))):
        item['reference_image_path'] = '/api/v1/catalogue-browser/reference-image?' + urlencode({
            **{field:item[field] for field in ('provider','system_code','language','provider_id')},
            'v': reference_version(item['image_url'])})
        if sealed:item['reference_image_path']+='&reference_kind=sealed'
    return item


def set_metadata_only(row):
    """Set navigation never exposes an arbitrary product/card artwork as cover art."""
    result = dict(row)
    for name in ("image_url", "display_image_url", "fallback_image_url",
                 "reference_image_path", "source_kind", "provider_id"):
        result.pop(name, None)
    result["artwork"] = resolve_set_artwork(result)
    return result


def browse_systems(system_code: str) -> list[str]:
    return list(BROWSE_FAMILIES.get(system_code, (system_code,)))


def browse_games(rows) -> list[dict]:
    groups = {}
    for row in rows:
        item = dict(row)
        system = item["system_code"]
        family = next((key for key, members in BROWSE_FAMILIES.items() if system in members), system)
        if family not in groups:
            groups[family] = {"system_code": family, "game": {"NARUTO":"Naruto","COMICS":"Comics","MANGA":"Manga"}.get(family,GAME_BY_SYSTEM.get(system,item["game"])),
                              "languages": set(), "products": 0, "sets": 0}
        group = groups[family]
        group["languages"].update(item["languages"])
        group["products"] += item["products"]
        group["sets"] += item["sets"]
    return [{**group, "languages": sorted(group["languages"])} for group in groups.values()]


async def _r2_first_publications(connection) -> list[dict]:
    """The opt-in path must not touch a new registry while it is disabled."""
    if not r2_first_service.enabled():
        return []
    return [dict(source) for source in await r2_first_service.sources(connection)
            if source.get("active") is True]


def _r2_first_system(publications: list[dict], system_code: str) -> bool:
    # Only an explicitly selected, published system uses this route. Global
    # legacy SQL browsing does not ingest or hydrate a complete new provider.
    return bool(system_code) and any(
        source["system_code"] == system_code for source in publications)


async def _r2_first_reference(connection, key: str) -> dict:
    item = await r2_first_service.resolve(connection, key) if r2_first_service.enabled() else None
    if item is None:
        raise HTTPException(404, "Product is not available in the released catalogue")
    return dict(item)


GAME_CASE = "case r.system_code " + " ".join(
    "when '" + system + "' then '" + game.replace("'", "''") + "'"
    for system, game in GAME_BY_SYSTEM.items()
) + " else r.system_code end"

# Shared reference prices for rows that carry the identity columns of
# `entry_identities` (alias `e`). `entries` applies them to every identity; a
# non-value page applies the same text to the rows it selected. Each price
# table has a primary key on (provider,system_code,language,provider_id), so
# every row keeps exactly one row; catalogue rows match none.
ENTRY_PRICE_COLUMNS = """case when e.source_kind='REFERENCE' then
          coalesce(case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) then m.market_value_minor end,b.market_value_minor)
        when e.source_kind='SEALED_REFERENCE' then
          case when (sm.pricing_updated_at>=now()-interval '7 days' and sm.expires_at>now()) then sm.market_value_minor end
        end as reference_value_minor,
        case when e.source_kind='REFERENCE' then
          case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) and m.market_value_minor is not null
            then m.market_value_high_minor else b.market_value_high_minor end
        when e.source_kind='SEALED_REFERENCE' then
          case when (sm.pricing_updated_at>=now()-interval '7 days' and sm.expires_at>now()) then sm.market_value_high_minor end
        end as reference_value_high_minor,
        case when e.source_kind='REFERENCE' then
          case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) and m.market_value_minor is not null
            then m.pricing_updated_at else coalesce(b.pricing_updated_at,m.pricing_updated_at) end
        when e.source_kind='SEALED_REFERENCE' then sm.pricing_updated_at
        end as reference_pricing_updated_at,
        case when e.source_kind='REFERENCE' then
          case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) and m.market_value_minor is not null then m.quotes
            else coalesce(b.quotes,'[]'::jsonb)||case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) then m.quotes else '[]'::jsonb end end
        when e.source_kind='SEALED_REFERENCE' then
          case when (sm.pricing_updated_at>=now()-interval '7 days' and sm.expires_at>now()) then sm.quotes else '[]'::jsonb end
        else '[]'::jsonb end as market_quotes,
        case when e.source_kind='REFERENCE' then
          (e.provider='TCGdex' and e.system_code='POKEMON_TCG' and e.language in ('English','Japanese')
            and b.market_value_minor is null
            and (m.expires_at is null or m.expires_at<=now() or m.refresh_revision<3))
        else false end as market_refresh_needed"""
ENTRY_PRICE_JOINS = """
 left join tcg.reference_market_prices m
 on e.source_kind='REFERENCE'
 and (m.provider,m.system_code,m.language,m.provider_id)=(e.provider,e.system_code,e.language,e.provider_id)
 and (coalesce(m.quotes->0->>'match_basis','')<>'CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID'
      or e.rarity is not distinct from m.quotes->0->>'reference_rarity')
 and (coalesce(m.quotes->0->>'source','')<>'CARDMARKET_BULK_SINGLES'
      or m.quotes->0->'reference_identity'=jsonb_build_object(
        'name',e.name,'set_id',e.set_id,'card_number',e.card_number,'set_name',e.set_name))
 left join tcg.reference_catalogue_prices b
 on e.source_kind='REFERENCE'
 and (b.provider,b.system_code,b.language,b.provider_id)=(e.provider,e.system_code,e.language,e.provider_id)
 and b.pricing_updated_at>=now()-interval '7 days' and b.expires_at>now()
 -- Derived models and asking-only figures are not sourced market values.
 -- Retain their historical records, not their catalogue value display.
 and b.quotes->0->>'source' not in (
   'DROP_RATE_COMPUTED_MARKET_V1','CARDTRADER_EXPANSION_ASKING',
   'TCGCSV_TCGPLAYER_CATALOGUE')
 and b.quotes->0->'reference_identity'=jsonb_build_object(
   'name',e.name,'set_id',e.set_id,'card_number',e.card_number,'set_name',e.set_name)
 left join tcg.reference_sealed_market_prices sm
 on e.source_kind='SEALED_REFERENCE'
 and (sm.provider,sm.system_code,sm.language,sm.provider_id)=(e.provider,e.system_code,e.language,e.provider_id)"""
# The identity columns of `entry_identities`, in order.
ENTRY_IDENTITY_COLUMNS = ("key,catalogue_id,product_type,system_code,game,name,set_name,set_id,card_number,"
                          "variant,rarity,language,image_url,release_date,provider,provider_id,source_url,source_kind")
# A non-value page: identities, then prices, owner count and ordinal (the
# column order of `entries` plus owned_quantity). product_query fills in the
# sort order and offset between the two halves.
PAGE_PRICED_HEAD = (" select " + ",".join("e." + column for column in ENTRY_IDENTITY_COLUMNS.split(","))
                    + ",\n        " + ENTRY_PRICE_COLUMNS
                    + ",\n        e.owned_quantity,row_number() over(order by ")
PAGE_PRICED_FROM = "\n from selected_page e" + ENTRY_PRICE_JOINS
# The R2 indexed reader supplies its own `entries` for its static shortlist;
# it prices the chosen rows by joining back to that relation instead.
PAGE_JOIN_BACK_HEAD = " select e.*,selected.owned_quantity,row_number() over(order by "
PAGE_JOIN_BACK_FROM = "\n from selected_page selected join entries e on e.key=selected.key"

# Exact provider links or a previously human-selected provider printing can share
# an owned count. Card number/name alone never merges parallels or languages.
SOURCE_CTE = f"""
with reference_base as not materialized (
 select r.provider,r.system_code,r.language,r.provider_id,r.set_id,r.name,
        r.card_number,r.rarity,r.image_url,r.source_url,
        s.name as set_name,s.release_date,{GAME_CASE} as game
 from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id)
 where (s.release_date is null or s.release_date<=current_date)
), links as (
 select r.provider,r.system_code,r.language,r.provider_id,m.catalogue_id
 from reference_base r join tcg.provider_catalogue_mappings m
 on m.source_provider=r.provider and m.system_code=r.system_code
 and m.provider_language=r.language and m.provider_id=r.provider_id
 and m.provider_entity_type='CARD_PRINTING' and m.provider_variant_key='' and m.match_status='VERIFIED'
 left join tcg.catalogue_product_profiles link_profile on link_profile.catalogue_id=m.catalogue_id
 where coalesce(link_profile.system_code,'') not in ('SPORTS_CARDS','FIGURES') or link_profile.identity_status='VERIFIED'
 union
 select r.provider,r.system_code,r.language,r.provider_id,p.id
 from reference_base r join tcg.catalogue_products p
 on p.product_type='CARD' and p.game=r.game and p.name=r.name
 and p.set_name=r.set_name and p.card_number=r.card_number and p.language=r.language
 and p.variant=r.provider_id and p.rarity=coalesce(nullif(r.rarity,''),'Unknown')
 left join tcg.catalogue_product_profiles link_profile on link_profile.catalogue_id=p.id
 where coalesce(link_profile.system_code,'') not in ('SPORTS_CARDS','FIGURES') or link_profile.identity_status='VERIFIED'
), exact_links as (
 select provider,system_code,language,provider_id,(array_agg(catalogue_id))[1] as catalogue_id
 from links group by provider,system_code,language,provider_id having count(distinct catalogue_id)=1
), entry_identities as not materialized (
 -- Identity, display and sort facts only. Shared prices join in `entries`
 -- below, so a page can be chosen first and priced afterwards (1 Dec 2026:
 -- pricing all ~77k entries before sorting took 18-36 s for a 10-row page).
 -- Not materialized: a page's filters must reach these scans (a one-set
 -- page reads that set, not all ~77k identities; 2 Dec 2026).
 select 'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id)) as key,
        l.catalogue_id,'CARD'::text as product_type,r.system_code,r.game,r.name,r.set_name,
        r.set_id,r.card_number,r.provider_id as variant,r.rarity,r.language,r.image_url,
        r.release_date,r.provider,r.provider_id,r.source_url,'REFERENCE'::text as source_kind
 from reference_base r left join exact_links l using(provider,system_code,language,provider_id)
 union all
 select 's:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id)),
        null::uuid,'SEALED'::text,r.system_code,{GAME_CASE},r.name,s.name,r.set_id,
        null::text,r.provider||' sealed '||r.provider_id,r.product_type,r.language,r.image_url,
        s.release_date,r.provider,r.provider_id,r.source_url,'SEALED_REFERENCE'::text
 from tcg.reference_sealed_products r join tcg.reference_sets s using(provider,system_code,language,set_id)
 where s.release_date is null or s.release_date<=current_date
 union all
 select 'c:'||p.id::text,p.id,case when pr.collectible_type='SEALED' then 'SEALED' else p.product_type end,pr.system_code,p.game,p.name,p.set_name,
        coalesce(nullif(pr.set_code,''),p.set_name),p.card_number,p.variant,p.rarity,
        coalesce(p.language,'Unknown'),null::text,pr.release_date,''::text,''::text,null::text,'CATALOGUE'::text
 from tcg.catalogue_products p left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
 where (p.product_type in ('CARD','SEALED','FIGURE') or (p.product_type='COLLECTION' and pr.collectible_type='SEALED')
          or (p.product_type='COMIC' and pr.collectible_type='COMIC'
               and pr.system_code in ('MARVEL_COMICS','DC_COMICS','OTHER_COMICS','MANGA')))
   and (pr.release_date is null or pr.release_date<=current_date)
   and (coalesce(pr.system_code,'') not in ('SPORTS_CARDS','FIGURES') or pr.identity_status='VERIFIED')
   -- Books outside the owner's scope (4 Dec 2026): hidden, never deleted.
   and pr.identity_status is distinct from 'HIDDEN_OUT_OF_SCOPE'
   and p.variant not in {UNLINKED_VARIANTS_SQL}
   -- 7 Dec 2026: Korean rows (only ever twins made from a scan, korean_collection.py) are never offered in search.
   and coalesce(p.language,'') <> 'Korean'
   and not exists(select 1 from exact_links l where l.catalogue_id=p.id)
), entries as (
 -- The conditions are the ones each union branch applied before.
 select e.*,
        {ENTRY_PRICE_COLUMNS}
 from entry_identities e{ENTRY_PRICE_JOINS}
), owned as (
 select i.catalogue_id,count(*)::int as quantity,sum(i.market_value_minor) as owned_value_minor,
        count(*) filter(where i.market_value_minor is null)::int as unknown_values
 from tcg.inventory_items i where i.owner_id=$1 and i.status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
 group by i.catalogue_id
)
"""

# Sets are catalogue records in their own right. Starting from card entries hid
# known sets whose provider checklist is empty, even with ownership set to all.
SET_CTE = SOURCE_CTE + """, entry_sets as (
 select e.system_code,e.set_id,e.set_name,e.language,e.provider,min(e.game) as game,
        max(e.release_date) as release_date,count(*)::int as indexed_count,
        count(*) filter(where o.quantity>0)::int as owned_count,
        sum(o.owned_value_minor) as owned_value_minor,
        coalesce(sum(o.unknown_values),0)::int as unknown_values
 from entries e left join owned o on o.catalogue_id=e.catalogue_id
 group by e.system_code,e.set_id,e.set_name,e.language,e.provider
), set_catalogue as (
 select s.system_code,s.set_id,s.name as set_name,s.language,s.provider,
        coalesce(e.game,s.system_code) as game,s.release_date,
        coalesce(e.indexed_count,0) as indexed_count,
        greatest(coalesce(s.declared_card_count,0),coalesce(e.indexed_count,0)) as card_count,
        coalesce(e.owned_count,0) as owned_count,e.owned_value_minor,
        coalesce(e.unknown_values,0) as unknown_values
 from tcg.reference_sets s left join entry_sets e
   using(system_code,set_id,language,provider)
 where s.release_date is null or s.release_date<=current_date
 union all
 select e.system_code,e.set_id,e.set_name,e.language,e.provider,e.game,e.release_date,
        e.indexed_count,e.indexed_count,e.owned_count,e.owned_value_minor,e.unknown_values
 from entry_sets e where e.provider=''
)
"""

GAMES_SQL = SET_CTE + """
 select system_code,min(game) as game,array_agg(distinct language order by language) as languages,
        sum(indexed_count)::int as products,count(*)::int as sets
 from set_catalogue where system_code is not null group by system_code order by min(game),system_code
"""

SETS_SQL = SET_CTE + """
 , set_page as (
 select *,count(*) over()::int as total_count,
        case when indexed_count=0 then 'UNAVAILABLE'
             when card_count>indexed_count then 'PARTIAL' else 'AVAILABLE' end as checklist_status
 from set_catalogue
 where system_code=any($2::text[]) and ($3='' or language=$3)
   and ($4='' or strpos(lower(set_name),lower($4))>0 or strpos(lower(set_id),lower($4))>0)
 order by release_date desc nulls last,set_name,language,provider,set_id
 limit $5 offset $6
 )
 -- Set tiles deliberately have no card-image fallback. Logos are resolved
 -- separately from verified title-art mappings in the client, not card rows.
 select page.*
 from set_page page
 order by page.release_date desc nulls last,page.set_name,page.language,page.provider,page.set_id
"""

# Only approved canonical media appears in catalogue results. Reference artwork
# remains clearly labelled and is never promoted into storefront media here.
MEDIA_SQL = """
 select coalesce(m.shopify_cdn_url,m.public_source_url) as url,
        mirror.object_key as r2_object_key
 from tcg.media_assets m
 join tcg.catalogue_products media_product on media_product.id=m.catalogue_id
 left join tcg.media_object_mirrors mirror
   on mirror.media_asset_id=m.id and mirror.source_url=m.public_source_url
 where m.catalogue_id=page.catalogue_id
 and m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT') and m.side='FRONT' and m.media_kind='IMAGE'
 and m.approval_status='APPROVED' and m.rights_status='VERIFIED'
 and m.rights_tier='STOREFRONT_ALLOWED' and m.source_status='ACTIVE' and m.revoked_at is null
 -- Same exact-printing guard as media_resolver: never show another finish's or
 -- a definitely different language's art. A product without a recorded
 -- language (the copy's language lives on inventory) is not a mismatch.
 and lower(btrim(coalesce(m.media_variant,'')))=lower(btrim(coalesce(media_product.variant,'')))
 and (nullif(btrim(media_product.language),'') is null
      or lower(btrim(coalesce(m.media_language,'')))=lower(btrim(media_product.language)))
 order by m.approved_at desc nulls last,m.created_at desc,m.id limit 1
"""
# Reference-cache rows are never approved store media. Join only the exact
# current provider printing/source URL, and only after the page is bounded.
REFERENCE_MIRROR_JOIN_SQL = """
left join tcg.reference_image_mirrors reference_mirror
  on page.source_kind='REFERENCE'
 and (reference_mirror.provider,reference_mirror.system_code,
      reference_mirror.language,reference_mirror.provider_id)=
     (page.provider,page.system_code,page.language,page.provider_id)
 and reference_mirror.source_url=page.image_url
 and reference_mirror.status='VERIFIED'
"""
SORTS = {
    "name": "lower(e.name),e.key", "name_desc": "lower(e.name) desc,e.key",
    "newest": "e.release_date desc nulls last,lower(e.name),e.key",
    "oldest": "e.release_date asc nulls last,lower(e.name),e.key",
    "number": "e.card_number nulls last,lower(e.name),e.key",
    "value_desc": "coalesce(v.market_value_minor,e.reference_value_minor) desc nulls last,lower(e.name),e.key",
    "value_asc": "coalesce(v.market_value_minor,e.reference_value_minor) asc nulls last,lower(e.name),e.key",
}

# This is also evaluated separately by the R2 reader, in the same authorised
# snapshot, before applying planner settings needed for large array joins.
REFERENCE_VALUES_SQL = """select p.id,v.* from tcg.catalogue_products p
      left join lateral tcg.catalogue_reference_value_v2(p.id,nullif(p.language,'')) v on p.product_type<>'COMIC' and v.valuation_source='STORED_SNAPSHOT'"""
REFERENCE_VALUES_CTE = 'reference_values as materialized (\n      ' + REFERENCE_VALUES_SQL + '\n    )'


def price_columns(entry: str, shared: bool = False) -> str:
    low = ',d.market_value_minor' if shared else ''
    high = f'coalesce({entry}.reference_value_high_minor,d.market_value_high_minor)' if shared else f'{entry}.reference_value_high_minor'
    basis = ',d.basis_condition' if shared else ''
    stamp = (f"coalesce(v.pricing_updated_at,case when {entry}.reference_value_minor is not null then {entry}.reference_pricing_updated_at end,d.pricing_updated_at,{entry}.reference_pricing_updated_at)"
             if shared else f'coalesce(v.pricing_updated_at,{entry}.reference_pricing_updated_at)')
    source = "when d.shared_price is not null then d.market_value_source" if shared else ''
    display = ',case when v.market_value_minor is null then d.shared_price end as shared_price' if shared else ''
    return f"""coalesce(v.market_value_minor,{entry}.reference_value_minor{low}) as market_value_minor,
        case when v.market_value_minor is null then {high} end as market_value_high_minor,
        coalesce(v.basis_condition,case when {entry}.reference_value_minor is not null
          then case when {entry}.source_kind='SEALED_REFERENCE' then 'Sealed · Cardmarket mixed-language guide'
            when {entry}.market_quotes->0->>'source'='DROP_RATE_COMPUTED_MARKET_V1'
              then 'Raw · Drop Rate internally calculated standard-card value (not sold)'
            when {entry}.market_quotes->0->>'source'='TCGCSV_TCGPLAYER_CATALOGUE'
              then 'Raw · TCGplayer US guide · GBP converted'
            when {entry}.market_quotes->0->>'source'='CARDTRADER_JAPANESE_ASKING'
              then 'Raw · Japanese · CardTrader Japanese-language asking'
            when {entry}.market_quotes->0->>'source'='DROP_RATE_NARUTO_UK_ASKING_V1'
              then coalesce({entry}.market_quotes->0->>'basis','Raw · UK eBay asking')
            when {entry}.market_quotes->0->>'valuation_role'='MIXED_NON_ENGLISH_REFERENCE'
              then 'Raw · Cardmarket Non-English regional guide (Japanese language not verified)'
            when {entry}.market_quotes->0->>'source' in ('CARDMARKET_BULK_SINGLES','CARDMARKET_CATALOGUE','POKEWALLET_POKEMON_CARDMARKET_CATALOGUE') then 'Raw · Cardmarket mixed-language guide'
            else 'Raw · Cardmarket' end end{basis}) as basis_condition,
        {stamp} as pricing_updated_at,
        case when v.market_value_minor is not null then v.valuation_source
             when {entry}.reference_value_minor is not null then case when {entry}.source_kind='SEALED_REFERENCE' then 'CARDMARKET_BULK'
               when {entry}.market_quotes->0->>'source'='TCGCSV_TCGPLAYER_CATALOGUE' then 'TCGCSV_TCGPLAYER_CATALOGUE'
               when {entry}.market_quotes->0->>'source'='CARDTRADER_JAPANESE_ASKING' then 'CARDTRADER_JAPANESE_ASKING'
               when {entry}.market_quotes->0->>'source'='DROP_RATE_NARUTO_UK_ASKING_V1' then 'DROP_RATE_NARUTO_UK_ASKING_V1'
               when {entry}.market_quotes->0->>'source'='DROP_RATE_COMPUTED_MARKET_V1' then 'DROP_RATE_COMPUTED_MARKET_V1'
               when {entry}.market_quotes->0->>'source'='CARDMARKET_BULK_SINGLES' then 'CARDMARKET_BULK_SINGLES'
               when {entry}.market_quotes->0->>'source'='CARDMARKET_CATALOGUE' then 'CARDMARKET_CATALOGUE'
               when {entry}.market_quotes->0->>'source'='POKEWALLET_POKEMON_CARDMARKET_CATALOGUE' then 'POKEWALLET_POKEMON_CARDMARKET_CATALOGUE'
               when {entry}.market_quotes->0->>'source'='TCGDEX_CARDMARKET_VARIANT' then 'TCGDEX_CARDMARKET_VARIANT'
               else 'TCGDEX_CARDMARKET' end
             {source}
             when {entry}.market_quotes<>'[]'::jsonb then 'TCGDEX_TCGPLAYER' end as market_value_source{display}"""


async def browser_access(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        return await current_access_context(connection)


@router.get("/coverage")
async def price_coverage(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                         access: Annotated[dict, Depends(browser_access)]):
    from .catalogue_coverage import shared_price_coverage
    # browser_access has already authorised this request. The result is global
    # shared evidence coverage, never a user's physical stock or pricing.
    return await shared_price_coverage(request.app.state.db_pool, user.user_id,
                                       request.state.request_id)


# Slab labels already provide a printed number, name and/or set. Their
# suggestion pool does not need the full catalogue browser, market-value
# functions, R2 catalogue snapshot or owner counts (which can be slow when
# shared reference prices are being rebuilt). Only the literal number narrows
# the SQL pool; the conservative label corroboration remains in Python.
SLAB_CATALOGUE_SQL = """
with selected as materialized (
  select p.id,p.product_type,p.game,p.name,p.set_name,p.card_number,
         p.variant,p.rarity,p.language,pr.system_code,pr.set_code,
         pr.release_date
  from tcg.catalogue_products p
  left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
  where p.product_type='CARD'
    and (coalesce(pr.system_code,'') not in ('SPORTS_CARDS','FIGURES') or pr.identity_status='VERIFIED')
    and p.variant not in """ + UNLINKED_VARIANTS_SQL + """
    and ($1::text='' or p.language=$1 or p.language is null)
    and (upper(btrim(p.card_number))=upper($2)
      or ($3::boolean and upper(btrim(p.card_number)) like upper($2)||'/%'))
  order by (lower(p.name)=lower($4)) desc,
           (lower(p.set_name)=lower($5)) desc,p.name,p.set_name,p.id
  limit 300
)
select 'c:'||p.id::text as key,p.id as catalogue_id,p.product_type,
       p.game,p.name,p.set_name,coalesce(nullif(p.set_code,''),p.set_name) as set_id,
       p.card_number,p.variant,p.rarity,coalesce(p.language,'Unknown') as language,
       p.system_code,p.release_date,'CATALOGUE'::text as source_kind,
       media.url as display_image_url,media.url as fallback_image_url,
       media.r2_object_key,
       mapped.provider as mapped_provider,mapped.language as mapped_language,
       mapped.provider_id as mapped_provider_id,mapped.image_url as mapped_image_url
from selected p left join lateral (
  -- 12 Dec 2026 (Graded-mode scans, runs a7ba3108 / 1fe88d42): a catalogue card with no approved photo of its own
  -- shows its verified mapping's library picture, served by /reference-image as the library rows are.
  select r.provider,r.language,r.provider_id,r.image_url
  from tcg.provider_catalogue_mappings m
  join tcg.reference_cards r on r.provider=m.source_provider and r.provider_id=m.provider_id
   and r.system_code=m.system_code and (m.provider_language='' or r.language=m.provider_language)
  where m.catalogue_id=p.id and m.match_status='VERIFIED' and m.provider_entity_type='CARD_PRINTING'
    and nullif(btrim(r.image_url),'') is not null
  order by m.verified_at desc nulls last,m.id limit 1
) mapped on true
left join lateral (
  select coalesce(m.shopify_cdn_url,m.public_source_url) as url,
         mirror.object_key as r2_object_key
  from tcg.media_assets m
  left join tcg.media_object_mirrors mirror
    on mirror.media_asset_id=m.id and mirror.source_url=m.public_source_url
  where m.catalogue_id=p.id and m.scope='CANONICAL_CARD' and m.side='FRONT'
    and m.media_kind='IMAGE' and m.approval_status='APPROVED'
    and m.rights_status='VERIFIED' and m.rights_tier='STOREFRONT_ALLOWED'
    and m.source_status='ACTIVE' and m.revoked_at is null
    and lower(btrim(coalesce(m.media_variant,'')))=lower(btrim(coalesce(p.variant,'')))
    and (nullif(btrim(p.language),'') is null
         or lower(btrim(coalesce(m.media_language,'')))=lower(btrim(p.language)))
  order by m.approved_at desc nulls last,m.created_at desc,m.id limit 1
) media on true
"""

SLAB_REFERENCE_SQL = """
select 'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id)) as key,
       null::uuid as catalogue_id,'CARD'::text as product_type,r.system_code,
       r.name,r.card_number,r.rarity,r.language,r.set_id,r.provider,r.provider_id,
       r.image_url,r.source_url,s.name as set_name,
       s.release_date,r.provider_id as variant,'REFERENCE'::text as source_kind,
       mirror.object_key as r2_reference_object_key
from tcg.reference_cards r
join tcg.reference_sets s using(provider,system_code,language,set_id)
left join tcg.reference_image_mirrors mirror
  on (mirror.provider,mirror.system_code,mirror.language,mirror.provider_id)=
     (r.provider,r.system_code,r.language,r.provider_id)
 and mirror.source_url=r.image_url and mirror.status='VERIFIED'
where (s.release_date is null or s.release_date<=current_date)
  and ($1::text='' or r.language=$1)
  and (upper(btrim(r.card_number))=upper($2)
    or ($3::boolean and upper(btrim(r.card_number)) like upper($2)||'/%'))
order by (lower(r.name)=lower($4)) desc,
         (lower(s.name)=lower($5)) desc,r.name,s.name,r.provider,r.provider_id
limit 300
"""


def corroborated_slab_suggestions(canonical, references, *, card_name, card_number, set_name, limit):
    """Suggestions only; neither a certificate check nor a physical approval."""
    rows = [dict(row) for row in canonical] + [dict(row) for row in references]
    ranked, seen = [], set()
    for row in rows:
        rank = slab_candidate_rank(row, card_name=card_name, card_number=card_number,
                                   set_name=set_name)
        if rank is None:
            continue
        # Preserve distinct provider printings; only discard identical IDs.
        if row['key'] in seen:
            continue
        seen.add(row['key'])
        ranked.append((rank, row))
    # Set-corroborated rows first; otherwise keep the SQL order (stable sort).
    ranked.sort(key=lambda pair: -pair[0])
    return [row for _, row in ranked][:limit]


@router.get('/slab-suggestions')
async def slab_suggestions(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                           access: Annotated[dict, Depends(browser_access)],
                           slab_number: str = Query(min_length=1, max_length=80),
                           slab_name: str = Query(default='', max_length=160),
                           slab_set: str = Query(default='', max_length=200),
                           language: str = Query(default='', max_length=80),
                           limit: int = Query(default=40, ge=1, le=80),
                           run_id: UUID | None = Query(default=None)):
    number = slab_number.strip().lstrip('#').strip()
    name, set_name = slab_name.strip(), slab_set.strip()
    if not number or not (name or set_name):
        raise HTTPException(422, 'Slab number and name or set are required')
    numeric = bool(re.fullmatch(r'[0-9]+', number))
    args = (language, number, numeric, name, set_name)
    started = time.perf_counter()
    async with user_connection(request.app.state.db_pool,user.user_id,request.state.request_id,
                               readonly_snapshot=True) as connection:
        canonical = await connection.fetch(SLAB_CATALOGUE_SQL,*args)
        references = await connection.fetch(SLAB_REFERENCE_SQL,*args)
    rows = corroborated_slab_suggestions(canonical,references,card_name=name,
                                         card_number=number,set_name=set_name,limit=limit)
    duration_ms = round((time.perf_counter()-started)*1000)
    if duration_ms >= 1000:
        logger.info('SLAB_SUGGESTIONS_TIMING ms=%s candidates=%s',duration_ms,len(rows))
    if run_id is not None:
        # The suggestions shown for a slab scan are kept as that scan's
        # candidates (once), so its answer can be measured. Never blocks.
        await store_slab_candidates_safely(request.app.state.db_pool,user.user_id,str(request.state.request_id),
                                           owner_id=access["owner_id"],run_id=run_id,rows=rows)
    return jsonable_encoder({'items':[with_artwork_path(with_signed_mirror(row)) for row in rows],
                             'slab_review_required':True,'has_more':len(rows)==limit})


@router.get("/set-artwork-coverage")
async def set_artwork_coverage(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    admin: Annotated[dict, Depends(require_platform_admin_request)],
    system_code: str = Query(default="", max_length=80),
    missing_limit: int = Query(default=40, ge=1, le=150),
):
    # This reports navigation-asset coverage, not inventory or media approvals.
    # Founders only: the long-tail gaps are an internal maintenance backlog.
    systems = browse_systems(system_code) if system_code else []
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        rows = await connection.fetch(
            """select provider,system_code,language,set_id,name as set_name,release_date
               from tcg.reference_sets
               where (release_date is null or release_date<=current_date)
                 and ($1::boolean or system_code=any($2::text[]))
               order by release_date desc nulls last,system_code,language,provider,name,set_id""",
            not system_code, systems,
        )
    return jsonable_encoder(artwork_coverage(rows, missing_limit=missing_limit))


@router.get("/games")
async def games(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                access: Annotated[dict, Depends(browser_access)]):
    options = {'readonly_snapshot': True} if catalogue_r2_live.enabled('DELIVERY') else {}
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id, **options) as connection:
        # The games directory is shared per-game counts only, so it may keep
        # the last published list while a republish is pending.
        live = await catalogue_r2_live.read(connection, last_published_owner=access["owner_id"])
        rows = await catalogue_r2_live.fetch(connection, GAMES_SQL, [access["owner_id"]], live)
        publications = await _r2_first_publications(connection)
    if publications:
        # Published snapshot counts are the selected system's browse scope.
        # Do not count its lazily materialized SQL canonicals a second time.
        rows = [dict(row) for row in rows
                if row["system_code"] in {"SPORTS_CARDS", "FIGURES"}
                or not _r2_first_system(publications, row["system_code"])]
        rows.extend({"system_code": source["system_code"], "game": source["game"],
                     "languages": [] if source["system_code"] == "FIGURES" else [source["language"]],
                     "products": source.get("released_record_count", source["record_count"]),
                     "sets": source["set_count"]} for source in publications)
    items=browse_games(rows)
    for item in items:
        if item["system_code"] == "FIGURES":
            # A catalogue's language (or SQL's "Unknown" fallback) does not
            # establish the language of a figure's physical packaging.
            item["languages"] = []
        if _r2_first_system(publications, item["system_code"]):
            item["catalogue_scope"] = ("R2_REFERENCE_PLUS_CANONICAL"
                if item["system_code"] in {"SPORTS_CARDS", "FIGURES"} else "R2_FIRST_SYSTEM")
    # These are two real catalogue sections even when the first physical
    # seller books have not yet been added. A zero count is not fake stock.
    for system,game in (("COMICS","Comics"),("MANGA","Manga"),("SPORTS_CARDS","Sports"),("FIGURES","Figures")):
        if not any(item["system_code"]==system for item in items):
            items.append({"system_code":system,"game":game,"languages":[],"products":0,"sets":0})
    if comic_scope.enabled():
        # The Indie and Other tiles are not offered (comic_scope.py).
        for item in items:
            if item["system_code"] == "COMICS":
                item["hidden_browse_groups"] = list(comic_scope.HIDDEN_BROWSE_GROUPS)
    return jsonable_encoder({"items": items})


@router.get("/sets")
async def sets(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
               access: Annotated[dict, Depends(browser_access)], system_code: str = Query(max_length=80),
               language: str = Query(default="", max_length=80), q: str = Query(default="", max_length=160),
               limit: int = Query(default=40, ge=1, le=80), offset: int = Query(default=0, ge=0, le=100000),
               browse_group: Annotated[str, Query(max_length=32)] = ""):
    try:
        browse_group = validate_browse_group(browse_group, system_code=system_code)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Marvel-only / DC-only set tiles include crossovers (comic_crossover, default off).
    system_code, browse_group = comic_crossover.browse_scope(system_code, browse_group)
    group_options = {"browse_group": browse_group} if browse_group else {}
    options = {'readonly_snapshot': True} if catalogue_r2_live.enabled('DELIVERY') else {}
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id, **options) as connection:
        publications = await _r2_first_publications(connection)
        if _r2_first_system(publications, system_code):
            if system_code in {"SPORTS_CARDS", "FIGURES"}:
                from .r2_collectible_browse import sets_collectibles
                return jsonable_encoder(await sets_collectibles(connection, owner_id=access["owner_id"],
                    system_code=system_code, language=language, q=q.strip(), limit=limit, offset=offset, **group_options))
            page = await r2_first_service.sets(connection, owner_id=access["owner_id"],
                system_code=system_code, language=language, q=q.strip(), limit=limit, offset=offset, **group_options)
            return jsonable_encoder({**page,
                "items": [set_metadata_only(row) for row in page["items"]],
                "catalogue_scope": "R2_FIRST_SYSTEM", "metadata_only": True})
        # These facets depend on canonical profile/book facts absent from the
        # legacy R2 navigation index. Do not run an unfiltered index or hydrate
        # the full shared reference snapshot to answer a small grouped query.
        live = None if browse_group else await catalogue_r2_live.read(
            connection, last_published_owner=catalogue_r2_live.last_published_scope(
                access["owner_id"], browse_systems(system_code)))
        query, params = sets_query(owner_id=access["owner_id"], system_code=system_code,
            language=language, q=q, limit=limit, offset=offset, browse_group=browse_group)
        rows = await catalogue_r2_live.fetch(connection, query, params, live)
        rows = [*await english_display.overlay_sets(connection, rows[:limit], field="set_name"), *rows[limit:]]
    return jsonable_encoder({"items": [set_metadata_only(row) for row in rows[:limit]], "has_more": len(rows) > limit,
                             "offset": offset, "total_count": rows[0]["total_count"] if rows else 0,
                             "coverage": "MASTER_SET_CATALOGUE"})


def sets_query(*, owner_id, system_code, language="", q="", limit=40, offset=0, browse_group=""):
    """Set counts and owned totals reflect the selected facet before pagination."""
    browse_group = validate_browse_group(browse_group, system_code=system_code)
    system_code, browse_group = comic_crossover.browse_scope(system_code, browse_group)
    if not browse_group:
        return SETS_SQL, [owner_id, browse_systems(system_code), language, q.strip(), limit + 1, offset]
    params = [owner_id, browse_systems(system_code), language, q.strip()]

    def bind(value):
        params.append(value)
        return f"${len(params)}"

    predicate = group_predicate(browse_group, bind)
    page_limit, page_offset = bind(limit + 1), bind(offset)
    # A broad provider declaration cannot establish a brand/demographic for an
    # empty checklist. Faceted sets consist only of matching indexed entries,
    # so another brand's rows never inflate card/owned counts or create tiles.
    query = SOURCE_CTE + f""", entry_sets as (
      select e.system_code,e.set_id,e.set_name,e.language,e.provider,min(e.game) as game,
             max(e.release_date) as release_date,count(*)::int as indexed_count,
             count(*)::int as card_count,
             count(*) filter(where o.quantity>0)::int as owned_count,
             sum(o.owned_value_minor) as owned_value_minor,
             coalesce(sum(o.unknown_values),0)::int as unknown_values
      from entries e left join owned o on o.catalogue_id=e.catalogue_id
      where e.system_code=any($2::text[]) and ($3='' or e.language=$3)
        and ($4='' or strpos(lower(e.set_name),lower($4))>0 or strpos(lower(e.set_id),lower($4))>0)
        and {predicate}
      group by e.system_code,e.set_id,e.set_name,e.language,e.provider
    ), set_page as (
      select *,count(*) over()::int as total_count,'AVAILABLE'::text as checklist_status
      from entry_sets
      order by release_date desc nulls last,set_name,language,provider,set_id
      limit {page_limit} offset {page_offset}
    ) select page.* from set_page page
      order by page.release_date desc nulls last,page.set_name,page.language,page.provider,page.set_id
    """
    return query, params


# Plan 17 WP-A (29 Nov 2026): a search typed one character at a time sent a
# whole-catalogue text query for every half-typed card number ("Eb", "Eb0",
# "Eb01-0" ...). Five of them timed out in 30 s and the production database
# restarted. A half-typed number or a one/two-letter query is now answered
# with a hint and no SQL at all.
BANDAI_NUMBER = r'(?:OP|ST|EB|PRB|FB|FS|BT|EX|P)[\s-]*\d{0,2}[\s-]+\d{3}|(?:OP|ST|EB|PRB|FB|FS|BT|EX)\d{5}'
BANDAI_NUMBER_PREFIX = r'(?:OP|ST|EB|PRB|FB|FS|BT|EX|P)[\s-]*\d{0,2}[\s-]*\d{0,2}'
GENERIC_NUMBER = r'\d{1,4}|[A-Za-z]{0,3}\d{1,4}\s*/\s*[A-Za-z]{0,3}\d{1,4}'
SEARCH_MIN_LETTERS = 3
HINT_FULL_NUMBER = "Type the full card number, for example EB01-003."
HINT_MORE_LETTERS = "Type at least 3 letters, or the full card number."


def search_hint(q: str) -> str | None:
    """A plain hint when ``q`` is too incomplete to search; None when it can run."""

    text = (q or "").strip()
    if not text:
        return None
    if re.fullmatch(BANDAI_NUMBER, text, re.I):
        return None
    if any(character.isdigit() for character in text):
        if re.fullmatch(BANDAI_NUMBER_PREFIX, text, re.I):
            return HINT_FULL_NUMBER
        if re.fullmatch(GENERIC_NUMBER, text):
            return None
    if len(re.sub(r"[\W_]", "", text)) < SEARCH_MIN_LETTERS:
        return HINT_FULL_NUMBER if any(character.isdigit() for character in text) else HINT_MORE_LETTERS
    return None


def product_query(*, owner_id, q="", system_code="", language="", set_id="", provider=None, category="",
                  product_type="", owned="all", sort="newest", keys=None, limit=40, offset=0,
                  shared_prices=None, reference_snapshot=None, browse_group="",
                  bound_reference_text=False, page_identities=None, english_keys=None,
                  english_exact_keys=None):
    """Build the catalogue page query.

    ``bound_reference_text`` (plan 17 WP-A) also applies a name search to the
    reference cards before they are joined to links and prices. The default
    query text is unchanged because the R2 indexed browse recognises it by
    shape; ``products`` passes the bounded form as the live-SQL fallback so a
    name search never ships or joins the whole 70k-card catalogue.

    ``page_identities`` (catalogue_shown_prices.py) bounds the reference cards to one
    already-chosen page: a list of ``{provider, system_code, language, provider_id}``. The
    caller includes every printing that can link to a catalogue card on the page, so each row's
    links and catalogue card are exactly those of the unbounded query.

    ``english_keys`` / ``english_exact_keys`` (english_display.search_keys, 19 Dec 2026): Japanese
    printings whose English display name matches a text search, added to it (and ranked as an exact
    name). Empty or None leaves the query text exactly as before.
    """
    browse_group = validate_browse_group(browse_group, category=category, system_code=system_code)
    system_code, browse_group = comic_crossover.browse_scope(system_code, browse_group, set_id)
    params = [owner_id]
    where = []
    def bind(value):
        params.append(value)
        return f"${len(params)}"
    if category == "TCG":
        where.append(f"e.product_type=any({bind(['CARD','SEALED'])}::text[])")
        where.append(f"coalesce(e.system_code,'')<>all({bind(['SPORTS_CARDS','FIGURES','MARVEL_COMICS','DC_COMICS','OTHER_COMICS','MANGA'])}::text[])")
    elif category in ("SPORTS", "FIGURES", "COMICS", "MANGA"):
        systems = {"SPORTS": ["SPORTS_CARDS"], "FIGURES": ["FIGURES"], "COMICS": ["MARVEL_COMICS", "DC_COMICS", "OTHER_COMICS"], "MANGA": ["MANGA"]}
        where.append(f"e.system_code=any({bind(systems[category])}::text[])")
    elif category:
        raise ValueError("Unknown catalogue category")
    if system_code:
        where.append(f"e.system_code=any({bind(browse_systems(system_code))}::text[])")
    if browse_group:
        where.append(group_predicate(browse_group, bind))
    for column, value in (("language", language), ("set_id", set_id), ("product_type", product_type)):
        if value:
            where.append(f"e.{column}={bind(value)}")
    if provider is not None:
        where.append(f"e.provider={bind(provider)}")
    if keys is not None:
        where.append(f"e.key=any({bind(keys)}::text[])")
    if owned == "owned":
        where.append("coalesce(o.quantity,0)>0")
    elif owned == "not_owned":
        where.append("coalesce(o.quantity,0)=0")
    order = SORTS[sort]
    reference_number_filter = ''
    if q.strip():
        # Every term is literal; apostrophes, % and _ never become SQL or wildcards.
        number_key = re.sub(r"[^a-z0-9]", "", q.strip().lower())
        number_match = "false"
        if number_key and any(character.isdigit() for character in number_key):
            key = bind(number_key)
            number_match = f"lower(regexp_replace(coalesce(e.card_number,''),'[^A-Za-z0-9]','','g'))={key}"
            if re.fullmatch(r'bt\d{4,5}', number_key):
                # The official Masters importer retains its parallel filename
                # suffix in card_number. A printed-number search should show
                # each separate printing, without merging their identities.
                number_match = f"""({number_match} or (
                    e.source_kind='REFERENCE' and e.provider='Bandai Official'
                    and e.system_code='DRAGON_BALL_SUPER_MASTERS'
                    and e.card_number ~ '^BT[0-9]{{1,2}}-[0-9]{{2,3}}_PR[0-9]*$'
                    and lower(regexp_replace(split_part(e.card_number,'_',1),'[^A-Za-z0-9]','','g'))={key}))"""
        # A complete Bandai collector number is an identity lookup. Splitting
        # 'EB04 007' into broad terms also matched set OP14-EB04/card 007.
        collector_query = re.fullmatch(BANDAI_NUMBER, q.strip(), re.I)
        generic_number = None if collector_query else re.fullmatch(GENERIC_NUMBER, q.strip())
        if generic_number:
            # A plain printed number ("020/108", "020", "TG12/TG30") is an
            # identity lookup too. Bound the reference cards by their indexed
            # number_key before any join (plan 17 WP-A); "020" also finds
            # "020/108". No whole-catalogue text scan.
            number_match = (f"({number_match} or lower(regexp_replace(split_part(coalesce(e.card_number,''),'/',1),"
                            f"'[^A-Za-z0-9]','','g'))={key})")
            where.append(number_match)
            indexed_key = bind(collector_key(q.strip()))
            # Legacy rows without a number_key keep the normalised comparison.
            legacy = "lower(regexp_replace({},'[^A-Za-z0-9]','','g'))=" + key
            reference_number_filter = (f" and (r.number_key={indexed_key}"
                                       f" or r.number_key like {indexed_key}||':/:%'"
                                       f" or (r.number_key is null and ("
                                       + legacy.format("coalesce(r.card_number,'')") + " or "
                                       + legacy.format("split_part(coalesce(r.card_number,''),'/',1)") + ")))")
        elif collector_query:
            where.append(number_match)
            # Complete printed numbers have an indexed provider key. Bound
            # the reference CTE before joins instead of regex-scanning every
            # card in every set. Keep legacy null keys and Masters parallels.
            parts = re.fullmatch(r'([a-z]+)(\d{0,2})(\d{3})', number_key)
            if parts:
                indexed_key = bind(collector_key(parts[1] + parts[2] + '-' + parts[3]))
                parallel = (f"or (r.provider='Bandai Official' and r.system_code='DRAGON_BALL_SUPER_MASTERS' "
                            f"and r.number_key like {indexed_key}||':PR%')" if parts[1] == 'bt' else '')
                legacy_number = "split_part(coalesce(r.card_number,''),'_',1)" if parts[1] == 'bt' else "coalesce(r.card_number,'')"
                reference_number_filter = f""" and (r.number_key={indexed_key}
                  or (r.number_key is null and lower(regexp_replace({legacy_number},'[^A-Za-z0-9]','','g'))={key})
                  {parallel})"""
        else:
            words = q.strip().split()
            terms = bind(words)
            # A correlated anti-join over unnest prevents PostgreSQL from
            # pushing literal terms into the catalogue union before enrichment.
            # Keep the same all-terms semantics with bound array subscripts.
            searchable = "lower(concat_ws(' ',e.name,e.set_name,e.card_number,e.game,e.variant,e.language,e.rarity))"
            text_match = "(" + " and ".join(
                f"strpos({searchable},lower(({terms}::text[])[{index}]))>0"
                for index in range(1, len(words)+1)
            ) + ")"
            english_match = english_reference = ""
            if english_keys:
                english_param = bind(list(english_keys))
                english_match = f" or e.key=any({english_param}::text[])"
                english_reference = (" or 'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,"
                                     f"r.provider_id))=any({english_param}::text[])")
            where.append(f"({number_match} or {text_match}{english_match})")
            if bound_reference_text:
                # Plan 17 WP-A: apply the same all-terms test to the reference
                # cards *before* they are joined to links and prices, so a name
                # search joins a few hundred rows, not all 70k. The expression
                # mirrors `searchable` for reference entries (variant=provider_id).
                reference_searchable = ("lower(concat_ws(' ',r.name,s.name,r.card_number," + GAME_CASE
                                        + ",r.provider_id,r.language,r.rarity))")
                numbered = ""
                if number_match != "false":
                    numbered = f"lower(regexp_replace(coalesce(r.card_number,''),'[^A-Za-z0-9]','','g'))={key} or "
                reference_number_filter = REFERENCE_TEXT_FILTER + numbered + "(" + " and ".join(
                    f"strpos({reference_searchable},lower(({terms}::text[])[{index}]))>0"
                    for index in range(1, len(words)+1)
                ) + ")" + english_reference + ")"
        if sort in ("newest", "oldest", "name", "name_desc", "number"):
            exact_query = bind(q.strip().lower())
            exact_english = (f" when e.key=any({bind(list(english_exact_keys))}::text[]) then 1"
                             if english_exact_keys and not generic_number and not collector_query else "")
            order = (f"case when {number_match} then 0 when lower(e.name)={exact_query} then 1{exact_english} else 2 end,"
                     + order)
    if page_identities is not None:
        reference_number_filter = page_identity_filter(page_identities, bind)
    clause = " and ".join(where) or "true"
    source_cte, shared_join = SOURCE_CTE, ''
    if reference_snapshot is not None:
        scope = reference_scope(provider=provider, system_code=system_code, language=language,
            set_id=set_id, product_type=product_type, owned=owned, sort=sort, q=q, keys=keys)
        if scope is None or scope != reference_snapshot.scope:
            raise ValueError('Reference snapshot does not cover this catalogue query')
        source_cte = source_cte_with_snapshot(source_cte, bind(reference_snapshot.payload))
    if reference_number_filter:
        source_cte = source_cte.replace('where (s.release_date is null or s.release_date<=current_date)',
            'where (s.release_date is null or s.release_date<=current_date)' + reference_number_filter, 1)
        if reference_number_filter.startswith(REFERENCE_TEXT_FILTER):
            # 5 Dec 2026: "Luffy" across all games took 8.0 s (7.6 s in exact_links): with the
            # CTE inlined, PostgreSQL drove the link join from the 141 verified mappings and
            # re-scanned every reference set's cards with the text test 18,740 times (1.4M
            # buffers). The text-bounded set is small (233 rows for "Luffy"), so it is computed
            # once: 298 ms on production, same rows. Only this already-bounded name search;
            # every other page keeps the inlined CTE its filters are pushed into.
            source_cte = source_cte.replace("with reference_base as not materialized (",
                                            "with reference_base as materialized (", 1)
    if shared_prices:
        shared_param = bind(json.dumps(jsonable_encoder(list(shared_prices.values()))))
        source_cte += f""", shared_display as (
          select * from jsonb_to_recordset({shared_param}::jsonb) as price(
            key text,market_value_minor bigint,market_value_high_minor bigint,
            pricing_updated_at timestamptz,basis_condition text,market_value_source text,shared_price jsonb)
        )"""
        shared_join = 'left join shared_display d on d.key=e.key and e.reference_value_minor is null'
        order = order.replace('coalesce(v.market_value_minor,e.reference_value_minor)',
                              'coalesce(v.market_value_minor,e.reference_value_minor,d.market_value_minor)')
    page_limit, page_offset = bind(limit + 1), bind(offset)
    # Value sorts must price the matching population before pagination. All
    # other sorts can select a page first and price only those canonical rows.
    if sort in ("value_desc", "value_asc"):
        query = source_cte + f""", {REFERENCE_VALUES_CTE}, page as (
      select e.*,coalesce(o.quantity,0) as owned_quantity,{price_columns('e', bool(shared_prices))},
             row_number() over(order by {order}) as ordinal
      from entries e left join owned o on o.catalogue_id=e.catalogue_id
      left join reference_values v on v.id=e.catalogue_id
      {shared_join}
      where {clause} order by {order} limit {page_limit} offset {page_offset}
    ) select page.*,coalesce(nullif(btrim(page.image_url),''),media.url) as display_image_url,
             media.url as fallback_image_url,media.r2_object_key,
             reference_mirror.object_key as r2_reference_object_key
      from page left join lateral ({MEDIA_SQL}) media on page.catalogue_id is not null
      {REFERENCE_MIRROR_JOIN_SQL}
      order by page.ordinal
        """
    else:
        # The page is chosen from identity facts (no sort or filter here reads
        # a price), then only its rows are priced, with the same price joins
        # `entries` applies to every identity. Pricing the selected rows
        # directly (not joining back to `entries` on its computed key) keeps
        # a filtered page from rebuilding all ~77k identities (2 Dec 2026).
        # A reference snapshot swaps the same price inputs as its source.
        price_from = PAGE_PRICED_FROM
        if reference_snapshot is not None:
            price_from = price_joins_with_snapshot(price_from)
        query = source_cte + f""", selected_page as materialized (
          select e.*,coalesce(o.quantity,0) as owned_quantity
          from entry_identities e left join owned o on o.catalogue_id=e.catalogue_id
          where {clause} order by {order} limit {page_limit} offset {page_offset}
        ), page as (
        {PAGE_PRICED_HEAD}{order})+{page_offset} as ordinal{price_from}
        ) select page.*,{price_columns('page')},
                 coalesce(nullif(btrim(page.image_url),''),media.url) as display_image_url,
                 media.url as fallback_image_url,media.r2_object_key,
                 reference_mirror.object_key as r2_reference_object_key
          from page left join lateral (
            select value.* from tcg.catalogue_products p
            cross join lateral tcg.catalogue_reference_value_v2(p.id,nullif(p.language,'')) value
            where p.id=page.catalogue_id and p.product_type<>'COMIC' and value.valuation_source='STORED_SNAPSHOT'
          ) v on page.catalogue_id is not null
          left join lateral ({MEDIA_SQL}) media on page.catalogue_id is not null
          {REFERENCE_MIRROR_JOIN_SQL}
          order by page.ordinal
        """
    return query, params


# Marks a page whose reference cards are bounded to its chosen rows (catalogue_shown_prices.py).
PAGE_IDENTITY_FILTER = " and (/*bounded-page*/ "


def page_identity_filter(printings, bind) -> str:
    """Bound the reference cards to the given printings, through the primary key.

    Each column's list goes to the key index; the exact identity is then checked, so no other
    printing that happens to share the four lists' values is read.
    """
    columns = ("provider", "system_code", "language", "provider_id")
    printings = [{column: str(printing[column]) for column in columns} for printing in printings]
    lists = [f"r.{column}=any({bind(sorted({p[column] for p in printings}))}::text[])" for column in columns]
    exact = bind(sorted(chr(31).join(p[column] for column in columns) for p in printings))
    return (PAGE_IDENTITY_FILTER + " and ".join(lists)
            + f" and concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id)=any({exact}::text[]))")


# Marks a name search whose reference cards are bounded inside the CTE. Like a
# collector-number search, it must run as live SQL and never ship the whole
# catalogue snapshot as a parameter (catalogue_r2_live.fetch_snapshot).
REFERENCE_TEXT_FILTER = " and (/*bounded-text*/ "
SEARCH_BUSY = "Search is busy right now. Try again in a moment, or type the full card number."


def retry_broken_catalogue_read(function):
    """Retry one read-only browse after a broken SQL connection/transaction.

    Both attempts independently acquire the authenticated owner's connection
    and reapply the same RLS transaction, never reuse a failed transaction.
    SQL, validation and authorization failures are not retried.
    """
    @wraps(function)
    async def wrapped(*args, **kwargs):
        for attempt in range(2):
            try:
                return await function(*args, **kwargs)
            except (asyncpg.QueryCanceledError, TimeoutError) as exc:
                # Plan 17 WP-A: a slow search is never retried. Retrying held a
                # second connection for another 15 s and starved the pool.
                logger.warning('CATALOGUE_PRODUCTS_TIMEOUT type=%s',type(exc).__name__)
                raise HTTPException(503, SEARCH_BUSY, headers={"Retry-After": "5"}) from exc
            except (asyncpg.InterfaceError,asyncpg.PostgresConnectionError,OSError) as exc:
                if attempt:
                    raise
                logger.warning('CATALOGUE_PRODUCTS_CONNECTION_RETRY type=%s',type(exc).__name__)
        raise AssertionError('Unreachable catalogue retry state')
    return wrapped


def _catalogue_latency_ms(stamps: tuple[float, float, float, float, float, float, float]) -> tuple[int, ...]:
    """Time only the fixed request stages; do not capture user search or identity.

    Stages: pool/auth, shared prices, index readiness, SQL page, enrichment,
    media-signing/serialization, and end-to-end. Durations cannot be negative.
    """
    if len(stamps) != 7:
        raise ValueError("Exactly seven stage timestamps required")
    return (*(
        max(0, round((b-a)*1000))
        for a, b in zip(stamps, stamps[1:])
    ), max(0, round((stamps[-1]-stamps[0])*1000)))


def _sort_explicit_reference_rows(rows, *, sort: str, q: str = "") -> list[dict]:
    """Sort an explicitly bounded selection, never an unbounded catalogue.

    Callers enforce <=100 saved keys or the separate small collectible-union
    bound; large TCG partitions always use the paged R2 index instead.
    """
    unique = {row["key"]: dict(row) for row in rows}
    ordered = sorted(unique.values(), key=lambda row: (str(row.get("name") or "").casefold(), row["key"]))
    if sort == "name_desc":
        ordered.sort(key=lambda row: str(row.get("name") or "").casefold(), reverse=True)
    elif sort == "number":
        ordered.sort(key=lambda row: (row.get("card_number") is None, str(row.get("card_number") or "")))
    elif sort in ("newest", "oldest"):
        dated = [row for row in ordered if row.get("release_date") is not None]
        dated.sort(key=lambda row: str(row["release_date"]), reverse=sort == "newest")
        ordered = dated + [row for row in ordered if row.get("release_date") is None]
    elif sort in ("value_desc", "value_asc"):
        priced = [row for row in ordered if row.get("market_value_minor") is not None]
        priced.sort(key=lambda row: row["market_value_minor"], reverse=sort == "value_desc")
        ordered = priced + [row for row in ordered if row.get("market_value_minor") is None]
    if q.strip() and sort not in ("value_desc", "value_asc"):
        number = re.sub(r"[^a-z0-9]", "", q.strip().lower())

        def relevance(row):
            card_number = str(row.get("card_number") or "")
            if (row.get("provider") == "Bandai Official"
                    and row.get("system_code") == "DRAGON_BALL_SUPER_MASTERS"):
                card_number = card_number.split("_PR", 1)[0]
            if (number and any(char.isdigit() for char in number)
                    and re.sub(r"[^a-z0-9]", "", card_number.lower()) == number):
                return 0
            return 1 if str(row.get("name") or "").lower() == q.strip().lower() else 2

        ordered.sort(key=relevance)
    return ordered


async def decorate_rows(connection, rows, *, shared_in_sql=False, page_limit=None):
    """Everything that chooses the figure a browse row shows, after its SQL row is read.

    The product page and the shown-price fill (catalogue_shown_prices.py) both call this, so
    the stored value-order figure is chosen by the same code as the figure on the screen.
    """
    if not shared_in_sql:
        missing = [dict(row) for row in rows[:page_limit] if row.get('market_value_minor') is None]
        shared = await read_shared_prices(connection, missing)
        rows = [with_shared_price(row, shared) for row in rows]
    rows = await add_reference_history(connection, rows)
    # Current asks are a separate labelled display tier. Keep legacy value
    # fields and their sort semantics unchanged, including physical values.
    rows = await add_asking_estimates(connection, rows)
    rows = await add_uk_eu_estimates(connection, rows)
    # Our own modelled estimate, as a separate labelled field on rows with no value
    # (TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED, default off). Value fields are untouched.
    rows = await add_drop_rate_estimates(connection, rows)
    rows = await with_book_details(connection, rows)
    rows = await with_collectible_details(connection, rows)
    # A bounded read of already ingested direct public Cardmarket context.
    # No UK sale/physical Market Value, shared cache or value-sort mutation.
    return await attach_persisted_cardmarket_prices(connection, [dict(row) for row in rows])


@router.get("/products")
@retry_broken_catalogue_read
async def products(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                   access: Annotated[dict, Depends(browser_access)], q: str = Query(default="", max_length=160),
                   system_code: str = Query(default="", max_length=80), language: str = Query(default="", max_length=80),
                   set_id: str = Query(default="", max_length=200), provider: str | None = Query(default=None, max_length=80),
                   product_type: Literal["", "CARD", "SEALED", "COMIC", "FIGURE"] = "", owned: Literal["all", "owned", "not_owned"] = "all",
                   category: Literal["", "TCG", "SPORTS", "COMICS", "MANGA", "FIGURES"] = "",
                   sort: Literal["", "name", "name_desc", "newest", "oldest", "number", "value_desc", "value_asc"] = "",
                   keys: str | None = Query(default=None, max_length=7000),
                   slab_number: str = Query(default="", max_length=80),
                   slab_name: str = Query(default="", max_length=160),
                   slab_set: str = Query(default="", max_length=200),
                   limit: int = Query(default=40, ge=1, le=80), offset: int = Query(default=0, ge=0, le=100000),
                   browse_group: Annotated[str, Query(max_length=32)] = ""):
    t_begin = time.perf_counter()
    # No order chosen: browse_order decides (highest value first when switched on).
    order_options = dict(q=q, suggestions=bool(slab_number or slab_name or slab_set))
    requested_sort, sort = sort, browse_order.default_sort(sort, **order_options)
    try:
        browse_group = validate_browse_group(browse_group, category=category, system_code=system_code)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # A Marvel-only / DC-only list includes crossovers (comic_crossover, default off): it becomes
    # the grouped comics list, which is always current SQL. Off: unchanged.
    system_code, browse_group = comic_crossover.browse_scope(system_code, browse_group, set_id)
    if browse_group and not system_code:
        # A category alone is sufficient unambiguous context, including when
        # the client requests a mixed saved-key selection. Resolve it before
        # dispatch so sports/figures include their R2-first references too.
        system_code = {"SPORTS": "SPORTS_CARDS", "FIGURES": "FIGURES",
                       "COMICS": "COMICS", "MANGA": "MANGA"}[category]
    group_options = {"browse_group": browse_group} if browse_group else {}
    key_list = keys.split(",") if keys else ([] if keys is not None else None)
    if key_list is not None and len(key_list) > 100:
        raise HTTPException(422, "Watchlist is limited to 100 products")
    hint = search_hint(q) if key_list is None and not (slab_number or slab_name or slab_set) else None
    if hint:
        # Too incomplete to search: answer without touching the database.
        return {"items": [], "has_more": False, "offset": offset, "search_hint": hint}
    cache_scope = reference_scope(provider=provider, system_code=system_code, language=language,
        set_id=set_id, product_type=product_type, owned=owned, sort=sort, q=q, keys=key_list,
        slab_number=slab_number, slab_name=slab_name, slab_set=slab_set) if delivery_enabled() and not browse_group else None
    connection_options = {'readonly_snapshot': True} if cache_scope is not None or catalogue_r2_live.enabled('DELIVERY') else {}
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               **connection_options) as connection:
        t_connection = time.perf_counter()
        publications = await _r2_first_publications(connection)
        r2_keys = [key for key in key_list or [] if key.startswith("x:")] if publications else []
        mixed_reference_keys = bool(r2_keys) and len(r2_keys) < len(key_list)
        if r2_keys or (key_list is None and _r2_first_system(publications, system_code)):
            sort = browse_order.default_sort(requested_sort, file_stored=True, **order_options)
        # Pictured products first in the default value order only (browse_pictures.py, switch
        # default off). Saved keys and searches keep their order. Off: every call below is as before.
        picture_first = ({"picture_first": True} if key_list is None and owned == "all" and browse_pictures.applies(
            requested_sort=requested_sort, sort=sort, q=q) else {})
        if (system_code in {"SPORTS_CARDS", "FIGURES"} and key_list is None
                and _r2_first_system(publications, system_code)):
            # Partial new checklists must not replace the existing verified
            # canonical sports/figure records or hide a seller's own items.
            from .r2_collectible_browse import browse_collectibles
            return jsonable_encoder({**await browse_collectibles(connection,
                owner_id=access["owner_id"], q=q, system_code=system_code,
                language=language, category=category, set_id=set_id, provider=provider,
                product_type=product_type, owned=owned, sort=sort, limit=limit, offset=offset,
                slab_number=slab_number, slab_name=slab_name, slab_set=slab_set, **group_options,
                **picture_first), "sort": sort})
        if (r2_keys or (key_list is None and _r2_first_system(publications, system_code))) and not mixed_reference_keys:
            # This service merges provider snapshots, applies exact ownership
            # overlays and filters/sorts before pagination. Do not pass these
            # metadata rows through legacy SQL or number-based price aliases.
            page = await r2_first_service.browse(connection, owner_id=access["owner_id"],
                q=q, system_code=system_code, language=language, category=category,
                set_id=set_id, provider=provider, product_type=product_type,
                owned=owned, sort=sort, keys=key_list, limit=limit, offset=offset, **group_options,
                **picture_first)
            slab_search = bool(slab_number or slab_name or slab_set)
            selected_rows = page["items"]
            if slab_search:
                selected_rows = [row for row in selected_rows if slab_candidate_supported(
                    row, card_name=slab_name, card_number=slab_number, set_name=slab_set)]
            return jsonable_encoder({**page, "items": selected_rows, "sort": sort,
                "catalogue_scope": "R2_FIRST_SYSTEM" if system_code else "R2_FIRST_KEYS", "metadata_only": True,
                "slab_review_required": slab_search,
                "slab_search_bounded": slab_search and bool(page.get("has_more"))})
        r2_key_page = None
        if mixed_reference_keys:
            # At most 100 explicit saved identities. Retrieve the complete
            # bounded candidate set from each backend, then sort/page once.
            r2_key_page = await r2_first_service.browse(connection, owner_id=access["owner_id"],
                q=q, system_code=system_code, language=language, category=category,
                set_id=set_id, provider=provider, product_type=product_type,
                owned=owned, sort=sort, keys=r2_keys, limit=100, offset=0, **group_options)
        sql_keys = [key for key in key_list if not key.startswith("x:")] if mixed_reference_keys else key_list
        sql_limit, sql_offset = (100, 0) if mixed_reference_keys else (limit, offset)
        sql_sort = "name" if mixed_reference_keys and sort in ("value_desc", "value_asc") else sort
        # Value order from the stored shown figure (TCG_SQL_VALUE_SORT_ENABLED, default off; None:
        # the previous value order). Its rows are then read and decorated as a name page's are.
        shown_page = await catalogue_shown_prices.page(connection, owner_id=access["owner_id"],
            system_code=system_code, language=language, set_id=set_id, provider=provider, category=category,
            product_type=product_type, descending=sort == "value_desc", limit=limit, offset=offset,
            **picture_first,
        ) if catalogue_shown_prices.applies(sort=sql_sort, q=q, keys=key_list, owned=owned, browse_group=browse_group,
                                            category=category, system_code=system_code, product_type=product_type) else None
        if shown_page is not None:
            sql_sort = "name"
        # Value sorts include alias prices before pagination. Other searches
        # resolve only the missing values on their bounded visible page.
        shared = await read_shared_prices(connection, system_code=system_code, product_type=product_type, language=language) if sql_sort in ('value_desc', 'value_asc') and product_type != 'SEALED' else {}
        t_shared = time.perf_counter()
        # A trading-card game page keeps the last published shared list while a
        # republish is pending (bounded, and only when all of this owner's
        # stock is in it). Prices, ownership and media below stay live SQL.
        live = None if browse_group or shown_page is not None else await catalogue_r2_live.read(
            connection, last_published_owner=catalogue_r2_live.last_published_scope(
                access["owner_id"], browse_systems(system_code) if system_code else [],
                category=category, keys=key_list))
        snapshot = (await read_reference_snapshot(connection, cache_scope)
                    if cache_scope is not None and live is None and shown_page is None else None)
        t_index = time.perf_counter()
        query_options = dict(owner_id=access["owner_id"], q=q, system_code=system_code, language=language, category=category,
            set_id=set_id, provider=provider, product_type=product_type, owned=owned, sort=sql_sort, keys=sql_keys,
            limit=sql_limit, offset=sql_offset, shared_prices=shared, **group_options)
        # English names find Japanese printings too (19 Dec 2026; off unless TCG_ENGLISH_DISPLAY_ENABLED).
        # Only added when something matched, so every other search keeps its exact query text.
        if q.strip() and not (slab_number or slab_name or slab_set):
            english_keys, english_exact = await english_display.search_keys(connection, q)
            if english_keys:
                query_options.update(english_keys=english_keys, english_exact_keys=english_exact)
        if snapshot is not None:
            try:
                async with connection.transaction():
                    query, params = product_query(**query_options, reference_snapshot=snapshot)
                    rows = await connection.fetch(japanese_language_display.scoped_query(query), *params)
            except Exception as exc:
                # A query-shape change or failed typed input cast must leave the
                # ordinary live query usable within this same authorized snapshot.
                logger.warning('CATALOGUE_R2_QUERY_FALLBACK type=%s', type(exc).__name__)
                snapshot = None
        if shown_page is not None:
            rows = shown_page[0]
        elif snapshot is None:
            query, params = product_query(**query_options)
            # An explicit nonempty provider excludes every canonical fallback
            # entry, so narrowing reference inputs cannot resurrect a duplicate.
            live_scope = dict(systems=browse_systems(system_code) if system_code else None,
                language=language,provider=provider,set_id=set_id) if provider else {}
            # Plan 17 WP-A: when the indexed R2 shortlist cannot serve a name
            # search, fall back to live SQL bounded inside the reference CTE,
            # never to the whole-catalogue snapshot parameter.
            bounded = (product_query(**query_options, bound_reference_text=True)
                       if q.strip() and catalogue_r2_live.TEXT_REFERENCE_FILTER not in query
                       and catalogue_r2_live.COLLECTOR_NUMBER_FILTER not in query else None)
            if bounded is not None and catalogue_r2_live.TEXT_REFERENCE_FILTER not in bounded[0]:
                bounded = None
            rows = await catalogue_r2_live.fetch(connection, query, params, live,
                                                 shared_keys=tuple(shared) if sql_sort in ('value_desc', 'value_asc') else (),
                                                 bounded=bounded,
                                                 **({"exact_keys": True} if sql_keys is not None else {}), **live_scope)
        t_sql = time.perf_counter()
        rows = await decorate_rows(connection, rows, shared_in_sql=sql_sort in ('value_desc', 'value_asc'),
                                   page_limit=sql_limit)
        # English words for Japanese printings (19 Dec 2026; english_display.py). Display text only,
        # off unless TCG_ENGLISH_DISPLAY_ENABLED; a slab-label search keeps matching the stored text.
        if not (slab_number or slab_name or slab_set):
            rows = await english_display.overlay(connection, rows)
        if mixed_reference_keys:
            merged = _sort_explicit_reference_rows([*rows, *r2_key_page["items"]], sort=sort, q=q)
            merged_total = len(merged)
            rows = merged[offset:offset+limit+1]
    t_enriched = time.perf_counter()
    # This bounded page is a suggestion pool, never a verified match. Filtering
    # is deliberately server-side and separate from ordinary manual search.
    # A translated/abbreviated label with no verified alias remains unresolved.
    slab_search = bool(slab_number or slab_name or slab_set)
    selected_rows = attach_cached_regional_prices([dict(row) for row in rows[:limit]])
    if shown_page is not None:
        catalogue_shown_prices.note_drift(shown_page[1], selected_rows)
    if slab_search:
        selected_rows = [row for row in selected_rows if slab_candidate_supported(
            row, card_name=slab_name, card_number=slab_number, set_name=slab_set)]
    result = jsonable_encoder({"items": [with_artwork_path(with_signed_mirror(row)) for row in selected_rows],
        "has_more": len(rows) > limit, "offset": offset, "sort": sort,
        "slab_review_required": slab_search,
        "slab_search_bounded": slab_search and len(rows) > limit})
    if mixed_reference_keys:
        result["catalogue_scope"] = "EXPLICIT_REFERENCE_KEYS"
        result["includes_r2_metadata"] = True
        result["total_count"] = merged_total
    elif publications and not system_code:
        # This first integration intentionally keeps the existing global SQL
        # query intact. Clients must not label it a complete cross-source search.
        result["catalogue_scope"] = "LEGACY_WITH_SEPARATE_R2_SYSTEMS"
        result["additional_catalogue_systems"] = sorted({
            source["system_code"] for source in publications})
        # How many matches each separate catalogue has, so the page can say so
        # (and open the only one that matches). Already-loaded indexes only.
        if q.strip() and not offset and not key_list and owned == "all" and not set_id:
            counts = await r2_first_service.cached_match_counts(
                [p for p in publications if p["system_code"] in r2_first_service.TCG_GAMES], q,
                product_type=product_type if product_type == "CARD" else "")
            if counts:
                result["additional_catalogue_counts"] = counts
    t_complete = time.perf_counter()
    pool_ms, shared_ms, index_ms, sql_ms, enrich_ms, serialize_ms, total_ms = (
        _catalogue_latency_ms((t_begin, t_connection, t_shared, t_index,
                               t_sql, t_enriched, t_complete))
    )
    if total_ms >= 1500:
        # Never log q, provider IDs, physical inventory, owner/user ID, or keys.
        # Warning level: production does not emit info lines, so a slow page
        # would otherwise leave no record of which stage took the time.
        logger.warning(
            'CATALOGUE_PRODUCTS_TIMING total_ms=%s pool_ms=%s shared_ms=%s '
            'index_ms=%s sql_ms=%s enrich_ms=%s serialize_ms=%s '
            'sort=%s system=%s product_type=%s r2_ready=%s set_cache=%s rows=%s',
            total_ms, pool_ms, shared_ms, index_ms, sql_ms, enrich_ms,
            serialize_ms, sort, system_code or 'ALL', product_type or 'ALL',
            live is not None, snapshot is not None, len(selected_rows),
        )
    return result


BOOK_REFERENCE_IMAGE_SQL = '''select b.*,pr.identity_status as profile_status,
    pr.release_date as profile_release_date
  from tcg.comic_printing_details b
  join tcg.catalogue_product_profiles pr on pr.catalogue_id=b.catalogue_id
    and pr.system_code=b.system_code and pr.collectible_type='COMIC'
  join tcg.catalogue_products p on p.id=b.catalogue_id and p.product_type='COMIC'
  where p.id=$1 and b.system_code=$2 and p.language=$3
    and (pr.release_date<=current_date or
         (pr.release_date is null and b.release_year<extract(year from current_date)))'''


def reference_image_unavailable(failure, url, *, provider, system_code, provider_id, size) -> HTTPException:
    """404 when the provider has no usable picture (the tile keeps its placeholder), else a
    502 with Retry-After. Logged once per provider fetch: host and printing, never the URL."""
    kind = failure.kind if failure else 'BUSY'
    if failure is not None and failure.fresh:
        logger.warning('CATALOGUE_REFERENCE_IMAGE_UNAVAILABLE kind=%s status=%s host=%s provider=%s '
                       'system=%s provider_id=%s size=%s retry_after=%s', kind, failure.status,
                       reference_host(url), provider, system_code, provider_id[:80], size, failure.retry_after)
    if failure is not None and failure.missing:
        return HTTPException(404, 'Reference artwork not available')
    return HTTPException(502, 'Reference artwork could not load',
                         headers={'Retry-After': str(failure.retry_after if failure else 2)})


@router.get('/reference-image')
async def reference_image(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                          access: Annotated[dict, Depends(browser_access)],
                          provider: str = Query(max_length=80), system_code: str = Query(max_length=80),
                          language: str = Query(max_length=80), provider_id: str = Query(max_length=200),
                          reference_kind: Literal['card','sealed','book','r2'] = 'card',
                          size: Literal['grid','detail'] = 'detail',
                          v: Annotated[str, Query(pattern=r'^(?:[a-f0-9]{12})?$')] = ''):
    # Resolve the existing exact reference on the server. Never accept a URL
    # from the client or turn reference artwork into approved inventory media.
    if reference_kind == 'r2':  # football checklist: one card's picture, copied on open only
        from .football_checklist_api import reference_picture_response
        return await reference_picture_response(request, user, provider=provider, system_code=system_code,
                                                language=language, key=provider_id, size=size)
    if reference_kind == 'book':
        try:
            catalogue_id = UUID(provider_id)
        except ValueError:
            raise HTTPException(404, 'Reference artwork not available')
        if provider != 'Official Publisher':
            raise HTTPException(404, 'Reference artwork not available')
        async with user_connection(request.app.state.db_pool,user.user_id,request.state.request_id) as connection:
            # Match the existing publisher guard: a known historical year does
            # not require inventing an exact publication date.
            book = await connection.fetchrow(BOOK_REFERENCE_IMAGE_SQL,catalogue_id,system_code,language)
        cover = book_cover_reference(dict(book), language) if book else None
        if not cover or (v and v != reference_version(cover['image_url'])):
            raise HTTPException(404, 'Reference artwork not available')
        # Publisher reference thumbnails are sufficient in both browse sizes.
        payload, failure = await browse_reference_image(cover['image_url'], size='grid',
                                                        thumbnail_fetch=reference_thumbnail)
        if payload is None:
            raise reference_image_unavailable(failure, cover['image_url'], provider=provider,
                                              system_code=system_code, provider_id=provider_id, size='grid')
        return Response(payload.data,media_type=payload.content_type,headers={
            'Content-Disposition': 'inline', 'Cache-Control': 'private, max-age=604800' if v else 'private, max-age=1800',
            'Vary': 'Authorization', 'X-Content-Type-Options': 'nosniff'})
    async with user_connection(request.app.state.db_pool,user.user_id,request.state.request_id) as connection:
        table='reference_sealed_products' if reference_kind=='sealed' else 'reference_cards'
        url = await connection.fetchval(f'''select r.image_url from tcg.{table} r
          join tcg.reference_sets s using(provider,system_code,language,set_id)
          where r.provider=$1 and r.system_code=$2 and r.language=$3 and r.provider_id=$4
          and (s.release_date is null or s.release_date<=current_date)''',provider,system_code,language,provider_id)
    if ((v and v != reference_version(url)) or not
            (_cardtrader_image_url(url) if reference_kind=='sealed' else
             provider_reference_artwork_url(url,provider,system_code))):
        raise HTTPException(404,'Reference artwork not available')
    payload, failure = await browse_reference_image(url, size=size, thumbnail_fetch=reference_thumbnail,
                                                    original_fetch=reference_image_bytes)
    if payload is None:
        raise reference_image_unavailable(failure, url, provider=provider, system_code=system_code,
                                          provider_id=provider_id, size=size)
    return Response(payload.data,media_type=payload.content_type,headers={
        'Content-Disposition':'inline',
        'Cache-Control':'private, max-age=604800' if v else 'private, max-age=1800',
        'Vary':'Authorization','X-Content-Type-Options':'nosniff',
    })


class ReferencePriceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keys: list[Annotated[str, Field(pattern=r"^r:[a-f0-9]{32}$")]] = Field(min_length=1, max_length=40)


@router.post("/regional-market-value")
async def regional_market_value(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                                access: Annotated[dict, Depends(browser_access)],
                                key: Annotated[str, Query(pattern=r"^r:[a-f0-9]{32}$")]):
    return await regional_prices_for_reference(request.app.state.db_pool, user.user_id,
                                               request.state.request_id, key)


@router.post("/market-values")
async def market_values(payload: ReferencePriceRequest, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)],
                        access: Annotated[dict, Depends(browser_access)]):
    items = await read_cached_reference_prices(request.app.state.db_pool, user.user_id, request.state.request_id,
                                           list(dict.fromkeys(payload.keys)))
    return jsonable_encoder({"items": items})


class BrowseIntake(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=3, max_length=80)
    condition: str | None = Field(default=None, max_length=80)
    seal_status: Literal["SEALED"] | None = None
    language: Literal['English','Japanese','Chinese','Korean','French','German','Italian','Spanish'] | None = None
    confirmed: Literal[True]

    @model_validator(mode="after")
    def physical(self):
        if self.condition is not None and self.condition not in CARD_CONDITIONS:
            raise ValueError("Choose a recognised card condition, or leave it unset")
        if self.condition and self.seal_status:
            raise ValueError("A sealed product cannot have a raw card condition")
        return self


def browse_note(payload: BrowseIntake) -> str:
    # Existing in-flight card additions did not contain the new optional field.
    body=payload.model_dump_json(exclude={'language'} if payload.language is None else None)
    digest = hashlib.sha256(body.encode()).hexdigest()
    return "Human-confirmed browse " + digest + " · " + payload.key + ". Physical printing requires Drop Rate review."


def intake_payload(item: dict, payload: BrowseIntake) -> ManualInventoryCreate:
    if payload.language and item['product_type']!='SEALED':
        raise HTTPException(422,'Card language comes from its exact reference')
    if item['product_type']=='SEALED' and item.get('language')=='Unknown':
        if not payload.language:raise HTTPException(422,'Choose the physical product language')
        item={**item,'language':payload.language}
    elif payload.language and item.get('language')!=payload.language:
        raise HTTPException(422,'Product language does not match this reference')
    if item["product_type"] == "CARD" and payload.seal_status:
        raise HTTPException(422, "A card cannot have a sealed product state")
    if item["product_type"] == "SEALED" and payload.seal_status != "SEALED":
        raise HTTPException(422, "Confirm that the product is sealed")
    fields = {"condition": payload.condition, "seal_status": payload.seal_status, "identity_confirmed": False,
              "notes": browse_note(payload)}
    if item.get("catalogue_id"):
        return ManualInventoryCreate(catalogue_id=item["catalogue_id"], **fields)
    return ManualInventoryCreate(new_catalogue=reference_product(item), **fields)


def reference_product(item: dict) -> ManualCatalogueCreate:
    # Only facts re-read from a released provider record can create an identity.
    try:
        return ManualCatalogueCreate(product_type=item['product_type'], game=item["game"],
            name=item["name"], set_name=item["set_name"], card_number=item["card_number"], variant=item["provider_id"],
            rarity=item.get("rarity") or "Unknown", language=item["language"])
    except ValidationError as exc:
        raise HTTPException(422, "This reference printing needs catalogue review before it can be added") from exc


# 7 Dec 2026: a library printing becomes its catalogue card in the database, with the finish in
# "variant" (or "Unknown") and the printing id in identity_key, the profile and a VERIFIED mapping
# (migration 20261207080000). reference_product() put the provider id in variant, which no price job
# can read; it remains only for the R2 partitions, whose identity key is the R2 reference key.
MATERIALIZE_PRINTING_SQL = "select tcg.materialize_reference_printing($1,$2,$3,$4,$5::jsonb)"


def is_library_printing(item: dict) -> bool:
    return (item.get("source_kind") == "REFERENCE" and item.get("product_type") == "CARD"
            and not item.get("catalogue_id") and bool(item.get("provider")) and bool(item.get("provider_id")))


async def materialize_library_printing(connection, item: dict, source: str) -> str:
    try:
        catalogue_id = await connection.fetchval(
            MATERIALIZE_PRINTING_SQL, item["provider"], item["system_code"], item["language"],
            item["provider_id"], json.dumps({"source": source}))
    except asyncpg.InsufficientPrivilegeError as exc:
        raise HTTPException(403, "Owner access is required to add this card") from exc
    except asyncpg.NoDataFoundError as exc:
        raise HTTPException(404, "Product is not available in the released catalogue") from exc
    except (asyncpg.CheckViolationError, asyncpg.RaiseError) as exc:
        raise HTTPException(409, "This printing was changed concurrently. Search again.") from exc
    if catalogue_id is None:
        raise HTTPException(409, "This printing was changed concurrently. Search again.")
    return str(catalogue_id)


class CatalogueSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=3, max_length=80)
    confirmed: Literal[True]


@router.post("/select")
async def select_product(payload: CatalogueSelection, request: Request,
                         user: Annotated[AuthenticatedUser, Depends(require_user)],
                         access: Annotated[dict, Depends(browser_access)]):
    """Link a human-selected printing for slab intake; never create inventory."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        if payload.key.startswith("x:"):
            item = await _r2_first_reference(connection, payload.key)
            if item["product_type"] != "CARD":
                raise HTTPException(422, "Graded selection supports cards only")
            if item["system_code"] not in GAME_BY_SYSTEM:
                raise HTTPException(422, "This card system needs catalogue review")
            # Validate server-resolved facts before writing the minimal shared
            # canonical identity. Selection never approves a physical printing.
            reference_product(item)
            catalogue = await r2_first_service.materialize(connection, item)
            return {"catalogue_id": str(catalogue["id"])}
        row = await connection.fetchrow(SOURCE_CTE + "select * from entries where key=$2", access["owner_id"], payload.key)
        if row is None:
            raise HTTPException(404, "Product is not available in the released catalogue")
        item = dict(row)
        if item["product_type"] != "CARD":
            raise HTTPException(422, "Graded selection supports cards only")
        if item.get("catalogue_id"):
            return {"catalogue_id": str(item["catalogue_id"])}
        if item["system_code"] not in GAME_BY_SYSTEM:
            raise HTTPException(422, "This card system needs catalogue review")
        if not is_library_printing(item):
            raise HTTPException(422, "This card needs catalogue review")
        # Profile/identity approval remains founder-only (the profile is NEEDS_REVIEW).
        return {"catalogue_id": await materialize_library_printing(connection, item, "SLAB_SELECTION")}


@router.post("/intake", status_code=201)
async def intake(payload: BrowseIntake, request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                 access: Annotated[dict, Depends(browser_access)],
                 idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)]):
    # Replays retain exactly the same payload even if reference data changes later.
    from .inventory_intake import _existing_receipt
    import json
    try:
        request_key = UUID(idempotency_key)
    except ValueError as exc:
        raise HTTPException(422, "Idempotency-Key must be a UUID") from exc
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        receipt = await _existing_receipt(connection, access["owner_id"], request_key)
        if receipt:
            response = receipt["response"]
            if isinstance(response, str): response = json.loads(response)
            if response.get("inventory", {}).get("notes") != browse_note(payload):
                raise HTTPException(409, "Idempotency-Key was already used with different details")
            return {**response, "replayed": True}
        if payload.key.startswith("x:"):
            item = await _r2_first_reference(connection, payload.key)
            # Validate condition/language/sealed rules before materialization;
            # never trust a client-supplied identity or silently approve it.
            intake_payload(item, payload)
            catalogue = await r2_first_service.materialize(connection, item)
            manual = intake_payload({**item, "catalogue_id": catalogue["id"]}, payload)
            # The minimal canonical row, inventory copy and idempotency receipt
            # either all commit or all roll back under the same owner context.
            return await _create_inventory_intake(manual, request, user, idempotency_key,
                                                 connection=connection)
        row = await connection.fetchrow(SOURCE_CTE + "select * from entries where key=$2", access["owner_id"], payload.key)
        if row is None:
            raise HTTPException(404, "Product is not available in the released catalogue")
        item = dict(row)
        if is_library_printing(item):
            # Validate the physical fields first, then make (or find) the printing's catalogue card.
            intake_payload(item, payload)
            item["catalogue_id"] = await materialize_library_printing(connection, item, "CATALOGUE_BROWSE_INTAKE")
    return await create_inventory_intake(intake_payload(item, payload), request, user, idempotency_key)
