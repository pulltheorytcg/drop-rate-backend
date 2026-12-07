"""Founders: cards with no picture, by game and language, read only (7 Dec 2026).

Scan test, 7 Dec: English Kaido P-040 showed in search with no artwork. A catalogue card's picture
comes from its approved stock picture or from a card-library printing it is VERIFIED-linked to, in
the same language (never another language's picture). The English promo rows added on 7 Dec had
neither, and nothing counted them. This counts, so it cannot hide again:

* library: card-library printings (tcg.reference_cards) with no picture URL;
* catalogue: catalogue cards search can show (CARD rows, sports cards and figures only once
  verified) with neither an approved same-language front picture nor a VERIFIED link to a
  same-language library printing that has a picture.

Founder only: GET /api/v1/founder/library/missing-pictures
"""
from __future__ import annotations

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

LIBRARY_SQL = """
select system_code, language, count(*)::int as total,
       (count(*) filter (where nullif(btrim(image_url), '') is null))::int as no_picture
from tcg.reference_cards
group by 1, 2
order by no_picture desc, system_code, language
"""

CATALOGUE_SQL = """
select p.game, coalesce(nullif(btrim(p.language), ''), 'Unknown') as language, count(*)::int as total,
       (count(*) filter (where not exists (
            select 1 from tcg.media_assets m
            where m.catalogue_id = p.id and m.scope in ('CANONICAL_CARD', 'CANONICAL_PRODUCT')
              and m.side = 'FRONT' and m.media_kind = 'IMAGE' and m.approval_status = 'APPROVED'
              and m.rights_status = 'VERIFIED' and m.rights_tier = 'STOREFRONT_ALLOWED'
              and m.source_status = 'ACTIVE' and m.revoked_at is null
              and coalesce(m.shopify_cdn_url, m.public_source_url) is not null
              and (nullif(btrim(p.language), '') is null
                   or lower(btrim(coalesce(m.media_language, ''))) = lower(btrim(p.language))))
          and not exists (
            select 1 from tcg.provider_catalogue_mappings x
            join tcg.reference_cards r on (r.provider, r.system_code, r.language, r.provider_id)
                                        = (x.source_provider, x.system_code, x.provider_language, x.provider_id)
            where x.catalogue_id = p.id and x.provider_entity_type = 'CARD_PRINTING'
              and x.match_status = 'VERIFIED' and r.language = p.language
              and nullif(btrim(r.image_url), '') is not null)))::int as no_picture
from tcg.catalogue_products p
left join tcg.catalogue_product_profiles pr on pr.catalogue_id = p.id
where p.product_type = 'CARD'
  and (coalesce(pr.system_code, '') not in ('SPORTS_CARDS', 'FIGURES') or pr.identity_status = 'VERIFIED')
group by 1, 2
order by no_picture desc, p.game, 2
"""

router = APIRouter(prefix="/api/v1/founder/library", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


def shape(rows) -> list[dict]:
    return [dict(row) for row in rows]


@router.get("/missing-pictures")
async def missing_pictures(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: cards with no picture, by game and language."""
    request_id = getattr(request.state, "request_id", None) or f"missing-pictures:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        library = shape(await connection.fetch(LIBRARY_SQL))
        catalogue = shape(await connection.fetch(CATALOGUE_SQL))
    return {"mode": "READ_ONLY", "library": library, "catalogue": catalogue,
            "library_no_picture": sum(r["no_picture"] for r in library),
            "catalogue_no_picture": sum(r["no_picture"] for r in catalogue),
            "note": "A card is never given another language's picture; one with none shows a labelled "
                    "placeholder in search."}
