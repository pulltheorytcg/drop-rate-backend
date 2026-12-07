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
    return {"mode": "READ_ONLY", "count": len(rows), "items": rows,
            "note": "A card with a REVIEW link gets no price until a person picks its exact printing."}
