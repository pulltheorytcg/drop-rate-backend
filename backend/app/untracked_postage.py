"""Which sold cards go by the buyer's cheaper untracked option (owner decision 30 Dec 2026).

Switched OFF by default (``TCG_UNTRACKED_POSTAGE_ENABLED``). While off nothing
here is read and every order follows the 29 Nov rule (tracked, or Special
Delivery over £75).

The evidence is ``tcg.shopify_delivery_accounts``: one row per Shopify order,
written once from the signed paid-order webhook and never changed. It holds the
exact title of the order's only shipping line, the delivery country and the
goods total. ``posting_rules.buyer_chose_untracked`` decides from it; anything
missing or unclear means tracked.

That table is private to platform admins, and a seller cannot see the other
sellers' cards on a shared order. So the read runs as the configured system
admin and only a yes/no per card is returned: no money, address, other owner or
shipping detail leaves this module. Callers must still apply their own owner
check. The read opens its own connection, so call it outside any open one.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Iterable
from uuid import UUID

from .access_control import require_platform_admin
from .db import user_connection
from .posting_rules import buyer_chose_untracked
from .settings import get_settings

log = logging.getLogger(__name__)

EVIDENCE_SQL = """
select oi.id as order_item_id, a.delivery_service, a.destination_country, a.evidence_status,
       a.qualifying_merchandise_minor,
       array(select x.net_sale_minor from tcg.order_items x where x.order_id=o.id) as card_sale_minors
from tcg.order_items oi
join tcg.orders o on o.id=oi.order_id and o.source='SHOPIFY'
join tcg.shopify_delivery_accounts a
  on a.order_id=o.id and a.shopify_order_reference=o.source_reference
where oi.id = any($1::uuid[])
"""


def untracked_postage_enabled() -> bool:
    """Master switch. Default OFF; only the word "true" turns it on."""

    return os.getenv("TCG_UNTRACKED_POSTAGE_ENABLED", "false").strip().lower() == "true"


async def untracked_order_items(pool: Any, request_id: str, order_item_ids: Iterable[UUID]) -> set[UUID]:
    """The given sold cards that go untracked. Never raises: any failure means tracked."""

    ids = list(order_item_ids)
    if not ids or not untracked_postage_enabled():
        return set()
    actor = get_settings().catalogue_maintenance_actor_user_id
    if not actor:
        log.error("UNTRACKED_POSTAGE_NO_ACTOR")
        return set()
    try:
        async with user_connection(pool, UUID(str(actor)), f"{request_id}:untracked-postage") as connection:
            await require_platform_admin(connection)
            rows = await connection.fetch(EVIDENCE_SQL, ids)
        return {row["order_item_id"] for row in rows if buyer_chose_untracked(row)}
    except Exception as exc:  # noqa: BLE001 - unreadable evidence means tracked, never an error page
        log.warning("UNTRACKED_POSTAGE_READ_FAILED type=%s", type(exc).__name__)
        return set()
