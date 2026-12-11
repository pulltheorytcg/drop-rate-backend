"""Stored per-copy market values expire on their own (moved here 11 Dec 2026).

A copy's stored value (``inventory_items.market_value_minor``) stays only while its latest pricing
snapshot is still current:

- an eBay sold value (``LIVE_EBAY_MARKET_V1``, or five or more sold observations) whose newest sale
  is within 90 days (owner rule 4, 27 Nov 2026); or
- a Cardmarket guide estimate (``CARDMARKET_GUIDE_V1``) that still meets its identity and freshness
  checks (7 days).

Anything else is blanked. The snapshot itself is kept as dated history, and selling prices,
listings and payouts are never touched.

This rule used to run at the top of the Trawl sold-price job's hourly pass
(``live_market_refresh.refresh_pass``). That job is being retired: its provider stopped on 1 Nov 2026,
and the owner ruled out paid feeds on 29 Nov 2026. So the rule now has its own hourly step in
catalogue maintenance (``catalogue_maintenance.run_loop``). The SQL is the same text with ``now()``
passed in as ``$1``, so a stored value lapses on the same date as before.
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .db import user_connection

INTERVAL_SECONDS = 3600  # hourly, as the Trawl pass ran it

EXPIRY_SQL = """update tcg.inventory_items i set market_value_minor=null,
                  recommended_retail_minor=null,pricing_updated_at=null,updated_at=$1::timestamptz,version=version+1
                  where i.status in ('DRAFT','INSPECTION','APPROVED') and i.market_value_minor is not null
                    and exists(select 1 from tcg.pricing_snapshots s where s.id=i.latest_pricing_snapshot_id)
                    and not exists(select 1 from tcg.pricing_snapshots s where s.id=i.latest_pricing_snapshot_id
                      and s.algorithm_version='drop-rate-market-v4'
                      and s.inventory_id=i.id and s.owner_id=i.owner_id and s.catalogue_id=i.catalogue_id
                      and (((s.evidence->>'method'='LIVE_EBAY_MARKET_V1' or s.sold_observation_count>=5)
                        and s.evidence->'sources' @> '[{"source":"EBAY"}]'::jsonb
                        -- Owner rule 4 (27 Nov 2026): a sold value whose newest
                        -- sale is past the 90-day window is no longer current.
                        -- The snapshot stays as dated history.
                        and s.newest_observation_at>=$1::timestamptz-interval '90 days')
                      or (s.evidence->>'method'='CARDMARKET_GUIDE_V1' and s.sold_observation_count=0
                        and s.confidence<=0.60 and not s.auto_publish_eligible
                        and i.identity_confirmed and i.grading_company is null and i.grade is null
                        and i.condition in ('Near Mint','NM') and i.seal_status is null
                        and exists(select 1 from tcg.catalogue_market_snapshots cm
                          join tcg.catalogue_products p on p.id=cm.catalogue_id
                          where cm.id::text=s.evidence->>'catalogue_snapshot_id' and cm.catalogue_id=i.catalogue_id
                          and cm.evidence->>'method'='CATALOGUE_CARDMARKET_V1'
                          and tcg.cardmarket_reference_current(cm.evidence)
                          and cm.basis_language=i.language
                          and not exists(select 1 from tcg.market_source_mappings m where m.catalogue_id=p.id
                            and m.source='CARDMARKET' and m.match_status in ('REVIEW','REJECTED'))
                          and not exists(select 1 from tcg.provider_catalogue_mappings m where m.catalogue_id=p.id
                            and m.provider_language=i.language
                            and m.match_status in ('REVIEW','REJECTED'))
                          and cm.identity_digest=md5(concat_ws(chr(31),p.product_type,p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,p.language))
                          and cm.evidence_checked_at between $1::timestamptz-interval '7 days' and $1::timestamptz))))"""


async def expire_stale_values(connection, now: datetime) -> int:
    """Blank stored values that are no longer current at ``now``. Returns the number of copies."""

    result = await connection.execute(EXPIRY_SQL, now)
    try:
        return int(str(result).rsplit(" ", 1)[-1])
    except ValueError:
        return 0


async def expire_stale_values_pass(pool, actor: UUID, now: datetime) -> int:
    async with user_connection(pool, actor, str(uuid4())) as connection:
        await require_platform_admin(connection)
        return await expire_stale_values(connection, now)
