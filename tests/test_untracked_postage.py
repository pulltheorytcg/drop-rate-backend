"""Untracked 2nd Class postage for small UK orders (owner decision 30 Dec 2026). No database, no Shopify."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import order_posting as op
from app import order_status, owner_fulfillment as dispatch
from app import posting_rules as rules
from app import shipping_labels as labels
from app import untracked_postage as up
from app.shopify_net_postage_policy import CUSTOMER_PAID, classify_shopify_shipping, seller_auto_postage_charge
from test_order_posting import ITEM, OWNER, _post, db  # noqa: F401 - db is a fixture
from test_shipping_labels import FO_GID, _configured, _journal
from test_to_ship_label_coexistence import MAIN_RESPONSE, SHOPIFY_ITEM, run_to_ship

ROOT = Path(__file__).resolve().parents[1]
SWITCH = "TCG_UNTRACKED_POSTAGE_ENABLED"
TITLE = "Royal Mail 2nd Class Large Letter, untracked (2 to 3 working days)"
UNTRACKED_LABEL = "Royal Mail 2nd Class Large Letter (untracked)"
ADMIN = uuid4()


def _evidence(**overrides):
    return {"order_item_id": ITEM, "delivery_service": TITLE, "destination_country": "GB",
            "evidence_status": "VERIFIED_SHIPPING_LINES", "qualifying_merchandise_minor": 450,
            "card_sale_minors": [450], **overrides}


@pytest.fixture(autouse=True)
def _switch_starts_off(monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)


@pytest.fixture
def store(monkeypatch):
    """The system admin's read of the stored paid-order record."""

    state = {"rows": [_evidence()], "reads": 0, "actors": [], "error": None, "admin": True}

    class Connection:
        async def fetch(self, sql, *args):
            assert sql == up.EVIDENCE_SQL
            state["reads"] += 1
            if state["error"]:
                raise state["error"]
            return [row for row in state["rows"] if row["order_item_id"] in args[0]]

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        state["actors"].append(user_id)
        yield Connection()

    async def require_admin(connection):
        if not state["admin"]:
            raise HTTPException(403, "no")

    monkeypatch.setattr(up, "user_connection", connection)
    monkeypatch.setattr(up, "require_platform_admin", require_admin)
    monkeypatch.setattr(up, "get_settings",
                        lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=state.get("actor", str(ADMIN))))
    return state


def _untracked(ids=(ITEM,)):
    return asyncio.run(up.untracked_order_items(object(), "req", ids))


# --- The rule ---------------------------------------------------------------------------
def test_the_untracked_option_is_accepted_only_on_the_full_evidence():
    assert rules.UNTRACKED_OPTION_TITLE == TITLE
    assert rules.buyer_chose_untracked(_evidence())
    assert rules.buyer_chose_untracked(_evidence(qualifying_merchandise_minor=999, card_sale_minors=[500, 499]))


@pytest.mark.parametrize("change", [
    {"qualifying_merchandise_minor": 1000, "card_sale_minors": [1000]},      # exactly £10.00
    {"qualifying_merchandise_minor": 1000, "card_sale_minors": [500, 500]},
    {"qualifying_merchandise_minor": 7501, "card_sale_minors": [7501]},      # a card over £75
    {"qualifying_merchandise_minor": 450, "card_sale_minors": [7501]},       # over £75, total disagrees
    {"qualifying_merchandise_minor": 450, "card_sale_minors": [450, 100]},   # cards and total disagree
    {"card_sale_minors": []}, {"card_sale_minors": None}, {"card_sale_minors": [None]},
    {"qualifying_merchandise_minor": None}, {"qualifying_merchandise_minor": "450"},
    {"qualifying_merchandise_minor": True, "card_sale_minors": [True]},
    {"destination_country": "IE"}, {"destination_country": "ZZ"}, {"destination_country": None},
    {"evidence_status": "NEEDS_REVIEW"}, {"evidence_status": None},
    {"delivery_service": None}, {"delivery_service": ""}, {"delivery_service": "MULTIPLE_OR_UNKNOWN"},
    {"delivery_service": "Royal Mail Tracked 48"},
    {"delivery_service": TITLE.lower()}, {"delivery_service": TITLE + " "},
    {"delivery_service": "Royal Mail 2nd Class Large Letter, untracked"},
    {"delivery_service": TITLE.replace(", untracked", "")},
])
def test_anything_else_stays_tracked(change):
    assert rules.buyer_chose_untracked(_evidence(**change)) is False


def test_missing_evidence_stays_tracked():
    assert rules.buyer_chose_untracked({}) is False


def _webhook(lines, country="GB"):
    snapshot = classify_shopify_shipping(
        {"shipping_address": {"country_code": country}, "shipping_lines": lines}, merchandise_minor=450)
    return rules.buyer_chose_untracked(_evidence(
        delivery_service=snapshot.delivery_service, destination_country=snapshot.destination_country,
        evidence_status=snapshot.evidence_status)), snapshot


def test_the_stored_webhook_record_identifies_the_option_and_seller_postage_stays_nil():
    line = {"title": TITLE, "discounted_price": "1.55"}
    chosen, snapshot = _webhook([line])
    assert chosen
    # Existing money rules, unchanged: the platform keeps the £1.55 and the seller is charged nothing.
    assert snapshot.customer_shipping_paid_minor == 155 and snapshot.charge_policy == CUSTOMER_PAID
    assert seller_auto_postage_charge(snapshot.charge_policy, 155) == 0
    for lines in (None, [], [line, line], [line, {"title": "Royal Mail Tracked 48", "discounted_price": "2.90"}],
                  [{"title": TITLE}], [{"title": "", "discounted_price": "1.55"}]):
        assert _webhook(lines)[0] is False
    assert _webhook([line], country="FR")[0] is False


# --- Reading the evidence ------------------------------------------------------------------
def test_switch_off_reads_nothing(store, monkeypatch):
    for value in (None, "false", "1", "yes", ""):
        if value is not None:
            monkeypatch.setenv(SWITCH, value)
        assert _untracked() == set()
    assert store["reads"] == 0 and store["actors"] == []


def test_switch_on_reads_as_the_system_admin(store, monkeypatch):
    monkeypatch.setenv(SWITCH, "true")
    assert _untracked([ITEM, uuid4()]) == {ITEM}
    assert store["actors"] == [ADMIN]
    assert _untracked([]) == set() and store["reads"] == 1


@pytest.mark.parametrize("change", [
    {"error": RuntimeError("database away")}, {"admin": False}, {"actor": None}, {"actor": "not-a-uuid"}, {"rows": []},
])
def test_unreadable_evidence_means_tracked_and_never_an_error(store, monkeypatch, change):
    monkeypatch.setenv(SWITCH, "true")
    store.update(change)
    assert _untracked() == set()


# --- Posting -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_untracked_is_posted_without_a_number_and_a_retry_changes_nothing(db, store, monkeypatch):  # noqa: F811
    monkeypatch.setenv(SWITCH, "true")
    assert (await _post())["state"] == "POSTED"
    assert db["owner_filter"] == OWNER
    assert db["row"]["carrier"] == UNTRACKED_LABEL
    assert db["row"]["tracking_number"] is None and db["row"]["tracking_source"] is None
    before = deepcopy(db["row"])
    assert (await _post())["state"] == "ALREADY_POSTED"      # a double tap
    db["line"]["already_posted"] = True
    store["error"] = RuntimeError("database away")
    assert (await _post())["state"] == "ALREADY_POSTED"      # a later retry
    assert db["row"] == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"delivery_service": "Royal Mail Tracked 48"}, {"qualifying_merchandise_minor": 8000, "card_sale_minors": [8000]},
    {"destination_country": "IE"},
])
async def test_tracked_orders_are_recorded_as_before_and_never_as_untracked(db, store, monkeypatch, change):  # noqa: F811
    monkeypatch.setenv(SWITCH, "true")
    store["rows"] = [_evidence(**change)]
    assert (await _post())["state"] == "POSTED"            # same as with the switch off
    assert db["row"]["carrier"] is None
    assert not rules.is_untracked_post({**db["row"], "untracked_postage": False})


@pytest.mark.asyncio
async def test_a_number_on_the_shopify_label_or_typed_is_kept_as_tracked(db, store, monkeypatch):  # noqa: F811
    monkeypatch.setenv(SWITCH, "true")
    db["remote"] = {"tracking_number": "AB123456789GB", "carrier": "Royal Mail"}
    await _post()
    assert (db["row"]["tracking_number"], db["row"]["carrier"]) == ("AB123456789GB", "Royal Mail")
    assert store["reads"] == 0
    assert not rules.is_untracked_post({**db["row"], "untracked_postage": True})


@pytest.mark.asyncio
async def test_switch_off_posting_is_as_before(db, store):  # noqa: F811
    assert (await _post())["state"] == "POSTED"
    assert db["row"]["carrier"] is None and store["reads"] == 0


@pytest.mark.asyncio
async def test_wrong_owner_or_refunded_order_is_refused_before_the_evidence_is_read(db, store, monkeypatch):  # noqa: F811
    monkeypatch.setenv(SWITCH, "true")
    db["line"]["order_status"] = "REFUNDED"
    with pytest.raises(HTTPException) as error:
        await _post()
    assert error.value.status_code == 409
    db["line"] = None      # SOLD_LINE_SQL finds nothing for another owner
    with pytest.raises(HTTPException) as error:
        await _post()
    assert error.value.status_code == 404 and db["row"] is None and store["reads"] == 0


@pytest.mark.asyncio
async def test_a_failed_evidence_read_never_records_untracked(db, store, monkeypatch):  # noqa: F811
    monkeypatch.setenv(SWITCH, "true")
    store["error"] = RuntimeError("database away")
    assert (await _post())["state"] == "POSTED"            # recorded as before the option existed
    assert db["row"]["carrier"] is None                    # never as untracked on a failed read


# --- Labels ------------------------------------------------------------------------------
class NoPurchase:
    api_version = "2026-07"

    async def graphql(self, **_kwargs):
        raise AssertionError("Shopify must not be called for untracked postage")


@pytest.fixture
def parcel(monkeypatch):
    _configured(monkeypatch)
    state = {"line": {"source_reference": "5001", "owner_id": OWNER, "order_id": uuid4()}, "latest": None,
             "problem": None, "who_posts": "SELF", "origin": {}, "items": []}

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield object()

    async def access(connection):
        return {"owner_id": OWNER, "access_role": "OWNER"}

    async def load(connection, access, order_item_id):
        return deepcopy(state)

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("nothing may be reserved, bought or alerted")

    monkeypatch.setattr(labels, "user_connection", connection)
    monkeypatch.setattr(labels, "current_access_context", access)
    monkeypatch.setattr(labels, "_load_parcel", load)
    for name in ("_reserve", "purchase_confirmed_shopify_label", "alert_founder"):
        monkeypatch.setattr(labels, name, forbidden)
    return state


@pytest.mark.parametrize("problem", [None, "ADDRESS_MISSING"])
def test_no_label_is_bought_for_untracked(parcel, store, monkeypatch, problem):
    monkeypatch.setenv(SWITCH, "true")
    parcel["problem"] = problem
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            asyncio.run(labels.get_label(object(), uuid4(), "req", ITEM, client=NoPurchase()))
        assert error.value.detail["code"] == "UNTRACKED_POSTAGE"
        assert "no tracking number" in error.value.detail["next_step"]
    view = asyncio.run(labels.label_status(object(), uuid4(), "req", ITEM, client=NoPurchase()))["label"]
    assert view["can_get"] is False and view["reason"]["code"] == "UNTRACKED_POSTAGE"


def test_a_tracked_order_still_reaches_the_normal_label_checks(parcel, store, monkeypatch):
    monkeypatch.setenv(SWITCH, "true")
    store["rows"] = [_evidence(delivery_service="Royal Mail Tracked 48")]

    async def profiles(connection, owner_ids):
        return {}

    monkeypatch.setattr(labels, "_profiles", profiles)
    with pytest.raises(HTTPException) as error:
        asyncio.run(labels.get_label(object(), uuid4(), "req", ITEM, client=NoPurchase()))
    assert error.value.detail["code"] == "NOT_A_CARD"      # the empty parcel, past the untracked check


def test_other_refusals_and_a_bought_label_keep_their_own_answer(parcel, store, monkeypatch):
    monkeypatch.setenv(SWITCH, "true")
    parcel["problem"] = "ORDER_NOT_PAID"
    with pytest.raises(HTTPException) as error:
        asyncio.run(labels.get_label(object(), uuid4(), "req", ITEM, client=NoPurchase()))
    assert error.value.detail["code"] == "ORDER_NOT_PAID"
    parcel.update(problem=None, latest=_journal("PURCHASED", shopify_label_gid="gid://shopify/ShippingLabel/1"))
    assert asyncio.run(labels.get_label(object(), uuid4(), "req", ITEM, client=NoPurchase()))["label"]["state"] == "PRINT"


def test_the_buyers_untracked_method_never_counts_as_tracked(monkeypatch):
    method = {"id": FO_GID, "deliveryMethod": {"methodType": "SHIPPING", "presentedName": TITLE}}
    monkeypatch.setenv(SWITCH, "true")
    assert labels.buyer_method_matches(rules.TRACKED, method, FO_GID) is False
    method["deliveryMethod"]["presentedName"] = "Royal Mail Tracked 48"
    assert labels.buyer_method_matches(rules.TRACKED, method, FO_GID) is True


def test_the_label_journal_still_refuses_an_untracked_service():
    """No label row is ever written for untracked post, so the database keeps refusing one."""

    mentions = [path.name for path in (ROOT / "database/migrations").glob("*.sql")
                if rules.UNTRACKED in path.read_text(encoding="utf-8")]
    assert mentions == []


# --- Screens -----------------------------------------------------------------------------
def test_switch_off_the_to_ship_list_is_byte_for_byte_the_same(store, monkeypatch):
    monkeypatch.delenv("TCG_SHOPIFY_LABELS_ENABLED", raising=False)
    store["rows"] = [_evidence(order_item_id=SHOPIFY_ITEM)]
    assert json.dumps(run_to_ship(dispatch, monkeypatch)) == json.dumps(MAIN_RESPONSE)
    assert store["reads"] == 0


def test_the_seller_is_told_the_service_and_that_there_is_no_number(store, monkeypatch):
    monkeypatch.delenv("TCG_SHOPIFY_LABELS_ENABLED", raising=False)
    monkeypatch.setenv(SWITCH, "true")
    store["rows"] = [_evidence(order_item_id=SHOPIFY_ITEM)]
    shopify, ebay = run_to_ship(dispatch, monkeypatch)["items"]
    assert shopify["postage_service"] == rules.UNTRACKED and shopify["postage_service_label"] == UNTRACKED_LABEL
    assert "2nd Class Large Letter" in shopify["posting_instruction"]
    assert "no tracking number" in shopify["posting_instruction"]
    assert shopify["can_mark_posted"] is True
    assert ebay == MAIN_RESPONSE["items"][1]
    # Switch on, but this buyer paid for tracked: nothing changes.
    store["rows"] = [_evidence(order_item_id=SHOPIFY_ITEM, delivery_service="Royal Mail Tracked 48")]
    assert run_to_ship(dispatch, monkeypatch) == MAIN_RESPONSE


@pytest.mark.parametrize("state, untracked", [
    ({"state": "GET_LABEL"}, True), ({"state": "PROBLEM", "reason": {"code": "ADDRESS_MISSING"}}, True),
    ({"state": "PRINT"}, False), ({"state": "GETTING"}, False), ({"state": "PROBLEM", "reason": {"code": "UNCLEAR"}}, False),
])
def test_get_label_is_not_offered_but_a_bought_label_stays(store, monkeypatch, state, untracked):
    monkeypatch.setenv("TCG_SHOPIFY_LABELS_ENABLED", "true")
    monkeypatch.setenv(SWITCH, "true")
    store["rows"] = [_evidence(order_item_id=SHOPIFY_ITEM)]

    async def states(connection, access, ids):
        return {SHOPIFY_ITEM: dict(state)}

    monkeypatch.setattr(dispatch, "to_ship_label_states", states)
    item = run_to_ship(dispatch, monkeypatch)["items"][0]
    assert ("shopify_label" not in item) is untracked
    assert (item["postage_service"] == rules.UNTRACKED) is untracked


def test_after_posting_the_stages_are_honest_and_outlive_the_switch():
    now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    row = {"posted_at": now, "tracking_number": None, "carrier": UNTRACKED_LABEL}      # switch off again
    stage = order_status.delivery_stage(row)
    assert stage["stage"] == "POSTED" and "no delivery updates" in stage["detail"]
    posted = dispatch.posting_state({**row, "who_posts": "SELF"})
    assert posted["can_add_tracking"] is False and posted["postage_service"] == rules.UNTRACKED
    done = order_status.delivery_stage({**row, "delivered_at": now, "delivered_source": "ASSUMED"})
    assert done["detail"] == "assumed 5 days after posting"
    assert rules.may_assume_delivered(now - timedelta(days=5), now, None)
    assert not rules.may_assume_delivered(now - timedelta(days=4), now, None)


def test_the_founder_row_shows_it_only_for_untracked():
    base = {"order_item_id": ITEM, "owner_id": OWNER, "seller_name": "S", "order_number": "#1", "order_status": "PAID",
            "placed_at": datetime(2026, 12, 30, tzinfo=timezone.utc), "net_sale_minor": 450, "inventory_code": "I",
            "card_name": "C", "set_name": "S", "card_number": "1"}
    assert "untracked_postage" not in order_status.admin_order_row(base, [])
    row = order_status.admin_order_row({**base, "untracked_postage": True}, [])
    assert row["untracked_postage"] is True and row["can_mark_posted"] and "stamp" in row["posting_instruction"]


def test_the_screens_use_the_servers_decision():
    static = ROOT / "backend/app/static"
    seller = (static / "owner-fulfillment.js").read_text(encoding="utf-8")
    assert "entry.untracked_postage && entry.posting_instruction ? entry.posting_instruction" in seller
    assert "if (entry.untracked_postage) input.hidden = true;" in seller
    assert 'item.untracked_postage ? "" : askTracking(true, item)' in (static / "founder-orders.js").read_text(encoding="utf-8")
