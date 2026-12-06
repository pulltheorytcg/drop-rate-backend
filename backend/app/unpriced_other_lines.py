"""A founder alert for stock in lines with no price path yet: Naruto, sports cards, figures (6 Dec 2026).

Lead decision (6 Dec 2026): these lines get no scheduled eBay look-ups while nobody holds any of
them. Naruto library rows have no language, and sports cards and figures have no exact-printing
library, so the asking pipeline cannot price them safely. Instead, the first time a stock item in one
of these lines exists with no current price, a founder sees it the same day, and its price path is
built against that real item.

One Action Required item (PRICING, HIGH) per such stock item, on the maintenance admin's own owner like
the other automation alerts. It closes by itself once the item has a current price or leaves stock.
Read-only otherwise: no provider is called and no price is set. Called once an hour from the daily
catalogue pass, next to the source-freshness check; never raises into it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from .action_required import resolve_action_required, upsert_action_required
from .source_freshness import ADMIN_OWNER_SQL, OPEN_SQL

log = logging.getLogger(__name__)

CODE = "STOCK_LINE_NOT_PRICED"
KEY_PREFIX = "stock_line_not_priced:"
LINES_SQL = """select i.id as inventory_id, i.inventory_code, p.name, p.game, p.product_type,
       pr.system_code, i.language
from tcg.inventory_items i
join tcg.catalogue_products p on p.id=i.catalogue_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
where i.status not in ('SOLD','WITHDRAWN')
  and (p.product_type='FIGURE' or p.game ilike '%naruto%' or p.game ilike 'sport%'
       or pr.system_code like 'NARUTO%' or pr.system_code like 'SPORT%')
  and not exists(select 1 from tcg.catalogue_market_snapshots s where s.catalogue_id=p.id
                 and s.market_value_minor>0 and s.evidence_checked_at>=$1::timestamptz - interval '7 days')
order by i.id"""
OPEN_KEYS_SQL = """select dedupe_key from tcg.action_required_items
where owner_id=$1 and status='OPEN' and dedupe_key like 'stock_line_not_priced:%'"""


def line_of(row: dict[str, Any]) -> str:
    system = str(row.get("system_code") or "")
    game = str(row.get("game") or "").casefold()
    if system.startswith("NARUTO") or "naruto" in game:
        return "Naruto"
    if row.get("product_type") == "FIGURE":
        return "Figures"
    return "Sports cards"


def texts(row: dict[str, Any]) -> tuple[str, str, str]:
    line = line_of(row)
    return (f"{line} stock has no price: {row.get('name') or row.get('inventory_code')}",
            f"{row.get('inventory_code')} is in stock with no current price. {line} has no automatic price "
            "source yet (lead decision 6 Dec 2026: none is built until stock exists).",
            "Set the Store Price by hand for now, and ask for this line's eBay asking price path to be built "
            "against this item. Closes by itself once the item has a current price or leaves stock.")


async def check_and_alert(connection, *, now: datetime | None = None, actor_user_id: UUID) -> dict[str, Any]:
    """Open an item per unpriced stock item in these lines; close the rest. Inside the caller's admin transaction."""
    now = now or datetime.now(timezone.utc)
    owner_id = await connection.fetchval(ADMIN_OWNER_SQL)
    if owner_id is None:
        raise PermissionError("Unpriced-line alerts need a platform-admin actor")
    rows = [dict(r) for r in await connection.fetch(LINES_SQL, now)]
    wanted = {f"{KEY_PREFIX}{row['inventory_id']}": row for row in rows}
    report = {"unpriced": len(rows), "opened": 0, "closed": 0}
    for key, row in wanted.items():
        if await connection.fetchval(OPEN_SQL, owner_id, key):
            continue
        title, detail, action = texts(row)
        await upsert_action_required(
            connection, owner_id=owner_id, category="PRICING", code=CODE, entity_type="INVENTORY_ITEM",
            entity_id=row["inventory_id"], dedupe_key=key, title=title, detail=detail,
            recommended_action=action, severity="HIGH",
            metadata={"line": line_of(row), "system_code": row.get("system_code"), "language": row.get("language")})
        report["opened"] += 1
    for record in await connection.fetch(OPEN_KEYS_SQL, owner_id):
        key = record["dedupe_key"]
        if key not in wanted and await resolve_action_required(
                connection, owner_id=owner_id, dedupe_key=key, actor_user_id=actor_user_id) is not None:
            report["closed"] += 1
    if rows:
        log.warning("STOCK_LINE_NOT_PRICED unpriced=%s opened=%s", report["unpriced"], report["opened"])
    return report
