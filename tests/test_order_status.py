"""Plain order / delivery / money / payout stages for the screens (plan 16 automation)."""
from __future__ import annotations

import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import order_status
from app.order_status import admin_order_row, card_status, delivery_stage, money_stage, payout_stage

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "app" / "static"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def test_delivery_stages_follow_the_carrier():
    assert delivery_stage({})["stage"] == "NOT_POSTED"
    posted = {"posted_at": NOW - timedelta(days=1)}
    assert delivery_stage(posted) == {"stage": "POSTED", "label": "Posted",
                                      "detail": "Tracking will appear when the label is scanned.", "problem": False}
    assert delivery_stage({**posted, "tracking_number": "AB1"})["detail"] is None
    assert delivery_stage({**posted, "carrier_status": "IN_TRANSIT"})["label"] == "In transit"
    assert delivery_stage({**posted, "carrier_status": "OUT_FOR_DELIVERY"})["stage"] == "OUT_FOR_DELIVERY"
    problem = delivery_stage({**posted, "carrier_status": "ATTEMPTED_DELIVERY"})
    assert problem["problem"] is True and problem["label"] == "Delivery attempted"
    done = delivery_stage({**posted, "carrier_status": "IN_TRANSIT", "delivered_at": NOW, "delivered_source": "ASSUMED"})
    assert done["stage"] == "DELIVERED" and "assumed" in done["detail"]


def test_money_is_held_seven_days_after_delivery():
    assert money_stage({}, NOW)["stage"] == "WAITING_DELIVERY"
    held = money_stage({"delivered_at": NOW - timedelta(days=2)}, NOW)
    assert held == {"stage": "HELD", "label": "Available on 6 Dec", "available_on": date(2026, 12, 6)}
    assert money_stage({"delivered_at": NOW - timedelta(days=8)}, NOW)["stage"] == "RELEASING"
    assert money_stage({"delivered_at": NOW - timedelta(days=8), "released": True}, NOW)["stage"] == "AVAILABLE"
    assert money_stage({"order_status": "REFUNDED", "released": True}, NOW)["stage"] == "REFUNDED"


def test_payout_stages_in_plain_words():
    assert payout_stage("REQUESTED", None)["stage"] == "WAITING_APPROVAL"
    assert payout_stage("APPROVED", "PREPARED")["stage"] == "SENDING"
    assert payout_stage("APPROVED", "FAILED")["stage"] == "NOT_SENT"
    assert payout_stage("APPROVED", "TRANSFERRED")["stage"] == "SENT"
    assert payout_stage("PAID", "TRANSFERRED")["label"] == "Sent to your Stripe account"
    assert payout_stage("REJECTED", None)["stage"] == "REJECTED"


def test_timeline_is_newest_first_capped_and_has_no_location():
    events = [{"status": "IN_TRANSIT", "happened_at": NOW - timedelta(hours=h), "city": "X"} for h in range(20)]
    status = card_status({"posted_at": NOW - timedelta(days=2)}, events, NOW)
    assert len(status["timeline"]) == order_status.TIMELINE_LIMIT
    assert status["timeline"][0]["happened_at"] == NOW
    assert set(status["timeline"][0]) == {"status", "label", "happened_at"}


def test_founder_row_controls():
    base = {"order_item_id": uuid4(), "owner_id": uuid4(), "seller_name": "S", "owner_type": "CONSIGNOR",
            "order_number": "#1001", "order_status": "PAID", "placed_at": NOW - timedelta(days=5),
            "net_sale_minor": 450, "inventory_code": "DR-1", "card_name": "C", "set_name": "S", "card_number": "1"}
    waiting = admin_order_row(base, [], NOW)
    assert waiting["can_mark_posted"] and not waiting["can_mark_delivered"] and waiting["post_overdue"]
    posted = admin_order_row({**base, "posted_at": NOW - timedelta(days=1)}, [], NOW)
    assert posted["can_add_tracking"] and posted["can_mark_delivered"] and not posted["can_mark_posted"]
    refunded = admin_order_row({**base, "order_status": "REFUNDED", "posted_at": NOW}, [], NOW)
    assert not (refunded["can_mark_posted"] or refunded["can_mark_delivered"] or refunded["post_overdue"])
    assert admin_order_row({**base, "problems": ["DELIVERY_PROBLEM"]}, [], NOW)["problems"] == ["DELIVERY_PROBLEM"]


def test_founder_orders_route_is_admin_only_and_reads_no_buyer_details():
    main = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert ("app.include_router(order_status_admin_router, "
            "dependencies=[Depends(require_platform_admin_request)])") in main
    sql = order_status.ADMIN_ORDERS_SQL.lower()
    for forbidden in ("email", "address", "customer", "phone", "buyer"):
        assert forbidden not in sql


def test_seller_screen_uses_the_shared_stages():
    source = (ROOT / "backend" / "app" / "owner_fulfillment.py").read_text(encoding="utf-8")
    assert "**card_status(record, events.get(record[\"order_item_id\"]))" in source
    finance = (ROOT / "backend" / "app" / "owner_portal_finance.py").read_text(encoding="utf-8")
    assert "payout_stage(row[\"status\"], row[\"execution_state\"])" in finance


def test_screens_parse_and_are_wired():
    for name in ("founder-orders.js", "founder-finance.js", "owner-fulfillment.js", "owner-portal.js",
                 "dashboard-shell.js"):
        subprocess.run(["node", "--check", str(STATIC / name)], check=True)
    orders = (STATIC / "founder-orders.js").read_text(encoding="utf-8")
    assert "/api/v1/fulfilment/admin/orders?view=" in orders
    assert "/api/v1/fulfilment/admin/refresh-deliveries" in orders
    assert "innerHTML" not in orders  # seller and card names are rendered as text only
    shell = (STATIC / "dashboard-shell.js").read_text(encoding="utf-8")
    assert 'byId("founder-orders-section")' in shell
    finance = (STATIC / "founder-finance.js").read_text(encoding="utf-8")
    assert "/api/v1/stripe/payouts/${item.id}/execute" in finance and "Send again" in finance
    seller = (STATIC / "owner-fulfillment.js").read_text(encoding="utf-8")
    assert "renderDelivery(entry, box)" in seller and "Your money: " in seller
    main = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-orders.js?v=orders-20261129" defer></script>' in main
