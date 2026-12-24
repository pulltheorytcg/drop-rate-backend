"""A card Shopify already shows as sent is recorded as posted when the seller opens it (24 Dec 2026)."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import app.order_posting as op
import app.shipping_labels as labels

ACTOR = uuid4()
ITEM = uuid4()


def _settings(monkeypatch, actor=ACTOR):
    monkeypatch.setattr(labels, "get_settings",
                        lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(actor) if actor else None))


def test_one_card_is_asked_about_with_the_same_rules_as_the_job():
    assert "and oi.id=$2" in op.AWAITING_ONE_SQL
    assert op.AWAITING_ONE_SQL.replace("\n  and oi.id=$2", "") == op.AWAITING_POSTING_SQL
    for rule in ("o.source='SHOPIFY' and o.status='PAID'", "i.status='SOLD'", "f.order_item_id is null"):
        assert rule in op.AWAITING_ONE_SQL


def test_single_card_detection_reads_only_that_card_and_writes_once(monkeypatch):
    placed = datetime(2026, 12, 20, tzinfo=timezone.utc)
    waiting = [{"order_item_id": ITEM, "owner_id": uuid4(), "placed_at": placed, "shopify_order_id": "1",
                "shopify_line_item_id": "2", "who_posts": "SELF"}]
    asked, written = [], []

    class Connection:
        async def fetch(self, sql, *args):
            asked.append((sql, args))
            return waiting if not written else []

        async def fetchrow(self, sql, *args):
            assert "on conflict (order_item_id) do nothing" in sql
            written.append(args)
            return {"order_item_id": args[0]}

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        assert user_id == ACTOR
        yield Connection()

    async def admin(conn):
        return None

    async def read(order_reference, line_reference, client=None):
        return True, {"carrier": "Royal Mail", "tracking_number": "YD123456789GB", "tracking_url": None,
                      "shopify_fulfillment_gid": "gid://shopify/Fulfillment/9", "created_at": placed}

    monkeypatch.setattr(op, "user_connection", connection)
    monkeypatch.setattr(op, "require_platform_admin", admin)
    monkeypatch.setattr(op, "read_line_fulfilment", read)
    first = asyncio.run(op.detect_posted_from_shopify(object(), ACTOR, "req", client=object(), only_item=ITEM))
    assert first["posted"] == 1 and asked[0] == (op.AWAITING_ONE_SQL, (1, ITEM))
    assert written[0][0] == ITEM and written[0][6] == "SHOPIFY"
    again = asyncio.run(op.detect_posted_from_shopify(object(), ACTOR, "req", client=object(), only_item=ITEM))
    assert again["posted"] == 0 and len(written) == 1


def test_recording_is_best_effort_and_needs_the_system_account(monkeypatch):
    calls = []

    async def detect(pool, actor, request_id, *, limit, only_item):
        calls.append((actor, limit, only_item))
        return {"waiting": 1, "posted": 1, "unavailable": 0}

    monkeypatch.setattr(op, "detect_posted_from_shopify", detect)
    _settings(monkeypatch, actor=None)
    assert asyncio.run(labels._record_sent_in_shopify(object(), "req", ITEM)) is False and not calls
    _settings(monkeypatch)
    assert asyncio.run(labels._record_sent_in_shopify(object(), "req", ITEM)) is True
    assert calls == [(ACTOR, 1, ITEM)]

    async def nothing(pool, actor, request_id, *, limit, only_item):
        return {"waiting": 1, "posted": 0, "unavailable": 1}      # Shopify could not be read: not posted

    monkeypatch.setattr(op, "detect_posted_from_shopify", nothing)
    assert asyncio.run(labels._record_sent_in_shopify(object(), "req", ITEM)) is False

    async def broken(pool, actor, request_id, *, limit, only_item):
        raise RuntimeError("database down")

    monkeypatch.setattr(op, "detect_posted_from_shopify", broken)
    assert asyncio.run(labels._record_sent_in_shopify(object(), "req", ITEM)) is False


def test_only_the_already_sent_refusal_triggers_it():
    import inspect
    source = inspect.getsource(labels.get_label)
    assert source.count("_record_sent_in_shopify(") == 1
    assert 'exc.code == "ORDER_CHANGED_IN_SHOPIFY" and await _record_sent_in_shopify(' in source
    # It sits in the refusal handler, before the only call that can charge.
    assert source.index("_record_sent_in_shopify(") < source.index("purchase_confirmed_shopify_label(")
