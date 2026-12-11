"""The fake Whatnot redelivers a webhook with the same bytes, whatever the clock does in between.

tests/whatnot_channel_postgres.py (section H) sends an order webhook, then sends it again under the
same webhook id and expects 204. The API compares the body's SHA-256 with the first delivery's and
answers 409 when they differ. The fake used to rebuild the body with a fresh second-resolution
timestamp, so whenever the clock crossed a second between the two sends the redelivery differed and
the end-to-end test failed: about 1 run in 20 in CI. These checks force that clock tick.
"""
from __future__ import annotations

import itertools
import json

import whatnot_fake
from whatnot_fake import FakeWhatnot


def _ticking_clock(monkeypatch):
    seconds = itertools.count()
    monkeypatch.setattr(whatnot_fake, "_recent_stamp",
                        lambda: f"2026-12-11T12:00:{next(seconds) % 60:02d}.000Z")


def test_redelivery_is_byte_identical_across_a_clock_tick(monkeypatch):
    _ticking_clock(monkeypatch)
    whatnot = FakeWhatnot()
    order_id = whatnot.buy("5001")
    first, headers = whatnot.webhook(order_id)
    again, _ = whatnot.webhook(order_id, webhook_id=headers["webhook-id"])
    assert again == first


def test_new_deliveries_still_get_their_own_event_time(monkeypatch):
    _ticking_clock(monkeypatch)
    whatnot = FakeWhatnot()
    order_id = whatnot.buy("5001")
    first, _ = whatnot.webhook(order_id)
    second, _ = whatnot.webhook(order_id)
    assert json.loads(first)["timestamp"] != json.loads(second)["timestamp"]


def test_same_id_with_another_order_still_differs(monkeypatch):
    """Section H's tampered case: same webhook id, another order. The API must still see a new body."""

    _ticking_clock(monkeypatch)
    whatnot = FakeWhatnot()
    order_id = whatnot.buy("5001")
    first, headers = whatnot.webhook(order_id)
    tampered, _ = whatnot.webhook(whatnot.buy("998"), webhook_id=headers["webhook-id"])
    assert tampered != first
