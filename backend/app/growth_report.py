"""Plan 31: the founders' growth page ("measurement first"), read only.

One answer with the whole chain the sales target is judged by:
visits → baskets → checkouts → orders (Shopify's own analytics, ShopifyQL), store sales and
the ladder rung, live stock by price band, sellers with stock, and "Want this card" demand
(tcg_private.store_growth_snapshot). Nothing is written.

ShopifyQL needs the backend app's ``read_reports`` permission. Without it the store figures
come back with ``status: NEEDS_READ_REPORTS`` and the rest of the page still shows.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/founder/growth", tags=["growth"],
                   dependencies=[Depends(require_platform_admin_request)])

SESSIONS_QL = ("FROM sessions SHOW sessions, sessions_with_cart_additions, sessions_that_reached_checkout, "
               "sessions_that_completed_checkout SINCE -{days}d UNTIL today")
SALES_QL = "FROM sales SHOW orders, total_sales, average_order_value SINCE -{days}d UNTIL today"

SHOPIFYQL_QUERY = """
query DropRateGrowth($q: String!) {
  shopifyqlQuery(query: $q) { tableData { columns { name } rows } parseErrors }
}
"""

# The owner's targets are private business plans, so they never live in this public repository:
# they come from the TCG_GROWTH_TARGETS setting (JSON) on the server, e.g.
# {"monthly_target_gbp": N, "ladder": [{"rung": 0, "monthly_sales_gbp": 0, "signs": "..."}, ...],
#  "stock_value_gbp_next": N, "visits_next": N, "basket_rate_next": 0.04}
# Without it the page shows the measured figures and no ladder.


def growth_targets() -> dict[str, Any]:
    raw = os.environ.get("TCG_GROWTH_TARGETS", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        log.warning("GROWTH_TARGETS_INVALID")
        return {}
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def first_row(data: dict[str, Any]) -> dict[str, float] | None:
    """The single row of a ShopifyQL answer as numbers, or None when Shopify refused the query."""
    result = (data or {}).get("shopifyqlQuery") or {}
    if result.get("parseErrors"):
        return None
    rows = ((result.get("tableData") or {}).get("rows")) or []
    row = rows[0] if rows else {}
    if isinstance(row, str):
        row = json.loads(row)
    return {key: _number(value) for key, value in (row or {}).items()}


def ladder_position(monthly_sales_gbp: float, period_days: int, targets: dict[str, Any]) -> dict[str, Any]:
    monthly = monthly_sales_gbp * 30 / max(period_days, 1)
    ladder = sorted((step for step in targets.get("ladder") or [] if isinstance(step, dict)),
                    key=lambda step: _number(step.get("monthly_sales_gbp")))
    target = _number(targets.get("monthly_target_gbp"))
    position: dict[str, Any] = {"monthly_sales_gbp": round(monthly, 2), "rung": None, "next": None,
                                "target_gbp": target or None,
                                "share_of_target": round(monthly / target, 4) if target else None}
    reached = [step for step in ladder if monthly >= _number(step.get("monthly_sales_gbp"))]
    if reached:
        position["rung"] = reached[-1].get("rung")
        later = [step for step in ladder if _number(step.get("monthly_sales_gbp")) > monthly]
        position["next"] = later[0] if later else None
    return position


def tightest_limit(shop: dict[str, Any], store: dict[str, Any], targets: dict[str, Any]) -> dict[str, str]:
    """Plain-words first limit on the chain (Plan 31, the brain's step 1), from this period's numbers."""
    stock_gbp = _number(store.get("stock_value_minor")) / 100
    stock_next = _number(targets.get("stock_value_gbp_next"))
    if stock_next and stock_gbp < stock_next:
        return {"stage": "STOCK", "why": f"Live stock is worth £{stock_gbp:,.0f}; the next rung needs £{stock_next:,.0f}."}
    if shop.get("status") != "OK":
        return {"stage": "MEASUREMENT", "why": "Shopify's visit figures are not readable yet (read_reports)."}
    sessions = shop.get("sessions", 0.0)
    visits_next = _number(targets.get("visits_next"))
    if visits_next and sessions < visits_next:
        return {"stage": "VISITS", "why": f"{sessions:,.0f} visits in the period; the next rung needs {visits_next:,.0f}."}
    basket_next = _number(targets.get("basket_rate_next"))
    carts = shop.get("sessions_with_cart_additions", 0.0) / sessions if sessions else 0.0
    if basket_next and carts < basket_next:
        return {"stage": "BASKETS", "why": f"{carts:.1%} of visits add to the basket; the aim is {basket_next:.0%}."}
    return {"stage": "CHECKOUT" if targets else "NOT_SET",
            "why": "Checkout completion is next." if targets else "No targets are set on the server (TCG_GROWTH_TARGETS)."}


SCOPES_QUERY = "query DropRateGrowthScopes { currentAppInstallation { accessScopes { handle } } }"


async def shop_figures(client: Any, days: int) -> dict[str, Any]:
    try:
        async with client.session():
            scopes = await client.graphql(query=SCOPES_QUERY, variables={})
            granted = {s.get("handle") for s in
                       (((scopes or {}).get("currentAppInstallation") or {}).get("accessScopes") or [])}
            if "read_reports" not in granted:
                return {"status": "NEEDS_READ_REPORTS"}
            sessions = first_row(await client.graphql(query=SHOPIFYQL_QUERY,
                                                      variables={"q": SESSIONS_QL.format(days=days)}))
            sales = first_row(await client.graphql(query=SHOPIFYQL_QUERY,
                                                   variables={"q": SALES_QL.format(days=days)}))
    except Exception as exc:  # noqa: BLE001 - the rest of the page still shows
        log.warning("GROWTH_SHOPIFYQL_FAILED type=%s", type(exc).__name__)
        return {"status": "UNAVAILABLE"}
    if sessions is None or sales is None:
        return {"status": "UNAVAILABLE"}
    return {"status": "OK", **sessions, **sales}


def shopify_client(settings: Any) -> Any:
    from .shopify_one_off_jobs import shopify_client_for
    return shopify_client_for(settings)


@router.get("")
async def growth(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                 days: Annotated[int, Query(ge=1, le=365)] = 30) -> dict[str, Any]:
    async with user_connection(request.app.state.db_pool, user.user_id, f"growth-read:{uuid4()}",
                               readonly_snapshot=True) as connection:
        raw = await connection.fetchval("select tcg_private.store_growth_snapshot($1)", days)
    store = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    try:
        client = shopify_client(request.app.state.settings)
    except Exception as exc:  # noqa: BLE001 - no Shopify credentials: the store part still shows
        log.warning("GROWTH_SHOPIFY_CLIENT_UNAVAILABLE type=%s", type(exc).__name__)
        shop: dict[str, Any] = {"status": "UNAVAILABLE"}
    else:
        shop = await shop_figures(client, days)
    sales_gbp = shop.get("total_sales", 0.0) if shop.get("status") == "OK" else 0.0
    targets = growth_targets()
    return {"mode": "READ_ONLY", "days": days, "shop": shop, "store": store,
            "ladder": ladder_position(sales_gbp, days, targets), "ladder_steps": targets.get("ladder") or [],
            "tightest_limit": tightest_limit(shop, store, targets)}
