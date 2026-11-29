"""Posted / delivered records for sold cards (plan 16 WP-C1/C2, owner option b)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import order_posting as op
from app.owner_fulfillment import posting_state

LINE = "gid://shopify/LineItem/466157049"


def _fulfilment(fid, *, line=LINE, status="FULFILLED", created="2026-11-29T10:00:00Z", delivered=None,
                number="AB123456789GB", url="https://www.royalmail.com/track-your-item#/tracking-results/AB123456789GB",
                company="Royal Mail"):
    return {"id": f"gid://shopify/Fulfillment/{fid}", "createdAt": created, "deliveredAt": delivered,
            "displayStatus": status, "trackingInfo": [{"company": company, "number": number, "url": url}],
            "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": line}}]}}


def test_line_fulfilment_picks_the_latest_live_fulfilment_for_the_exact_line():
    order = {"fulfillments": [
        _fulfilment(1, created="2026-11-29T09:00:00Z", status="LABEL_VOIDED", number="ZZ000000000GB"),
        _fulfilment(2, line="gid://shopify/LineItem/999", number="XX111111111GB"),
        _fulfilment(3, created="2026-11-29T11:00:00Z", status="DELIVERED", delivered="2026-12-01T13:05:00Z"),
    ]}
    result = op.line_fulfilment(order, LINE)
    assert result["shopify_fulfillment_gid"] == "gid://shopify/Fulfillment/3"
    assert result["tracking_number"] == "AB123456789GB" and result["carrier"] == "Royal Mail"
    assert result["display_status"] == "DELIVERED"
    assert result["delivered_at"] == datetime(2026, 12, 1, 13, 5, tzinfo=timezone.utc)


@pytest.mark.parametrize("order", [None, {}, {"fulfillments": []},
                                   {"fulfillments": [_fulfilment(1, status="CANCELED")]},
                                   {"fulfillments": [_fulfilment(1, line="gid://shopify/LineItem/2")]}])
def test_line_fulfilment_is_none_without_a_live_fulfilment_for_the_line(order):
    assert op.line_fulfilment(order, LINE) is None


def test_line_fulfilment_drops_malformed_tracking_and_non_https_urls():
    order = {"fulfillments": [_fulfilment(1, number="<script>", url="http://example.com/x", company="")]}
    result = op.line_fulfilment(order, LINE)
    assert result["tracking_number"] is None and result["tracking_url"] is None and result["carrier"] is None


def _row(**overrides):
    row = {"order_status": "PAID", "physical_status": "SOLD", "shopify_line_item_id": "466157049",
           "shopify_order_id": "8200", "source_reference": "8200", "who_posts": "SELF",
           "posted_at": None, "tracking_number": None}
    row.update(overrides)
    return row


@pytest.mark.parametrize("overrides, can_post", [
    ({}, True),
    ({"who_posts": "DROP_RATE"}, False),
    ({"order_status": "PARTIALLY_REFUNDED"}, False),
    ({"physical_status": "INSPECTION"}, False),
    ({"shopify_order_id": None}, False),
    ({"shopify_order_id": "8201"}, False),
    ({"posted_at": datetime.now(timezone.utc)}, False),
])
def test_to_ship_says_when_the_seller_can_mark_posted(overrides, can_post):
    state = posting_state(_row(**overrides))
    assert state["can_mark_posted"] is can_post
    assert "address" not in str(state).lower()


def test_to_ship_offers_adding_tracking_once_after_posting():
    assert posting_state(_row(posted_at=datetime.now(timezone.utc)))["can_add_tracking"] is True
    assert posting_state(_row(posted_at=datetime.now(timezone.utc), tracking_number="AB123456789GB"))[
        "can_add_tracking"] is False


@pytest.mark.parametrize("value", ["<b>", "12345", "A" * 41, "AB12;DROP"])
def test_tracking_number_is_validated(value):
    with pytest.raises(ValueError):
        op.PostedRequest(tracking_number=value)


# record_posted against a fake database.

OWNER, USER, ITEM = uuid4(), uuid4(), uuid4()
PLACED = datetime.now(timezone.utc) - timedelta(days=2)


@pytest.fixture
def db(monkeypatch):
    state = {"line": {"order_item_id": ITEM, "owner_id": OWNER, "source": "SHOPIFY", "order_status": "PAID",
                      "source_reference": "8200", "placed_at": PLACED, "physical_status": "SOLD",
                      "who_posts": "SELF", "shopify_order_id": "8200", "shopify_line_item_id": "466157049",
                      "already_posted": False},
             "row": None, "remote": None, "remote_calls": 0, "owner_filter": "unset"}

    class Connection:
        async def fetchrow(self, sql, *args):
            if sql == op.SOLD_LINE_SQL:
                state["owner_filter"] = args[1]
                return deepcopy(state["line"]) if args[0] == ITEM else None
            if sql.lstrip().startswith("insert into tcg.order_item_fulfilments"):
                if state["row"] is not None:
                    return None
                keys = ["order_item_id", "owner_id", "who_posted", "carrier", "tracking_number", "tracking_url",
                        "tracking_source", "shopify_fulfillment_gid", "posted_at", "created_by_user_id"]
                state["row"] = dict(zip(keys, args), delivered_at=None, delivered_source=None, version=1)
                return deepcopy(state["row"])
            if sql.lstrip().startswith("select order_item_id"):
                return deepcopy(state["row"])
            if sql.lstrip().startswith("update tcg.order_item_fulfilments set tracking_number"):
                state["row"].update(tracking_number=args[1], tracking_source=args[2], version=2)
                return deepcopy(state["row"])
            raise AssertionError(sql)

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield Connection()

    async def remote(order_reference, line_reference, client=None):
        state["remote_calls"] += 1
        assert (order_reference, line_reference) == ("8200", "466157049")
        return state["remote"]

    monkeypatch.setattr(op, "user_connection", connection)
    monkeypatch.setattr(op, "shopify_line_fulfilment", remote)
    return state


async def _post(**body):
    founder = body.pop("founder", False)
    return await op.record_posted(object(), USER, "req-1", ITEM, op.PostedRequest(**body),
                                  owner_id=None if founder else OWNER, founder=founder)


@pytest.mark.asyncio
async def test_seller_posts_with_tracking_from_shopify_label(db):
    db["remote"] = {"tracking_number": "AB123456789GB", "carrier": "Royal Mail",
                    "tracking_url": "https://track.example/AB", "shopify_fulfillment_gid": "gid://shopify/Fulfillment/3"}
    result = await _post()
    assert result["state"] == "POSTED" and db["owner_filter"] == OWNER
    assert db["row"]["tracking_number"] == "AB123456789GB" and db["row"]["tracking_source"] == "SHOPIFY"
    assert db["row"]["who_posted"] == "SELF" and db["row"]["created_by_user_id"] == USER


@pytest.mark.asyncio
async def test_seller_typed_tracking_wins_and_skips_the_shopify_read(db):
    await _post(tracking_number="CD123456789GB", carrier="Royal Mail")
    assert db["remote_calls"] == 0
    assert db["row"]["tracking_number"] == "CD123456789GB" and db["row"]["tracking_source"] == "SELLER"


@pytest.mark.asyncio
async def test_posting_without_any_tracking_is_allowed_and_tracking_can_be_added_once(db):
    assert (await _post())["state"] == "POSTED"
    assert db["row"]["tracking_number"] is None
    assert (await _post(tracking_number="CD123456789GB"))["state"] == "TRACKING_ADDED"
    assert (await _post(tracking_number="CD123456789GB"))["state"] == "ALREADY_POSTED"
    with pytest.raises(HTTPException) as error:
        await _post(tracking_number="EF123456789GB")
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_a_card_drop_rate_posts_is_not_the_sellers_to_mark(db):
    db["line"]["who_posts"] = "DROP_RATE"
    with pytest.raises(HTTPException) as error:
        await _post()
    assert error.value.status_code == 409 and db["row"] is None
    # The founder can record it.
    assert (await _post(founder=True))["fulfilment"]["who_posted"] == "DROP_RATE"
    assert db["owner_filter"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change, status", [
    ({"order_status": "REFUNDED"}, 409), ({"order_status": "PARTIALLY_REFUNDED"}, 409),
    ({"physical_status": "INSPECTION"}, 409), ({"shopify_line_item_id": None}, 409),
    ({"shopify_order_id": "9999"}, 409),
])
async def test_cancelled_refunded_or_unlinked_sales_cannot_be_posted(db, change, status):
    db["line"].update(change)
    with pytest.raises(HTTPException) as error:
        await _post()
    assert error.value.status_code == status and db["row"] is None


@pytest.mark.asyncio
async def test_another_sellers_card_is_not_found(db):
    db["line"] = None
    with pytest.raises(HTTPException) as error:
        await _post()
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_posted_date_rules(db):
    with pytest.raises(HTTPException) as error:
        await _post(posted_on=date.today() + timedelta(days=1))
    assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        await _post(posted_on=(PLACED - timedelta(days=3)).date())
    assert error.value.status_code == 422
    await _post(posted_on=(PLACED + timedelta(days=1)).date())
    assert db["row"]["posted_at"].date() == (PLACED + timedelta(days=1)).date()


@pytest.mark.asyncio
async def test_delivery_refresh_records_carrier_delivery_and_assumes_only_after_5_quiet_days(monkeypatch):
    now = datetime.now(timezone.utc)
    old, recent = now - timedelta(days=6), now - timedelta(days=2)
    carrier_day = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
    cases = [  # (order ref, posted_at, read_ok, remote)
        ("8200", recent, True, {"display_status": "DELIVERED", "delivered_at": carrier_day}),
        ("8201", recent, True, {"display_status": "IN_TRANSIT", "delivered_at": None}),          # too soon
        ("8202", old, False, None),                                                               # outage: never assume
        ("8203", recent, True, {"display_status": "DELIVERED", "delivered_at": None}),            # no date, too soon
        ("8204", old, True, None),                                                                # no fulfilment, 6 days
        ("8205", old, True, {"display_status": "IN_TRANSIT", "delivered_at": None}),             # quiet 6 days
        ("8206", old, True, {"display_status": "ATTEMPTED_DELIVERY", "delivered_at": None}),     # carrier problem
        ("8207", old, True, {"display_status": "NOT_DELIVERED", "delivered_at": None}),          # carrier problem
    ]
    items = [{"order_item_id": uuid4(), "posted_at": posted, "shopify_order_id": ref, "shopify_line_item_id": "5"}
             for ref, posted, _, _ in cases]
    reads = {ref: (ok, remote) for ref, _, ok, remote in cases}
    recorded, admin_checks = [], []

    class Connection:
        async def fetch(self, sql, *args):
            assert "delivered_at is null" in sql and "f.posted_at" in sql
            return items

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield Connection()

    async def require_admin(conn):
        admin_checks.append(conn)

    async def read(order_reference, line_reference, client=None):
        return reads[order_reference]

    async def delivered(conn, order_item_id, at, source, reason, user_id):
        recorded.append((order_item_id, at, source, reason))
        return {"order_item_id": order_item_id}

    monkeypatch.setattr(op, "user_connection", connection)
    monkeypatch.setattr(op, "require_platform_admin", require_admin)
    monkeypatch.setattr(op, "read_line_fulfilment", read)
    monkeypatch.setattr(op, "record_delivered", delivered)
    tracked = []

    async def record_tracking(pool, actor, request_id, item, remote):
        tracked.append(item["shopify_order_id"])
        return 1

    monkeypatch.setattr(op, "record_tracking", record_tracking)
    counts = await op.refresh_carrier_deliveries(object(), USER, "req-1", client=object())
    assert counts == {"checked": 8, "delivered": 1, "assumed": 2, "unavailable": 1, "status_updates": 6}
    assert sorted(tracked) == ["8200", "8201", "8203", "8205", "8206", "8207"]  # every readable remote
    by_item = {r[0]: r for r in recorded}
    assert by_item[items[0]["order_item_id"]][1:] == (carrier_day, "CARRIER", "")
    for index in (4, 5):
        _, at, source, reason = by_item[items[index]["order_item_id"]]
        assert at == old + timedelta(days=5) and source == "ASSUMED" and "5 days" in reason
    assert len(recorded) == 3 and len(admin_checks) == 4  # listing + one per write, all as an admin


@pytest.mark.asyncio
async def test_delivery_refresh_without_shopify_config_reads_nothing(monkeypatch):
    class Connection:
        async def fetch(self, sql, *args):
            return [{"order_item_id": uuid4(), "posted_at": datetime.now(timezone.utc) - timedelta(days=9),
                     "shopify_order_id": "1", "shopify_line_item_id": "2"}]

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield Connection()

    async def require_admin(conn):
        return None

    monkeypatch.setattr(op, "user_connection", connection)
    monkeypatch.setattr(op, "require_platform_admin", require_admin)
    monkeypatch.setattr(op, "_client", lambda: None)
    assert await op.refresh_carrier_deliveries(object(), USER, "req-1") == {
        "checked": 0, "delivered": 0, "assumed": 0, "unavailable": 1, "status_updates": 0}


class _FakeShopify:
    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    async def graphql(self, *, query, variables=None):
        if self.error:
            raise self.error
        return self.result


@pytest.mark.asyncio
async def test_read_line_fulfilment_reports_outages_separately_from_no_update():
    from app.shopify_client import ShopifyApiError
    assert await op.read_line_fulfilment("8200", "5", _FakeShopify(error=ShopifyApiError("down"))) == (False, None)
    assert await op.read_line_fulfilment("8200", "5", _FakeShopify(result={"order": None})) == (False, None)
    assert await op.read_line_fulfilment("not-a-number", "5", _FakeShopify(result={})) == (False, None)
    assert await op.read_line_fulfilment("8200", "5", _FakeShopify(result={"order": {"fulfillments": []}})) == (
        True, None)




@pytest.mark.asyncio
async def test_label_bought_in_shopify_records_posted_with_tracking_automatically(monkeypatch):
    placed = datetime.now(timezone.utc) - timedelta(days=1)
    label_time = placed + timedelta(hours=3)
    waiting = [
        {"order_item_id": uuid4(), "owner_id": OWNER, "placed_at": placed, "shopify_order_id": "8301",
         "shopify_line_item_id": "1", "who_posts": "SELF"},          # label bought -> posted with tracking
        {"order_item_id": uuid4(), "owner_id": OWNER, "placed_at": placed, "shopify_order_id": "8302",
         "shopify_line_item_id": "1", "who_posts": "SELF"},          # no label yet
        {"order_item_id": uuid4(), "owner_id": OWNER, "placed_at": placed, "shopify_order_id": "8303",
         "shopify_line_item_id": "1", "who_posts": "SELF"},          # Shopify unreachable
        {"order_item_id": uuid4(), "owner_id": OWNER, "placed_at": placed, "shopify_order_id": "8304",
         "shopify_line_item_id": "1", "who_posts": "DROP_RATE"},     # Drop Rate posts; label time before sale
    ]
    reads = {
        "8301": (True, {"tracking_number": "AB123456789GB", "carrier": "Royal Mail",
                        "tracking_url": "https://track.example/AB", "shopify_fulfillment_gid": "gid://shopify/Fulfillment/9",
                        "created_at": label_time, "display_status": "LABEL_PURCHASED"}),
        "8302": (True, None),
        "8303": (False, None),
        "8304": (True, {"tracking_number": None, "carrier": None, "tracking_url": None,
                        "shopify_fulfillment_gid": "gid://shopify/Fulfillment/10",
                        "created_at": placed - timedelta(days=2), "display_status": "FULFILLED"}),
    }
    inserted, already = [], set()

    class Connection:
        async def fetch(self, sql, *args):
            assert sql == op.AWAITING_POSTING_SQL
            return waiting

        async def fetchrow(self, sql, *args):
            assert sql.lstrip().startswith("insert into tcg.order_item_fulfilments") and "on conflict" in sql
            if args[0] in already:
                return None
            already.add(args[0])
            inserted.append(args)
            return {"order_item_id": args[0]}

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield Connection()

    async def require_admin(conn):
        return None

    async def read(order_reference, line_reference, client=None):
        return reads[order_reference]

    monkeypatch.setattr(op, "user_connection", connection)
    monkeypatch.setattr(op, "require_platform_admin", require_admin)
    monkeypatch.setattr(op, "read_line_fulfilment", read)
    counts = await op.detect_posted_from_shopify(object(), USER, "req-1", client=object())
    assert counts == {"waiting": 4, "posted": 2, "unavailable": 1}
    first, drop_rate = inserted
    assert first[0] == waiting[0]["order_item_id"] and first[2] == "SELF"
    assert first[3:8] == ("Royal Mail", "AB123456789GB", "https://track.example/AB", "SHOPIFY",
                          "gid://shopify/Fulfillment/9")
    assert first[8] == label_time and first[9] == USER
    assert drop_rate[2] == "DROP_RATE" and drop_rate[4] is None and drop_rate[6] is None  # no tracking source
    assert drop_rate[8] == placed  # never before the sale
    # A second pass writes nothing twice.
    again = await op.detect_posted_from_shopify(object(), USER, "req-1", client=object())
    assert again["posted"] == 0


def test_awaiting_posting_only_considers_recent_paid_sold_unposted_lines():
    sql = " ".join(op.AWAITING_POSTING_SQL.split())
    assert "o.status='PAID'" in sql and "i.status='SOLD'" in sql
    assert "f.order_item_id is null" in sql and "sol.shopify_order_id=o.source_reference" in sql
    assert "interval '60 days'" in sql


@pytest.mark.asyncio
async def test_record_tracking_stores_new_events_status_and_alerts_on_problems(monkeypatch):
    item = {"order_item_id": uuid4(), "owner_id": OWNER, "shopify_order_id": "8400", "carrier_status": "IN_TRANSIT"}
    t1, t2 = datetime(2026, 12, 1, 9, tzinfo=timezone.utc), datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
    remote = {"display_status": "ATTEMPTED_DELIVERY", "estimated_delivery_at": t2,
              "events": [{"gid": "gid://shopify/FulfillmentEvent/1", "status": "IN_TRANSIT", "happened_at": t1},
                         {"gid": "gid://shopify/FulfillmentEvent/2", "status": "ATTEMPTED_DELIVERY", "happened_at": t2}]}
    stored, updates, alerts = set(), [], []

    class Connection:
        async def fetchval(self, sql, *args):
            assert "insert into tcg.order_item_tracking_events" in sql and "on conflict" in sql
            if args[2] in stored:
                return None
            stored.add(args[2])
            return 1

        async def execute(self, sql, *args):
            assert "update tcg.order_item_fulfilments" in sql
            updates.append(args)

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield Connection()

    async def require_admin(conn):
        return None

    async def flag(conn, **kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(op, "user_connection", connection)
    monkeypatch.setattr(op, "require_platform_admin", require_admin)
    monkeypatch.setattr(op, "flag_order_for_founder", flag)
    assert await op.record_tracking(object(), USER, "r", item, remote) == 1
    assert stored == {"gid://shopify/FulfillmentEvent/1", "gid://shopify/FulfillmentEvent/2"}
    assert updates == [(item["order_item_id"], "ATTEMPTED_DELIVERY", t2, t2)]
    assert alerts[0]["code"] == "DELIVERY_PROBLEM" and alerts[0]["order_reference"] == "8400"
    assert alerts[0]["dedupe_suffix"] == f"{item['order_item_id']}:ATTEMPTED_DELIVERY"
    # Same remote again with the status already stored: nothing new, no second alert.
    item["carrier_status"] = "ATTEMPTED_DELIVERY"
    assert await op.record_tracking(object(), USER, "r", item, remote) == 0
    assert len(updates) == 1 and len(alerts) == 1


def test_line_fulfilment_keeps_event_status_and_time_but_never_location():
    order = {"fulfillments": [{
        "id": "gid://shopify/Fulfillment/1", "createdAt": "2026-12-01T08:00:00Z", "displayStatus": "IN_TRANSIT",
        "estimatedDeliveryAt": "2026-12-03T12:00:00Z", "trackingInfo": [],
        "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": LINE}}]},
        "events": {"nodes": [
            {"id": "gid://shopify/FulfillmentEvent/5", "status": "IN_TRANSIT", "happenedAt": "2026-12-01T10:00:00Z",
             "address1": "1 Buyer Street", "zip": "AB1 2CD", "city": "Town"},
            {"id": "bad", "status": "IN_TRANSIT", "happenedAt": "2026-12-01T10:00:00Z"},
            {"id": "gid://shopify/FulfillmentEvent/6", "status": "lower case", "happenedAt": "2026-12-01T10:00:00Z"},
        ]}}]}
    result = op.line_fulfilment(order, LINE)
    assert result["estimated_delivery_at"] == datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    assert result["events"] == [{"gid": "gid://shopify/FulfillmentEvent/5", "status": "IN_TRANSIT",
                                 "happened_at": datetime(2026, 12, 1, 10, tzinfo=timezone.utc)}]
    assert "Buyer Street" not in str(result) and "AB1" not in str(result)
