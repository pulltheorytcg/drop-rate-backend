"""Founders: held cards whose exact printing needs a person to pick, read only (7 Dec 2026).

A catalogue card whose library link is still REVIEW gets no price. On 7 Dec the 14 held ones left by
the old picture-approval step were checked (migration 20261207070000); four could not be decided
from the library alone: two or more printings of the same number in the same set (a PRB reprint and
its parallel, or a promo and its McDonald's version). A person decides from the seller's photo.

This lists every held card with a REVIEW link, the printing it is linked to and the other printings
of that number from the same provider and language, so the pick is quick. Nothing is written.

Founder only: GET /api/v1/founder/library/needs-printing-pick
"""
from __future__ import annotations

import json
import logging
from typing import Annotated
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .catalogue_library_links import INSERT_SQL, PRINTING_OWNER_SQL
from .db import user_connection

logger = logging.getLogger(__name__)

PICK_SQL = """
select p.id as catalogue_id, p.game, p.name, p.set_name, p.card_number, p.language,
       'REVIEW_LINK'::text as reason,
       m.source_provider as provider, m.provider_id as linked_printing,
       (select count(*) from tcg.inventory_items i where i.catalogue_id = p.id)::int as held,
       coalesce((select jsonb_agg(jsonb_build_object('printing', r2.provider_id, 'set_name', s2.name)
                                  order by r2.provider_id)
                 from tcg.reference_cards r join tcg.reference_cards r2
                   on (r2.provider, r2.system_code, r2.language, r2.card_number)
                    = (r.provider, r.system_code, r.language, r.card_number)
                 join tcg.reference_sets s2
                   on (s2.provider, s2.system_code, s2.language, s2.set_id)
                    = (r2.provider, r2.system_code, r2.language, r2.set_id)
                 where (r.provider, r.system_code, r.language, r.provider_id)
                     = (m.source_provider, m.system_code, m.provider_language, m.provider_id)), '[]'::jsonb) as printings
from tcg.provider_catalogue_mappings m
join tcg.catalogue_products p on p.id = m.catalogue_id
where m.match_status = 'REVIEW' and m.provider_entity_type = 'CARD_PRINTING'
  and exists (select 1 from tcg.inventory_items i where i.catalogue_id = p.id)
order by p.game, p.card_number, p.name
limit 200
"""

# 7 Dec 2026 (migration 20261207090000): a card that still holds a library provider id in
# "variant" because a copy is live on a channel was left out of the finish backfill, so no live
# listing's identity changed. A person picks its finish once the listing allows it.
LIVE_LEGACY_SQL = """
select p.id as catalogue_id, p.game, p.name, p.set_name, p.card_number, p.language,
       'LISTED_KEEPS_PRINTING_CODE'::text as reason,
       r.provider, r.provider_id as linked_printing,
       (select count(*) from tcg.inventory_items i where i.catalogue_id = p.id)::int as held,
       '[]'::jsonb as printings,
       array_remove(array[
         case when exists(select 1 from tcg.inventory_items i join tcg.shopify_inventory_links l on l.inventory_id = i.id
                           where i.catalogue_id = p.id) then 'Shopify' end,
         case when exists(select 1 from tcg.inventory_items i join tcg.ebay_inventory_links l on l.inventory_id = i.id
                           where i.catalogue_id = p.id) then 'eBay' end,
         case when exists(select 1 from tcg.inventory_items i join tcg.whatnot_inventory_links l on l.inventory_id = i.id
                           where i.catalogue_id = p.id) then 'Whatnot' end], null) as listed_on
from tcg.catalogue_products p
join tcg.reference_cards r on r.provider_id = p.variant and r.language = p.language
where p.product_type = 'CARD'
  and exists (select 1 from tcg.inventory_items i where i.catalogue_id = p.id
                and (i.sale_intent = 'FOR_SALE' or i.status in ('SOLD','RESERVED')
                     or exists(select 1 from tcg.shopify_inventory_links l where l.inventory_id = i.id)
                     or exists(select 1 from tcg.ebay_inventory_links l where l.inventory_id = i.id)
                     or exists(select 1 from tcg.whatnot_inventory_links l where l.inventory_id = i.id)
                     or exists(select 1 from tcg.listing_inventory_members l where l.inventory_id = i.id)))
order by p.game, p.card_number, p.name
limit 200
"""

# 7 Dec 2026 (migration 20261207160000): held cards in a library game with no usable printing link
# at all (no VERIFIED '' link and no link keyed with the card's own finish) were left unlinked by the
# legacy-link batch because no printing matched for certain: promo, pre-release, tournament or
# reprint wording, two candidate printings, or none in the library. A card whose printing is
# already the standard link of another catalogue card with the same number and name is marked
# POSSIBLE_DUPLICATE; cards are never merged here. Cards of unknown language are on the
# language-answer list instead.
NO_LINK_SQL = """
select p.id as catalogue_id, p.game, p.name, p.set_name, p.card_number, p.language,
       case when dup.provider_id is not null then 'POSSIBLE_DUPLICATE' else 'NO_PRINTING_LINK' end as reason,
       dup.provider, dup.provider_id as linked_printing, dup.catalogue_id as duplicate_of,
       (select count(*) from tcg.inventory_items i where i.catalogue_id = p.id)::int as held,
       coalesce((select jsonb_agg(jsonb_build_object(
                    'printing', r.provider_id, 'set_name', s.name, 'provider', r.provider, 'name', r.name,
                    'rarity', r.rarity, 'image_url', nullif(btrim(r.image_url), ''),
                    'taken', exists (select 1 from tcg.provider_catalogue_mappings t
                                      where (t.source_provider, t.provider_id, t.provider_language)
                                          = (r.provider, r.provider_id, r.language)
                                        and t.provider_entity_type = 'CARD_PRINTING' and t.provider_variant_key = ''
                                        and t.catalogue_id <> p.id))
                                  order by r.provider_id)
                 from tcg.reference_cards r
                 join tcg.reference_sets s on (s.provider, s.system_code, s.language, s.set_id)
                                            = (r.provider, r.system_code, r.language, r.set_id)
                 where r.system_code = pr.system_code and r.language = p.language
                   and r.card_number = p.card_number), '[]'::jsonb) as printings
from tcg.catalogue_products p
join tcg.catalogue_product_profiles pr on pr.catalogue_id = p.id
left join lateral (
    select q.id as catalogue_id, m.source_provider as provider, m.provider_id
      from tcg.catalogue_products q
      join tcg.provider_catalogue_mappings m on m.catalogue_id = q.id
      join tcg.reference_cards rn on (rn.provider, rn.system_code, rn.language, rn.provider_id)
                                   = (m.source_provider, m.system_code, m.provider_language, m.provider_id)
     where q.id <> p.id and q.game = p.game and q.language = p.language and q.card_number = p.card_number
       and m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
       and m.provider_variant_key = '' and starts_with(lower(p.name), lower(rn.name))
     order by q.id limit 1) dup on true
where p.product_type = 'CARD' and nullif(btrim(p.language), '') is not null
  and pr.system_code in ('POKEMON_TCG', 'ONE_PIECE_CARD_GAME', 'DRAGON_BALL_SUPER_MASTERS',
                         'DRAGON_BALL_SUPER_FUSION_WORLD')
  and exists (select 1 from tcg.inventory_items i where i.catalogue_id = p.id and i.status not in ('WITHDRAWN', 'SOLD'))
  and not exists (select 1 from tcg.provider_catalogue_mappings m
                   where m.catalogue_id = p.id and m.provider_entity_type = 'CARD_PRINTING'
                     and (m.match_status = 'REVIEW'
                          or (m.match_status = 'VERIFIED' and m.provider_language = p.language
                              and m.provider_variant_key in ('', p.variant))))
  and not exists (select 1 from tcg.reference_cards r where r.provider_id = p.variant and r.language = p.language)
order by (dup.provider_id is null), p.game, p.card_number, p.name
limit 200
"""

router = APIRouter(prefix="/api/v1/founder/library", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/needs-printing-pick")
async def needs_printing_pick(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: held cards whose printing a person must pick from the seller's photo."""
    request_id = getattr(request.state, "request_id", None) or f"printing-pick:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(row) for row in await connection.fetch(PICK_SQL)]
        rows += [dict(row) for row in await connection.fetch(LIVE_LEGACY_SQL)]
        rows += [dict(row) for row in await connection.fetch(NO_LINK_SQL)]
    return {"mode": "READ_ONLY", "count": len(rows), "items": rows,
            "note": "A card with a REVIEW link, no printing link, or one still holding a printing code while "
                    "listed, gets no price until a person picks its exact printing or finish. A possible "
                    "duplicate is never merged here."}


# --- The founder's pick (7 Dec 2026) -------------------------------------------------------------
# One tap on a candidate printing writes the card's VERIFIED '' link through the same insert the
# library-link tools use (validated and audited by the mappings' own triggers). Only for a held
# card with a language, no usable link and no REVIEW link; only a printing of the card's own
# number in its own system and language; never a printing that is already another catalogue card's
# (a possible duplicate is shown, never merged).
PICK_RULE = "FOUNDER_PRINTING_PICK_20261207"
PICK_CARD_SQL = """
select p.id, p.language, p.card_number, p.variant, pr.system_code,
       exists (select 1 from tcg.inventory_items i where i.catalogue_id = p.id
                 and i.status not in ('WITHDRAWN', 'SOLD')) as held,
       exists (select 1 from tcg.provider_catalogue_mappings m
                where m.catalogue_id = p.id and m.provider_entity_type = 'CARD_PRINTING'
                  and m.match_status = 'VERIFIED' and m.provider_language = p.language
                  and m.provider_variant_key in ('', p.variant)) as linked,
       exists (select 1 from tcg.provider_catalogue_mappings m
                where m.catalogue_id = p.id and m.match_status = 'REVIEW') as review
from tcg.catalogue_products p
join tcg.catalogue_product_profiles pr on pr.catalogue_id = p.id
where p.id = $1 and p.product_type = 'CARD'
"""
PICK_CANDIDATE_SQL = """
select r.provider, r.system_code, r.language, r.provider_id, r.source_url
from tcg.reference_cards r
where (r.provider, r.system_code, r.language, r.provider_id) = ($1, $2, $3, $4) and r.card_number = $5
"""


class PrintingPick(BaseModel):
    model_config = ConfigDict(extra="forbid")
    catalogue_id: UUID
    provider: str = Field(min_length=1, max_length=80)
    provider_id: str = Field(min_length=1, max_length=200)


@router.post("/printing-pick")
async def pick_printing(payload: PrintingPick, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Link one held card to the printing the founder picked. Refuses anything not certain."""
    request_id = getattr(request.state, "request_id", None) or f"printing-pick:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        card = await connection.fetchrow(PICK_CARD_SQL, payload.catalogue_id)
        if card is None:
            raise HTTPException(404, "Card not found")
        if not card["held"]:
            raise HTTPException(409, "Nobody holds this card")
        if not card["language"]:
            raise HTTPException(409, "Answer the card's language first (Card language answers)")
        if card["linked"]:
            raise HTTPException(409, "This card is already linked to a printing")
        if card["review"]:
            raise HTTPException(409, "This card has a printing waiting for review")
        candidate = await connection.fetchrow(PICK_CANDIDATE_SQL, payload.provider, card["system_code"],
                                              card["language"], payload.provider_id, card["card_number"])
        if candidate is None:
            raise HTTPException(422, "That printing is not one of this card's printings")
        owner = await connection.fetchval(PRINTING_OWNER_SQL, payload.provider, payload.provider_id,
                                          card["language"], None)
        if owner is not None and str(owner) != str(payload.catalogue_id):
            raise HTTPException(409, "Possible duplicate: this printing already belongs to another catalogue "
                                     "card. Cards are never merged here.")
        source = candidate["source_url"] if str(candidate["source_url"] or "").startswith("https://") else None
        metadata = {"source": PICK_RULE, "rule": PICK_RULE, "picked_by": str(user.user_id),
                    "printing": f"{payload.provider}:{card['language']}:{payload.provider_id}"}
        try:
            inserted = await connection.fetchval(
                INSERT_SQL, payload.catalogue_id, card["system_code"], payload.provider, payload.provider_id,
                card["language"], source, user.user_id, json.dumps(metadata), "")
        except asyncpg.PostgresError as exc:
            raise HTTPException(409, f"The database refused the link ({exc.sqlstate})") from exc
        if not inserted:
            raise HTTPException(409, "This printing was linked meanwhile")
    logger.info("FOUNDER_PRINTING_PICK catalogue=%s printing=%s actor=%s", payload.catalogue_id,
                metadata["printing"], user.user_id)
    return {"status": "LINKED", "catalogue_id": str(payload.catalogue_id), "printing": metadata["printing"]}


# --- Unknown finish: one tap per held copy (7 Dec 2026) ------------------------------------------
# Held copies whose catalogue card's finish is "Unknown" never price. The founder taps the finish;
# the page calls POST /api/v1/inventory/{id}/finish (tcg.set_inventory_finish: founder allowed,
# the game's finishes only, refused while the copy is for sale, reserved or on any channel).
FINISH_PICK_SQL = """
select i.id as inventory_id, p.id as catalogue_id, p.game, p.name, p.card_number, p.set_name, p.language,
       pr.system_code,
       (i.sale_intent = 'FOR_SALE' or i.status = 'RESERVED'
        or exists (select 1 from tcg.shopify_inventory_links l where l.inventory_id = i.id)
        or exists (select 1 from tcg.ebay_inventory_links l where l.inventory_id = i.id)
        or exists (select 1 from tcg.whatnot_inventory_links l where l.inventory_id = i.id)
        or exists (select 1 from tcg.listing_inventory_members l where l.inventory_id = i.id)) as listed,
       (select nullif(btrim(r.image_url), '') from tcg.provider_catalogue_mappings m
          join tcg.reference_cards r on (r.provider, r.system_code, r.language, r.provider_id)
                                      = (m.source_provider, m.system_code, m.provider_language, m.provider_id)
         where m.catalogue_id = p.id and m.match_status = 'VERIFIED' and r.language = p.language
           and nullif(btrim(r.image_url), '') is not null
         limit 1) as image_url
from tcg.inventory_items i
join tcg.catalogue_products p on p.id = i.catalogue_id and p.product_type = 'CARD' and p.variant = 'Unknown'
join tcg.catalogue_product_profiles pr on pr.catalogue_id = p.id
where i.status not in ('WITHDRAWN', 'SOLD')
order by listed, p.game, p.card_number, p.name
limit 300
"""
GAME_FINISHES = {"POKEMON_TCG": ["Normal", "Holofoil", "Reverse Holofoil"],
                 "ONE_PIECE_CARD_GAME": ["Normal", "Foil"],
                 "DRAGON_BALL_SUPER_MASTERS": ["Normal", "Foil"],
                 "DRAGON_BALL_SUPER_FUSION_WORLD": ["Normal", "Foil"]}


@router.get("/finish-pick")
async def finish_pick(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: held copies with an Unknown finish, each with its game's finishes."""
    request_id = getattr(request.state, "request_id", None) or f"finish-pick:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(row) for row in await connection.fetch(FINISH_PICK_SQL)]
    for row in rows:
        row["finishes"] = GAME_FINISHES.get(row.get("system_code") or "", [])
    return {"mode": "READ_ONLY", "count": len(rows), "items": rows,
            "note": "Tap a finish to move the copy to that finish's card. A copy for sale or on a channel "
                    "cannot change: take it off sale first."}
