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

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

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
       coalesce((select jsonb_agg(jsonb_build_object('printing', r.provider_id, 'set_name', s.name)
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
