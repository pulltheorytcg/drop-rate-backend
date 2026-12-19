"""Founders: picture and price coverage by product line and language, read only (7 Dec 2026).

For every catalogue product, by line (profile system code, else game, else product type) and
language, this counts how many have no picture, no price, and neither. It splits the ones a seller
holds or lists (an inventory item that is not WITHDRAWN or SOLD) from catalogue-only rows, and puts
the held rows first so the gaps sellers feel come first.

* Picture: an approved, rights-verified front picture; or a VERIFIED link to a library printing in
  the same language with a picture; or a reviewed reference image on the profile.
* Price: a catalogue snapshot checked in the last 7 days; or an unexpired book asking price; or an
  eligible Cardmarket quote under 7 days old on a VERIFIED link in the same language.

These are catalogue-level measures, not the per-collection values a seller sees. Comic and manga
covers from the book-cover path are not counted, so their picture gap reads high; the book report
(GET /api/v1/founder/book-coverage/report) counts them. Books hidden as out of scope are left out.

Founder only: GET /api/v1/founder/library/coverage
"""
from __future__ import annotations

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

COVERAGE_SQL = """
with c as (
  select p.id,
         coalesce(nullif(btrim(pr.system_code), ''), nullif(btrim(p.game), ''), p.product_type) as line,
         coalesce(nullif(btrim(p.language), ''), 'Unknown') as language,
         exists (select 1 from tcg.inventory_items i
                 where i.catalogue_id = p.id and i.status not in ('WITHDRAWN', 'SOLD')) as held,
         (exists (select 1 from tcg.media_assets m
                  where m.catalogue_id = p.id and m.scope in ('CANONICAL_CARD', 'CANONICAL_PRODUCT')
                    and m.side = 'FRONT' and m.approval_status = 'APPROVED' and m.rights_status = 'VERIFIED'
                    and m.revoked_at is null and coalesce(m.shopify_cdn_url, m.public_source_url) is not null)
          or exists (select 1 from tcg.provider_catalogue_mappings x
                     join tcg.reference_cards r on (r.provider, r.system_code, r.language, r.provider_id)
                                                 = (x.source_provider, x.system_code, x.provider_language, x.provider_id)
                     where x.catalogue_id = p.id and x.match_status = 'VERIFIED' and r.language = p.language
                       and nullif(btrim(r.image_url), '') is not null)
          or nullif(btrim(pr.attributes->>'inventory_reference_image_url'), '') is not null) as picture,
         (exists (select 1 from tcg.catalogue_market_snapshots s
                  where s.catalogue_id = p.id and s.evidence_checked_at > now() - interval '7 days')
          or exists (select 1 from tcg.book_asking_prices b
                     where b.catalogue_id = p.id and b.expires_at > now() and b.asking_median_minor > 0)
          or exists (select 1 from tcg.provider_catalogue_mappings x
                     join tcg.reference_market_prices m on (m.provider, m.system_code, m.language, m.provider_id)
                                                         = (x.source_provider, x.system_code, x.provider_language, x.provider_id)
                     cross join lateral jsonb_array_elements(m.quotes) q
                     where x.catalogue_id = p.id and x.match_status = 'VERIFIED' and x.provider_language = p.language
                       and m.pricing_updated_at > now() - interval '7 days'
                       and coalesce(q->>'physical_valuation_eligible', 'true') <> 'false'
                       and (q->>'price_gbp_minor')::int > 0)) as price
  from tcg.catalogue_products p
  left join tcg.catalogue_product_profiles pr on pr.catalogue_id = p.id
  -- Books hidden as out of scope (4 Dec 2026) are not shown to anyone, so they are not a gap.
  where pr.identity_status is distinct from 'HIDDEN_OUT_OF_SCOPE'
)
select line, language, held, count(*)::int as total,
       (count(*) filter (where not picture))::int as no_picture,
       (count(*) filter (where not price))::int as no_price,
       (count(*) filter (where not picture and not price))::int as neither
from c
group by 1, 2, 3
order by held desc, total desc, line, language
"""

router = APIRouter(prefix="/api/v1/founder/library", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


def summarise(rows: list[dict]) -> dict:
    """Totals for the held rows and the catalogue-only rows."""
    out = {}
    for key, held in (("held", True), ("catalogue_only", False)):
        part = [r for r in rows if r["held"] is held]
        out[key] = {name: sum(r[name] for r in part) for name in ("total", "no_picture", "no_price", "neither")}
    return out


@router.get("/coverage")
async def coverage(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: picture and price gaps by line and language, held by sellers first."""
    request_id = getattr(request.state, "request_id", None) or f"coverage:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(row) for row in await connection.fetch(COVERAGE_SQL)]
    return {"mode": "READ_ONLY", "rows": rows, "totals": summarise(rows),
            "note": "Held means a seller holds or lists it. Catalogue-level measures; comic and manga "
                    "book covers are not counted as pictures here."}
