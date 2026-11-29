"""Owner posting rules, 29 Nov 2026 (plan 16 decisions 3 and 4)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app import posting_rules as rules
from app.owner_fulfillment import posting_state


@pytest.mark.parametrize("sold, expected", [
    (datetime(2026, 12, 1, 10, tzinfo=timezone.utc), date(2026, 12, 3)),   # Tue -> Thu
    (datetime(2026, 12, 3, 23, tzinfo=timezone.utc), date(2026, 12, 7)),   # Thu -> Mon (weekend skipped)
    (datetime(2026, 12, 5, 9, tzinfo=timezone.utc), date(2026, 12, 8)),    # Sat -> Tue
    (datetime(2026, 12, 23, 9, tzinfo=timezone.utc), date(2026, 12, 29)),  # Wed -> skips Christmas + Boxing (sub)
    (datetime(2026, 12, 31, 9, tzinfo=timezone.utc), date(2027, 1, 5)),    # Thu -> skips New Year's Day + weekend
])
def test_post_within_two_working_days(sold, expected):
    assert rules.post_by(sold) == expected


@pytest.mark.parametrize("price, service", [
    (450, rules.TRACKED), (7_500, rules.TRACKED), (7_501, rules.SPECIAL_DELIVERY), (None, rules.TRACKED),
])
def test_tracked_always_special_delivery_over_75(price, service):
    assert rules.required_service(price) == service


@pytest.mark.parametrize("age_days, status, expected", [
    (4.9, None, False), (5, None, True), (6, "IN_TRANSIT", True), (6, "FULFILLED", True),
    (6, "ATTEMPTED_DELIVERY", False), (6, "NOT_DELIVERED", False), (6, "DELAYED", False),
    (6, "FAILURE", False), (6, "DELIVERED", False),
])
def test_assume_delivered_after_five_quiet_days_only(age_days, status, expected):
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    assert rules.may_assume_delivered(now - timedelta(days=age_days), now, status) is expected


def test_to_ship_shows_post_by_service_and_overdue():
    row = {"order_status": "PAID", "physical_status": "SOLD", "shopify_line_item_id": "1",
           "shopify_order_id": "9", "source_reference": "9", "who_posts": "SELF",
           "placed_at": datetime(2026, 1, 5, 10, tzinfo=timezone.utc), "net_sale_minor": 8_000}
    state = posting_state(row)
    assert state["post_by"] == date(2026, 1, 7)
    assert state["post_overdue"] is True
    assert state["postage_service"] == rules.SPECIAL_DELIVERY
    assert state["postage_service_label"] == "Royal Mail Special Delivery"
    posted = posting_state({**row, "posted_at": datetime(2026, 1, 6, tzinfo=timezone.utc)})
    assert posted["post_overdue"] is False
    cheap = posting_state({**row, "net_sale_minor": 450})
    assert cheap["postage_service_label"] == "Royal Mail Tracked"
