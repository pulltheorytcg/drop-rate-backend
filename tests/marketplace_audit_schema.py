"""Create ``tcg.marketplace_audit_events`` in a disposable test database, as production has it.

The order-path schema snapshot (tests/fixtures/shopify_order_schema.sql) does not
include the app's audit table. Payout approval and sending write to it (tcg_api
may not write tcg.audit_events), so the payout PostgreSQL tests build it from
the real migrations: the original table, grants and policies, then each change
to its entity-type check.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = ROOT / "migrations" / "007_listing_reservation_engine.sql"
CHANGES = [ROOT / "database" / "migrations" / name for name in (
    "20261104122307_ebay_marketplace_audit_entity.sql",
    "20261202200000_marketplace_audit_app_entities.sql",
)]


async def ensure_marketplace_audit_events(db) -> None:
    if await db.fetchval("select to_regclass('tcg.marketplace_audit_events') is not null"):
        return
    original = ORIGINAL.read_text(encoding="utf-8")
    async with db.transaction():
        await db.execute(original[original.index("create table if not exists tcg.marketplace_audit_events ("):])
        for path in CHANGES:
            await db.execute(path.read_text(encoding="utf-8"))
