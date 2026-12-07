"""Two read-only founder alerts about sold cards (8 Dec 2026, test-sale readiness).

* SALE_NOT_POSTED: a card sold (paid order, card SOLD) more than ``POSTED_AFTER_DAYS`` days ago that
  nobody has marked posted. Its money can never be released (funds_release needs delivery, which
  needs posting), and the buyer may be waiting. On 8 Dec this was the three eBay sales of
  29-30 Nov.
* PAID_ORDER_CANCELLED_NOT_REFUNDED: an order cancelled after it was paid, with no refund recorded,
  while its card is still SOLD. A cancel without a refund only changes the order's status, so the
  card stays off sale and the ledger still shows the sale.

Both are shown on the founders' Action Required list (category CHANNEL) with the order and the
inventory item, and nothing else happens: no money, ownership, allocation, listing or price
changes, and neither code holds a release or a payout (they are not in ORDER_HOLD_CODES). An alert
closes by itself when the card is marked posted, refunded or relisted. One a founder dismissed is
not raised again.

Each has its own switch, read fail-safe (a malformed value logs a warning and keeps the default):
TCG_SALE_NOT_POSTED_ALERT_ENABLED and TCG_CANCELLED_NOT_REFUNDED_ALERT_ENABLED, both on by default
because they only show information. Runs hourly in the funds-release loop as the system admin.
"""
from __future__ import annotations

import logging
import os
from typing import Any
from uuid import UUID

from .access_control import require_platform_admin
from .channel_alerts import (
    PAID_ORDER_CANCELLED_NOT_REFUNDED, SALE_NOT_POSTED, _dedupe_key, clear_channel_alert, raise_channel_alert,
)
from .db import user_connection

log = logging.getLogger(__name__)

POSTED_AFTER_DAYS = 7
NOT_POSTED_SETTING = "TCG_SALE_NOT_POSTED_ALERT_ENABLED"
CANCELLED_SETTING = "TCG_CANCELLED_NOT_REFUNDED_ALERT_ENABLED"
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}

NOT_POSTED_SQL = """
select oi.id as order_item_id, o.id as order_id, o.source, coalesce(o.order_number, o.source_reference) as order_ref,
       o.placed_at, i.id as inventory_id, i.inventory_code
from tcg.order_items oi
join tcg.orders o on o.id = oi.order_id
join tcg.inventory_items i on i.id = oi.inventory_id
left join tcg.order_item_fulfilments f on f.order_item_id = oi.id
where o.status in ('PAID', 'PARTIALLY_REFUNDED')
  and i.status = 'SOLD'
  and o.placed_at < now() - make_interval(days => $1)
  and f.posted_at is null
order by o.placed_at
limit 200
"""

CANCELLED_SQL = """
select oi.id as order_item_id, o.id as order_id, o.source, coalesce(o.order_number, o.source_reference) as order_ref,
       o.placed_at, i.id as inventory_id, i.inventory_code
from tcg.order_items oi
join tcg.orders o on o.id = oi.order_id
join tcg.inventory_items i on i.id = oi.inventory_id
where o.status = 'CANCELLED'
  and i.status = 'SOLD'
  and not exists (select 1 from tcg.refund_events r where r.order_item_id = oi.id)
order by o.placed_at
limit 200
"""

OPEN_SQL = """
select dedupe_key, status from tcg.action_required_items
where code = $1 and status in ('OPEN', 'DISMISSED')
"""


def switch(name: str, default: bool = True) -> bool:
    """On/off from the environment; anything unreadable keeps the default and logs a warning."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    log.warning("SETTING_INVALID_FALLBACK name=%s fallback=%s", name, default)
    return default


def reference(row: Any) -> str:
    """One alert per sold card: the order and the item."""
    return f"{row['order_ref']} · {row['inventory_code'] or row['inventory_id']}"


def metadata(row: Any) -> dict[str, Any]:
    return {"order_id": str(row["order_id"]), "order_item_id": str(row["order_item_id"]),
            "inventory_id": str(row["inventory_id"]), "inventory_code": row["inventory_code"],
            "source": row["source"], "placed_at": row["placed_at"].isoformat() if row["placed_at"] else None,
            "read_only": True}


async def _one(pool: Any, actor: UUID, code: str, sql: str, *args: Any) -> dict[str, int]:
    async with user_connection(pool, actor, f"sale-alerts:{code}", readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(sql, *args)]
        existing = {r["dedupe_key"]: r["status"] for r in await connection.fetch(OPEN_SQL, code)}
    wanted = {_dedupe_key(code, reference(row)): row for row in rows}
    raised = cleared = skipped = 0
    for key, row in wanted.items():
        if existing.get(key) == "DISMISSED":
            skipped += 1  # a founder already looked at it
            continue
        if existing.get(key) != "OPEN" and await raise_channel_alert(pool, code, reference(row),
                                                                     metadata=metadata(row)):
            raised += 1
    prefix = f"{code.lower()}:"
    for key, status in existing.items():
        if status == "OPEN" and key not in wanted and key.startswith(prefix):
            await clear_channel_alert(pool, code, key[len(prefix):])
            cleared += 1
    return {"found": len(rows), "raised": raised, "cleared": cleared, "dismissed_kept": skipped}


async def run_sale_alerts(pool: Any, actor: UUID) -> dict[str, int]:
    """One read-only pass. Returns counts per alert; never changes anything but the alert list."""
    counts: dict[str, int] = {}
    if switch(NOT_POSTED_SETTING):
        for name, value in (await _one(pool, actor, SALE_NOT_POSTED, NOT_POSTED_SQL, POSTED_AFTER_DAYS)).items():
            counts[f"not_posted_{name}"] = value
    if switch(CANCELLED_SETTING):
        for name, value in (await _one(pool, actor, PAID_ORDER_CANCELLED_NOT_REFUNDED, CANCELLED_SQL)).items():
            counts[f"cancelled_{name}"] = value
    return counts
