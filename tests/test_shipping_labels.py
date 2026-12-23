"""Unit tests for in-app postage labels (app/shipping_labels.py). No Shopify, no database.

The purchase journal, owner rules, caps, void and cost are proven on a real
database in tests/shipping_labels_postgres.py.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import inspect

import os

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import owner_fulfillment, shipping_labels as labels
from app.posting_rules import SPECIAL_DELIVERY, TRACKED

ROOT = Path(__file__).resolve().parents[1]
ORDER = "gid://shopify/Order/5001"
LINE_A, LINE_B = "gid://shopify/LineItem/71", "gid://shopify/LineItem/72"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    import os
    for name in list(os.environ):
        if name.startswith("TCG_SHOPIFY_LABEL"):
            monkeypatch.delenv(name)


def _configured(monkeypatch, **extra):
    values = {"TCG_SHOPIFY_LABELS_ENABLED": "true", "TCG_SHOPIFY_LABEL_CARRIER_CODE": "royal_mail",
              "TCG_SHOPIFY_LABEL_TRACKED_SERVICE_CODE": "tracked_48",
              "TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_SERVICE_CODE": "special_1pm", **extra}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return labels.label_settings()


def _fulfilment_order(number, lines, *, status="OPEN", actions=("SPLIT",), country="GB", order=ORDER):
    return {
        "id": f"gid://shopify/FulfillmentOrder/{number}", "status": status, "requestStatus": "UNSUBMITTED",
        "orderId": order, "supportedActions": [{"action": a} for a in actions],
        "assignedLocation": {"location": {"id": "gid://shopify/Location/1"}},
        "destination": {"countryCode": country},
        "lineItems": {"pageInfo": {"hasNextPage": False}, "nodes": [
            {"id": f"gid://shopify/FulfillmentOrderLineItem/{number}{i}", "remainingQuantity": quantity,
             "requiresShipping": True, "lineItem": {"id": line}}
            for i, (line, quantity) in enumerate(lines.items())]},
    }


def _order(*fulfilment_orders, **patch):
    return {"id": ORDER, "cancelledAt": None, "fullyPaid": True, "displayFinancialStatus": "PAID",
            "displayFulfillmentStatus": "UNFULFILLED",
            "fulfillmentOrders": {"pageInfo": {"hasNextPage": False}, "nodes": list(fulfilment_orders)}, **patch}


def _refusal(call, *args, **kwargs):
    with pytest.raises(labels.LabelRefused) as raised:
        call(*args, **kwargs)
    return raised.value.code


# --- Settings -----------------------------------------------------------------------
def test_everything_is_off_and_unconfigured_by_default():
    settings = labels.label_settings()
    assert labels.labels_enabled() is False
    assert settings.split_enabled is False
    assert settings.carrier_code == "" and set(settings.service_codes.values()) == {""}
    assert settings.cost_estimates_minor == {TRACKED: 500, SPECIAL_DELIVERY: 1200}
    assert (settings.daily_max_labels, settings.daily_max_spend_minor) == (10, 5000)
    assert settings.max_raw_cards_per_parcel == 4 and settings.document_hosts == ()


@pytest.mark.parametrize("value", ["TRUE ", "true"])
def test_master_switch_needs_the_word_true(monkeypatch, value):
    monkeypatch.setenv("TCG_SHOPIFY_LABELS_ENABLED", value)
    assert labels.labels_enabled() is True
    for other in ("1", "yes", "on", ""):
        monkeypatch.setenv("TCG_SHOPIFY_LABELS_ENABLED", other)
        assert labels.labels_enabled() is False


@pytest.mark.parametrize("bad", ["abc", "-1", "99999999", "1.5"])
def test_an_unreadable_cap_or_ceiling_refuses_rather_than_allowing(monkeypatch, bad):
    settings = _configured(monkeypatch, TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS=bad,
                           TCG_SHOPIFY_LABEL_DAILY_MAX_SPEND_MINOR=bad, TCG_SHOPIFY_LABEL_TRACKED_ESTIMATE_MINOR=bad)
    assert settings.daily_max_labels == 0 and settings.daily_max_spend_minor == 0
    assert _refusal(labels.service_selection, TRACKED, settings) == "SERVICE_NOT_SET_UP"


def test_service_comes_only_from_the_posting_rule(monkeypatch):
    settings = _configured(monkeypatch)
    assert labels.parcel_service([450, 7500]) == TRACKED          # exactly GBP 75 is still Tracked
    assert labels.parcel_service([450, 7501]) == SPECIAL_DELIVERY  # any card over GBP 75
    assert labels.service_selection(TRACKED, settings) == {
        "service": TRACKED, "carrier_code": "royal_mail", "service_code": "tracked_48", "cost_estimate_minor": 500}
    assert labels.service_selection(SPECIAL_DELIVERY, settings)["service_code"] == "special_1pm"


# --- Buyer's chosen service (no Shopify codes) --------------------------------------
FO_GID = "gid://shopify/FulfillmentOrder/77"


def _method(name, kind="SHIPPING", gid=FO_GID):
    return {"id": gid, "deliveryMethod": {"methodType": kind, "presentedName": name}}


def test_buyer_service_mode_is_off_by_default_and_never_mixes_with_codes(monkeypatch):
    for name in list(os.environ):
        if name.startswith("TCG_SHOPIFY_LABEL"):
            monkeypatch.delenv(name)
    assert labels.label_settings().buyer_service_enabled is False
    assert _refusal(labels.service_selection, TRACKED, labels.label_settings()) == "SERVICE_NOT_SET_UP"
    monkeypatch.setenv("TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED", "true")
    assert labels.service_selection(TRACKED, labels.label_settings()) == {
        "service": TRACKED, "carrier_code": "BUYER_CHOICE", "service_code": "BUYER_CHOICE",
        "cost_estimate_minor": 500, "buyer_choice": True}
    monkeypatch.setenv("TCG_SHOPIFY_LABEL_TRACKED_ESTIMATE_MINOR", "abc")       # unreadable estimate refuses
    assert _refusal(labels.service_selection, TRACKED, labels.label_settings()) == "SERVICE_NOT_SET_UP"
    monkeypatch.delenv("TCG_SHOPIFY_LABEL_TRACKED_ESTIMATE_MINOR")
    monkeypatch.setenv("TCG_SHOPIFY_LABEL_CARRIER_CODE", "royal_mail")           # half-set codes refuse
    assert _refusal(labels.service_selection, TRACKED, labels.label_settings()) == "SERVICE_NOT_SET_UP"
    settings = _configured(monkeypatch)                                          # full codes win
    assert "buyer_choice" not in labels.service_selection(TRACKED, settings)


@pytest.mark.parametrize("service,name,expected", [
    (TRACKED, "Royal Mail Tracked 48", True), (TRACKED, "  royal  mail TRACKED 24 ", True),
    (SPECIAL_DELIVERY, "Royal Mail Special Delivery Guaranteed by 1pm", True),
    (TRACKED, "Standard", False), (TRACKED, "Tracked", False), (TRACKED, "", False), (TRACKED, None, False),
    (TRACKED, "Royal Mail Special Delivery", False), (SPECIAL_DELIVERY, "Royal Mail Tracked 48", False),
    (TRACKED, "Royal Mail Tracked 48 or Special Delivery", False), ("OTHER", "Royal Mail Tracked 48", False),
])
def test_the_buyers_method_must_plainly_be_the_required_service(service, name, expected):
    assert labels.buyer_method_matches(service, _method(name), FO_GID) is expected


def test_anything_unclear_about_the_buyers_method_is_refused():
    for bad in (None, {}, "x", {"id": FO_GID}, {"id": FO_GID, "deliveryMethod": None},
                _method("Royal Mail Tracked 48", kind="PICK_UP"), _method("Royal Mail Tracked 48", kind="LOCAL"),
                _method("Royal Mail Tracked 48", gid="gid://shopify/FulfillmentOrder/78")):
        assert labels.buyer_method_matches(TRACKED, bad, FO_GID) is False


def test_the_buyers_method_is_checked_before_anything_is_reserved_or_bought():
    source = inspect.getsource(labels.get_label)
    check = source.index("buyer_method_matches(")
    assert check < source.index("await _reserve(") < source.index("await purchase_confirmed_shopify_label(")
    assert "deliveryMethod { methodType presentedName }" in labels.BUYER_METHOD_QUERY
    for private in ("address", "email", "phone", "name\n", "destination"):
        assert private not in labels.BUYER_METHOD_QUERY.replace("presentedName", "")


@pytest.mark.parametrize("missing", ["TCG_SHOPIFY_LABEL_CARRIER_CODE", "TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_SERVICE_CODE"])
def test_a_service_that_is_not_set_up_is_refused_never_swapped(monkeypatch, missing):
    _configured(monkeypatch)
    monkeypatch.setenv(missing, "bad code!")
    assert _refusal(labels.service_selection, SPECIAL_DELIVERY, labels.label_settings()) == "SERVICE_NOT_SET_UP"


# --- Package from the shipping profile ----------------------------------------------
RAW = {"active": True, "weight_unit": "GRAMS", "weight_value": "40.000", "empty_package_weight_grams": "27.000",
       "package_length_mm": "110.00", "package_width_mm": "145.00", "package_height_mm": "21.00"}
SLAB = {**RAW, "weight_value": "120.000", "empty_package_weight_grams": "33.000"}
CARD = {"product_type": "CARD", "grading_company": None, "grade": None}
GRADED = {"product_type": "CARD", "grading_company": "PSA", "grade": "10"}


def test_package_weight_and_size_come_from_the_profile():
    settings = labels.label_settings()
    one = labels.parcel_package([CARD], {"RAW_CARD": RAW}, settings)
    assert one == {"total_weight_grams": 40.0, "empty_weight_grams": 27.0,
                   "length_cm": 11.0, "width_cm": 14.5, "height_cm": 2.1}
    assert labels.parcel_package([CARD] * 3, {"RAW_CARD": RAW}, settings)["total_weight_grams"] == 66.0
    assert labels.parcel_package([GRADED], {"GRADED_CARD": SLAB}, settings)["total_weight_grams"] == 120.0


@pytest.mark.parametrize(("items", "profiles", "code"), [
    ([CARD] * 5, {"RAW_CARD": RAW}, "PARCEL_NEEDS_WEIGHING"),
    ([GRADED, GRADED], {"GRADED_CARD": SLAB}, "PARCEL_NEEDS_WEIGHING"),
    ([GRADED, CARD], {"GRADED_CARD": SLAB, "RAW_CARD": RAW}, "PARCEL_NEEDS_WEIGHING"),
    ([{**CARD, "product_type": "SEALED"}], {"RAW_CARD": RAW}, "NOT_A_CARD"),
    ([CARD], {}, "PACKAGING_MISSING"),
    ([CARD], {"RAW_CARD": {**RAW, "active": False}}, "PACKAGING_MISSING"),
    ([CARD], {"RAW_CARD": {**RAW, "weight_unit": "OUNCES"}}, "PACKAGING_MISSING"),
    ([CARD], {"RAW_CARD": {**RAW, "package_height_mm": None}}, "PACKAGING_MISSING"),
    ([CARD], {"RAW_CARD": {**RAW, "empty_package_weight_grams": "40.000"}}, "PACKAGING_MISSING"),
    ([], {"RAW_CARD": RAW}, "NOT_A_CARD"),
])
def test_a_parcel_the_app_cannot_be_sure_of_goes_by_hand(items, profiles, code):
    assert _refusal(labels.parcel_package, items, profiles, labels.label_settings()) == code


# --- Which Shopify fulfilment order is this sender's parcel ---------------------------
def test_a_fulfilment_order_holding_exactly_the_senders_cards_is_ready():
    plan = labels.plan_parcel(_order(_fulfilment_order(1, {LINE_A: 1})), ORDER, {LINE_A: 1})
    assert plan == {"action": "READY", "fulfillment_order_gid": "gid://shopify/FulfillmentOrder/1"}


def test_another_senders_card_in_the_same_fulfilment_order_means_split_first():
    plan = labels.plan_parcel(_order(_fulfilment_order(1, {LINE_A: 1, LINE_B: 1})), ORDER, {LINE_A: 1})
    assert plan["action"] == "SPLIT"
    assert plan["split_lines"] == [{"id": "gid://shopify/FulfillmentOrderLineItem/10", "quantity": 1}]
    # Two copies of one pooled listing from different sellers: one unit is moved out.
    pooled = labels.plan_parcel(_order(_fulfilment_order(1, {LINE_A: 2})), ORDER, {LINE_A: 1})
    assert pooled["split_lines"][0]["quantity"] == 1


def test_after_a_split_each_sender_has_their_own_fulfilment_order():
    order = _order(_fulfilment_order(1, {LINE_B: 1}), _fulfilment_order(2, {LINE_A: 1}))
    assert labels.plan_parcel(order, ORDER, {LINE_A: 1})["fulfillment_order_gid"].endswith("/2")
    assert labels.plan_parcel(order, ORDER, {LINE_B: 1})["fulfillment_order_gid"].endswith("/1")


@pytest.mark.parametrize(("order", "own", "code"), [
    (None, {LINE_A: 1}, "ORDER_NOT_LINKED"),
    (_order(_fulfilment_order(1, {LINE_A: 1})), {}, "ORDER_NOT_LINKED"),
    (_order(_fulfilment_order(1, {LINE_A: 1}), cancelledAt="2026-12-01T00:00:00Z"), {LINE_A: 1}, "ORDER_CHANGED_IN_SHOPIFY"),
    (_order(_fulfilment_order(1, {LINE_A: 1}), displayFinancialStatus="REFUNDED"), {LINE_A: 1}, "ORDER_CHANGED_IN_SHOPIFY"),
    (_order(_fulfilment_order(1, {LINE_A: 1}), fullyPaid=False), {LINE_A: 1}, "ORDER_CHANGED_IN_SHOPIFY"),
    (_order(_fulfilment_order(1, {LINE_A: 1}), displayFulfillmentStatus="FULFILLED"), {LINE_A: 1}, "ORDER_CHANGED_IN_SHOPIFY"),
    (_order(_fulfilment_order(1, {LINE_A: 1}, status="CLOSED")), {LINE_A: 1}, "ORDER_CHANGED_IN_SHOPIFY"),
    (_order(_fulfilment_order(1, {LINE_A: 0})), {LINE_A: 1}, "ORDER_CHANGED_IN_SHOPIFY"),
    (_order(_fulfilment_order(1, {LINE_A: 1}, country="FR")), {LINE_A: 1}, "NOT_UK"),
    (_order(_fulfilment_order(1, {LINE_A: 1, LINE_B: 1}, actions=("MOVE",))), {LINE_A: 1}, "SHARED_PARCEL"),
    # Two fulfilment orders could each be the parcel (pooled copies split 1 and 1): never guess.
    (_order(_fulfilment_order(1, {LINE_A: 1}), _fulfilment_order(2, {LINE_A: 1})), {LINE_A: 1}, "SHARED_PARCEL"),
    # The sender's cards sit in two fulfilment orders: one label cannot cover them.
    (_order(_fulfilment_order(1, {LINE_A: 1}), _fulfilment_order(2, {LINE_B: 1})), {LINE_A: 1, LINE_B: 1},
     "ORDER_CHANGED_IN_SHOPIFY"),
])
def test_anything_unclear_in_shopify_is_refused(order, own, code):
    assert _refusal(labels.plan_parcel, order, ORDER, own) == code


def test_truncated_or_malformed_shopify_data_is_refused():
    order = _order(_fulfilment_order(1, {LINE_A: 1}))
    order["fulfillmentOrders"]["pageInfo"]["hasNextPage"] = True
    assert _refusal(labels.plan_parcel, order, ORDER, {LINE_A: 1}) == "SHARED_PARCEL"
    order = _order(_fulfilment_order(1, {LINE_A: 1}))
    order["fulfillmentOrders"]["nodes"][0]["lineItems"]["nodes"][0]["requiresShipping"] = False
    assert _refusal(labels.plan_parcel, order, ORDER, {LINE_A: 1}) == "SHARED_PARCEL"
    # A fulfilment order of a different order is ignored entirely.
    order = _order(_fulfilment_order(1, {LINE_A: 1}, order="gid://shopify/Order/9"))
    assert _refusal(labels.plan_parcel, order, ORDER, {LINE_A: 1}) == "ORDER_CHANGED_IN_SHOPIFY"


# --- Resolving an unclear purchase / confirming a void by reading Shopify ---------------
def _fulfilment(label, lines, *, display="LABEL_PURCHASED", created="2026-12-02T10:00:00Z"):
    return {"id": "gid://shopify/Fulfillment/1", "createdAt": created, "status": "SUCCESS", "displayStatus": display,
            "shippingLabel": {"id": f"gid://shopify/ShippingLabel/{label}"} if label else None,
            "trackingInfo": [{"company": "Royal Mail", "number": "AB123456789GB", "url": "https://t.example/x"}],
            "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": line}} for line in lines]}}


def test_an_unclear_purchase_is_resolved_only_by_a_label_for_exactly_this_parcel():
    since = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
    found = labels.label_from_fulfilments({"fulfillments": [_fulfilment(9, [LINE_A])]}, {LINE_A}, since=since)
    assert found["label_gid"].endswith("/9") and found["tracking_number"] == "AB123456789GB"
    for fulfilments in (
        [],                                                     # nothing on the order
        [_fulfilment(None, [LINE_A])],                          # fulfilled without a Shopify label
        [_fulfilment(9, [LINE_A, LINE_B])],                     # a label for a different set of lines
        [_fulfilment(9, [LINE_A], created="2026-12-01T10:00:00Z")],   # older than this attempt
        [_fulfilment(9, [LINE_A], display="LABEL_VOIDED")],     # voided
        [_fulfilment(9, [LINE_A]), _fulfilment(8, [LINE_A])],   # two live labels: do not guess
    ):
        assert labels.label_from_fulfilments({"fulfillments": fulfilments}, {LINE_A}, since=since) is None
    assert labels.label_from_fulfilments(None, {LINE_A}) is None


def test_a_void_is_confirmed_from_the_exact_label():
    order = {"fulfillments": [_fulfilment(9, [LINE_A], display="LABEL_VOIDED"), _fulfilment(8, [LINE_B])]}
    assert labels.label_from_fulfilments(order, set(), label_gid="gid://shopify/ShippingLabel/9")["cancelled"] is True
    assert labels.label_from_fulfilments(order, set(), label_gid="gid://shopify/ShippingLabel/8")["cancelled"] is False
    assert labels.label_from_fulfilments(order, set(), label_gid="gid://shopify/ShippingLabel/7") is None


# --- One clear state per order -----------------------------------------------------------
def _row(status, **extra):
    return {"id": uuid4(), "status": status, "required_service": TRACKED, "shopify_label_gid": None,
            "carrier": "Royal Mail", "tracking_number": "AB123456789GB", "failure_code": None, **extra}


def test_one_clear_state_per_order():
    assert labels.label_view(None) == {"state": "GET_LABEL", "can_get": True, "can_print": False}
    assert labels.label_view(_row("RESERVED"))["state"] == "GETTING"
    assert labels.label_view(_row("SUBMITTED"))["can_get"] is False
    bought = labels.label_view(_row("PURCHASED", shopify_label_gid="gid://shopify/ShippingLabel/1"))
    assert (bought["state"], bought["can_print"], bought["can_get"]) == ("PRINT", True, False)
    assert bought["tracking_number"] == "AB123456789GB" and bought["service_label"] == "Royal Mail Tracked"
    unclear = labels.label_view(_row("UNKNOWN"))
    assert unclear["state"] == "PROBLEM" and unclear["can_get"] is False and unclear["reason"]["code"] == "UNCLEAR"
    failed = labels.label_view(_row("FAILED", failure_code="SERVICE_NOT_OFFERED"))
    assert failed["state"] == "PROBLEM" and failed["can_get"] is True and failed["tracking_number"] is None
    assert labels.label_view(_row("FAILED", failure_code="SOMETHING_NEW"))["reason"]["code"] == "PURCHASE_FAILED"
    assert labels.label_view(_row("VOIDED"))["state"] == "GET_LABEL"
    blocked = labels.label_view(None, problem="ADDRESS_MISSING")
    assert blocked["state"] == "PROBLEM" and blocked["can_get"] is False
    # Bought by Drop Rate's own check with no Shopify label id: say so instead of failing to print.
    assert labels.label_view(_row("PURCHASED"))["reason"]["code"] == "PRINT_FROM_SHOPIFY"


def test_every_reason_has_plain_words_and_a_next_step_and_no_cost_or_ids_reach_the_screen():
    for code, (message, next_step) in labels.REASONS.items():
        assert message and next_step and code == code.upper()
        assert "shopify_" not in message and "gid://" not in message
    # A fixed id: a random one could itself contain "9871" (it did once in CI, PR #1341).
    view = labels.label_view(_row("PURCHASED", shopify_label_gid="gid://shopify/ShippingLabel/1",
                                  price_ceiling_minor=500, charged_minor=9871,
                                  id=UUID("00000000-0000-4000-8000-000000000001")))
    assert "gid://" not in str(view) and "9871" not in str(view) and "ceiling" not in str(view)


# --- Posting address ----------------------------------------------------------------------
def test_posting_address_is_uk_only_and_normalised():
    address = labels.PostingAddress(first_name=" Sam ", last_name="Seller", address1="1 Seller Road",
                                    city="Leeds", postcode="ls11aa")
    assert (address.first_name, address.postcode, address.country_code) == ("Sam", "LS1 1AA", "GB")
    for change in ({"postcode": "12345"}, {"country_code": "FR"}, {"first_name": ""}, {"city": "<b>Leeds</b>"},
                   {"address1": "x" * 121}, {"phone": "07000000000"}):
        with pytest.raises(ValidationError):
            labels.PostingAddress(**{"first_name": "Sam", "last_name": "Seller", "address1": "1 Seller Road",
                                     "city": "Leeds", "postcode": "LS1 1AA", **change})


def test_an_incomplete_saved_address_is_no_address():
    row = {"first_name": "Sam", "last_name": "Seller", "address1": "1 Seller Road", "address2": "",
           "city": "Leeds", "postcode": "LS1 1AA", "country_code": "GB"}
    assert labels.origin_address(row)["zip"] == "LS1 1AA"
    assert labels.origin_address(None) is None
    assert labels.origin_address({**row, "city": " "}) is None
    assert labels.origin_address({**row, "country_code": "IE"}) is None


# --- Label document ------------------------------------------------------------------------
def test_label_documents_are_fetched_over_https_from_allowed_hosts_only():
    # No hosts configured: nothing is fetched at all (fail closed).
    assert labels._document_host_allowed("https://cdn.shopify.com/x.pdf", ()) is False
    assert labels._document_host_allowed("http://cdn.shopify.com/x.pdf", ("shopify.com",)) is False
    assert labels._document_host_allowed("https://cdn.shopify.com/x.pdf", ("shopify.com",)) is True
    assert labels._document_host_allowed("https://evilshopify.com/x.pdf", ("shopify.com",)) is False
    assert labels._document_host_allowed("file:///etc/passwd", ("shopify.com",)) is False


# --- Switch off = today's behaviour ----------------------------------------------------------
@pytest.mark.parametrize("call", ["get_label", "label_status", "label_document"])
def test_switch_off_refuses_before_touching_the_database_or_shopify(call):
    class Exploding:
        def acquire(self):
            raise AssertionError("the database must not be touched while labels are off")

    with pytest.raises(HTTPException) as raised:
        asyncio.run(getattr(labels, call)(Exploding(), uuid4(), "req", uuid4()))
    assert raised.value.status_code == 409 and raised.value.detail["code"] == "LABELS_OFF"


def test_switch_off_the_background_check_does_nothing():
    assert asyncio.run(labels.resolve_open_labels(object(), uuid4(), "req")) == {"open": 0, "resolved": 0}


def test_switch_off_the_to_ship_list_is_unchanged():
    source = (ROOT / "backend/app/owner_fulfillment.py").read_text(encoding="utf-8")
    # Label states are read only when the switch is on, and only then added to a row.
    assert "if labels_enabled() else None" in source
    assert 'if (label_states is not None and record["order_item_id"] in label_states' in source
    assert 'items[-1]["shopify_label"] = label_states[record["order_item_id"]]' in source
    # The capability contract the Seller Hub checks is untouched.
    assert owner_fulfillment.CAPABILITIES == {
        "shopify_order_allocation": True, "carrier_label_purchase": False, "dispatch_confirmation": False,
        "shopify_tracking_sync": False, "buyer_address_access": False}
    for unchanged in ("PHYSICAL_SHIPPER_UNVERIFIED", "CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"):
        assert unchanged in source


# --- Wiring and safety of the source -----------------------------------------------------------
def test_routes_are_registered_and_founder_routes_need_a_platform_admin():
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(shipping_labels_router)" in main
    assert ("app.include_router(shipping_labels_admin_router, "
            "dependencies=[Depends(require_platform_admin_request)])") in main
    paths = {(route.path, method) for route in labels.router.routes for method in route.methods}
    assert paths == {
        ("/api/v1/fulfilment/posting-address", "GET"), ("/api/v1/fulfilment/posting-address", "PUT"),
        ("/api/v1/fulfilment/to-ship/{order_item_id}/label", "POST"),
        ("/api/v1/fulfilment/to-ship/{order_item_id}/label", "GET"),
        ("/api/v1/fulfilment/to-ship/{order_item_id}/label/document", "GET")}
    admin = {(route.path, method) for route in labels.admin_router.routes for method in route.methods}
    assert admin == {("/api/v1/fulfilment/admin/labels", "GET"),
                     ("/api/v1/fulfilment/admin/labels/{label_id}/cost", "POST"),
                     ("/api/v1/fulfilment/admin/labels/{label_id}/void", "POST"),
                     ("/api/v1/fulfilment/admin/labels/{label_id}/resolve", "POST")}


def test_only_one_place_can_charge_and_it_runs_after_the_reservation_is_committed():
    source = (ROOT / "backend/app/shipping_labels.py").read_text(encoding="utf-8")
    assert source.count("await purchase_confirmed_shopify_label(") == 1
    reserve = source.index("row = await _reserve(connection, settings, parcel, selection, fulfilment_order_gid, user_id)")
    charge = source.index("await purchase_confirmed_shopify_label(")
    assert reserve < charge
    # Nothing in the status, print, void, cost, resolve or background paths can buy.
    for name in ("async def _advance", "async def label_status", "async def label_document",
                 "async def void_label", "async def record_label_cost", "async def resolve_unknown",
                 "async def resolve_open_labels", "async def to_ship_label_states"):
        start = source.index(name)
        body = source[start:source.index("\nasync def ", start + 10) if "\nasync def " in source[start + 10:] else len(source)]
        assert "purchase_confirmed_shopify_label" not in body, name
    # Shopify decides the rate from the exact codes; the app never asks for "any rate".
    adapter = (ROOT / "backend/app/shopify_shipping_labels.py").read_text(encoding="utf-8")
    assert '"preferredRateSelection": {' in adapter and '"notifyCustomer": False' in adapter


def test_no_buyer_fields_are_requested_and_nothing_sensitive_is_logged():
    source = (ROOT / "backend/app/shipping_labels.py").read_text(encoding="utf-8")
    for query in (labels.LABEL_ORDER_QUERY, labels.LABEL_FULFILMENTS_QUERY, labels.SPLIT_MUTATION):
        for field in ("address1", "firstName", "lastName", "email", "phone", "zip", "customer", "shippingAddress",
                      "city", "name"):
            assert field not in query, field
    log_lines = [line for line in source.splitlines() if "log." in line or line.strip().startswith('"SHIPPING_LABEL')]
    for line in log_lines:
        for forbidden in ("url", "address", "origin", "detail", "message", "str(exc)", "exc)"):
            assert forbidden not in line.replace("type(exc)", ""), line
    # The sellers' ledger is never written by this module.
    assert "financial_ledger_entries" not in source


def test_migration_is_additive_owner_scoped_and_guarded():
    sql = (ROOT / "database/migrations/20261202190000_shipping_label_purchases.sql").read_text(encoding="utf-8")
    assert sql.strip().startswith("--") and "begin;" in sql and sql.strip().endswith("commit;")
    for forbidden in ("drop table", "alter table tcg.financial", "truncate", "delete from", "disable row level"):
        assert forbidden not in sql.split("begin;", 1)[1].lower(), forbidden
    for table in ("owner_posting_addresses", "shipping_label_purchases", "shipping_label_cost_entries"):
        assert f"alter table tcg.{table} enable row level security;" in sql
        assert f"revoke all on tcg.{table} from" in sql
    assert sql.count("where status in ('RESERVED','SUBMITTED','PURCHASED','UNKNOWN')") == 2
    assert "tcg.prevent_finance_mutation()" in sql and "tcg.audit_finance_change()" in sql
    for state in ("RESERVED", "SUBMITTED", "PURCHASED", "FAILED", "UNKNOWN", "VOIDED"):
        assert f"'{state}'" in sql


def test_time_windows_keep_a_stuck_purchase_from_being_bought_again():
    assert labels.RESERVED_STALE_AFTER >= timedelta(minutes=1)
    assert labels.SUBMITTED_UNKNOWN_AFTER >= timedelta(minutes=1)
    assert set(labels.LIVE_STATUSES) == {"RESERVED", "SUBMITTED", "PURCHASED", "UNKNOWN"}


# --- Review fixes (PR #1205): Shopify is read before anything unlocks a second purchase -----------
from contextlib import asynccontextmanager  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import asyncpg  # noqa: E402

from app.shopify_client import ShopifyApiError  # noqa: E402

RESERVED_AT = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
RESULT = "gid://shopify/ShippingLabelPurchaseResult/55"


class FakeShopify:
    """Answers reads only. Any purchase attempt fails the test."""

    api_version = "2026-07"

    def __init__(self, fulfilments=(), *, result=None, documents=None, down=False):
        self.fulfilments, self.result, self.documents, self.down = list(fulfilments), result, documents, down
        self.queries: list[str] = []

    async def graphql(self, *, query, variables=None):
        if "shippingLabelPurchase(" in query:
            raise AssertionError("Shopify must never be asked to buy here")
        if self.down:
            raise ShopifyApiError("Shopify Admin API request timed out", retryable=True)
        if "DropRateShopifyShippingLabelStatus" in query:
            self.queries.append("poll")
            return {"node": self.result}
        if "DropRateLabelFulfilments" in query:
            self.queries.append("fulfilments")
            return {"order": {"id": variables["id"], "fulfillments": self.fulfilments}}
        if "DropRateShopifyShippingLabelDocuments" in query:
            self.queries.append("documents")
            return {"shippingLabel": {"id": variables["id"], "cancellable": True,
                                      "shippingDocuments": self.documents or []}}
        raise AssertionError(f"unexpected Shopify call: {query[:60]}")


def _poll(status, label=None):
    return {"id": RESULT, "status": status, "done": status != "PENDING_PURCHASE", "errors": [],
            "shippingLabels": [{"id": label, "cancellable": True, "printed": False,
                                "trackingInfo": {"number": "EF123456789GB", "company": "Royal Mail", "url": None},
                                "shippingDocuments": []}] if label else []}


def _journal(status, **extra):
    return {"id": uuid4(), "status": status, "shopify_result_gid": None, "shopify_order_id": "5001",
            "reserved_at": RESERVED_AT, "order_item_ids": [uuid4()], "owner_id": uuid4(),
            "required_service": TRACKED, "shopify_label_gid": None, "carrier": None, "tracking_number": None,
            "tracking_url": None, "failure_code": None, "charged_minor": None, "price_ceiling_minor": 500,
            "submitted_at": None, **extra}


class FakeConnection:
    def __init__(self, store):
        self.store = store

    async def execute(self, sql, *args):
        if self.store.missing_tables:
            raise asyncpg.UndefinedTableError("relation does not exist")
        self.store.executed.append(" ".join(sql.split()))
        return "UPDATE 1"

    async def fetchrow(self, sql, *args):
        if self.store.missing_tables:
            raise asyncpg.UndefinedTableError("relation does not exist")
        flat = " ".join(sql.split())
        self.store.executed.append(flat)
        if "set shopify_result_gid=coalesce(shopify_result_gid,$2)" in flat:
            if self.store.row.get("shopify_result_gid") is None:
                self.store.row["shopify_result_gid"] = args[1]
            return dict(self.store.row)
        return None

    async def fetch(self, sql, *args):
        return []


def _fake_database(monkeypatch, row, *, missing_tables=False):
    store = SimpleNamespace(row=dict(row), executed=[], moves=[], alerts=[], missing_tables=missing_tables)

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield FakeConnection(store)

    async def admin_label(connection, label_id):
        return dict(store.row)

    async def line_gids(pool, user_id, request_id, journal_row):
        return {LINE_A}

    async def move(pool, user_id, request_id, label_id, expected, status, **fields):
        if store.row["status"] not in expected:
            return None
        store.moves.append(status)
        store.row["status"] = status
        for column, value in fields.items():
            if value is not None and store.row.get(column) is None:
                store.row[column] = value
        return dict(store.row)

    async def reload(pool, user_id, request_id, label_id):
        return dict(store.row)

    async def alert(*args, **kwargs):
        store.alerts.append(kwargs.get("code"))

    async def access(connection):
        return {"owner_id": store.row["owner_id"], "access_role": "OWNER"}

    monkeypatch.setattr(labels, "user_connection", connection)
    monkeypatch.setattr(labels, "_admin_label", admin_label)
    monkeypatch.setattr(labels, "_line_gids", line_gids)
    monkeypatch.setattr(labels, "_move", move)
    monkeypatch.setattr(labels, "_reload", reload)
    monkeypatch.setattr(labels, "alert_founder", alert)
    monkeypatch.setattr(labels, "current_access_context", access)
    return store


NOT_BOUGHT = labels.ResolveRequest(outcome="NOT_BOUGHT", reason="Checked Shopify admin")


def _resolve(store, shopify):
    return asyncio.run(labels.resolve_unknown(object(), uuid4(), "req", store.row["id"], NOT_BOUGHT, client=shopify))


def _http_error(call):
    with pytest.raises(HTTPException) as raised:
        call()
    return raised.value


def test_not_bought_adopts_a_label_shopify_has_and_get_label_stays_locked(monkeypatch):
    store = _fake_database(monkeypatch, _journal("UNKNOWN", failure_code="NO_CLEAR_ANSWER"))
    shopify = FakeShopify([_fulfilment(9, [LINE_A])])
    assert _resolve(store, shopify) == {"state": "PURCHASED", "adopted_from_shopify": True}
    assert store.row["status"] == "PURCHASED" and store.row["shopify_label_gid"].endswith("/9")
    assert not any("FOUNDER_CONFIRMED_NOT_BOUGHT" in sql for sql in store.executed)
    view = labels.label_view(store.row)
    assert view["can_get"] is False and view["state"] == "PRINT"


def test_not_bought_reads_the_purchase_by_its_id_first(monkeypatch):
    store = _fake_database(monkeypatch, _journal("UNKNOWN", shopify_result_gid=RESULT))
    shopify = FakeShopify([], result=_poll("PURCHASED", "gid://shopify/ShippingLabel/31"))
    assert _resolve(store, shopify)["adopted_from_shopify"] is True
    assert shopify.queries[0] == "poll" and store.row["tracking_number"] == "EF123456789GB"
    # Still being made in Shopify: refused, nothing changed.
    store = _fake_database(monkeypatch, _journal("UNKNOWN", shopify_result_gid=RESULT))
    error = _http_error(lambda: _resolve(store, FakeShopify([], result=_poll("PENDING_PURCHASE"))))
    assert error.status_code == 409 and store.row["status"] == "UNKNOWN" and not store.moves


def test_not_bought_only_when_shopify_shows_no_live_label(monkeypatch):
    store = _fake_database(monkeypatch, _journal("UNKNOWN"))
    # A voided label and an unrelated card's label do not count.
    shopify = FakeShopify([_fulfilment(9, [LINE_A], display="LABEL_VOIDED"), _fulfilment(8, [LINE_B])])
    assert _resolve(store, shopify) == {"state": "FAILED", "adopted_from_shopify": False}
    assert any("FOUNDER_CONFIRMED_NOT_BOUGHT" in sql and "status='UNKNOWN'" in sql for sql in store.executed)


@pytest.mark.parametrize("fulfilments", [
    [_fulfilment(9, [LINE_A, LINE_B])],                                  # a label that also covers another card
    [_fulfilment(9, [LINE_A], created="2026-12-01T10:00:00Z")],          # an older live label on this card
    [_fulfilment(9, [LINE_A]), _fulfilment(8, [LINE_A])],                # two live labels
])
def test_not_bought_is_refused_when_shopify_shows_a_label_it_cannot_match(monkeypatch, fulfilments):
    store = _fake_database(monkeypatch, _journal("UNKNOWN"))
    error = _http_error(lambda: _resolve(store, FakeShopify(fulfilments)))
    assert error.status_code == 409 and store.row["status"] == "UNKNOWN" and not store.executed


def test_not_bought_is_refused_when_shopify_cannot_be_read(monkeypatch):
    store = _fake_database(monkeypatch, _journal("UNKNOWN"))
    error = _http_error(lambda: _resolve(store, FakeShopify(down=True)))
    assert error.status_code == 503 and store.row["status"] == "UNKNOWN" and not store.executed


def test_a_cancelled_fulfilment_whose_label_is_not_voided_still_counts_as_bought():
    cancelled = {**_fulfilment(9, [LINE_A], display="CANCELED"), "status": "CANCELLED"}
    order = {"fulfillments": [cancelled]}
    decision, found = labels.not_bought_decision(None, order, {LINE_A}, since=RESERVED_AT)
    assert decision == "ADOPT" and found["cancelled"] is True and found["voided"] is False
    assert labels.label_from_fulfilments(order, {LINE_A}, since=RESERVED_AT)["label_gid"].endswith("/9")


def _void(store, shopify, **request):
    payload = labels.VoidRequest(reason="Seller printed the wrong size", **request)
    return asyncio.run(labels.void_label(object(), uuid4(), "req", store.row["id"], payload, client=shopify))


def test_void_counts_only_when_shopify_shows_the_label_itself_voided(monkeypatch):
    bought = _journal("PURCHASED", shopify_label_gid="gid://shopify/ShippingLabel/9", charged_minor=345)
    store = _fake_database(monkeypatch, bought)
    cancelled = {**_fulfilment(9, [LINE_A], display="CANCELED"), "status": "CANCELLED"}
    error = _http_error(lambda: _void(store, FakeShopify([cancelled])))
    assert error.status_code == 409 and "not voided" in error.detail
    assert not store.executed, "a cancelled fulfilment must not reverse the cost or unlock a new label"
    error = _http_error(lambda: _void(store, FakeShopify([_fulfilment(9, [LINE_A])])))
    assert error.status_code == 409 and not store.executed
    assert _void(store, FakeShopify([_fulfilment(9, [LINE_A], display="LABEL_VOIDED")])) == {
        "state": "VOIDED", "reversed_minor": 345, "confirmed_by": "SHOPIFY"}
    assert any("status='VOIDED'" in sql for sql in store.executed)
    assert any("shipping_label_cost_entries" in sql for sql in store.executed)


def test_a_label_shopify_does_not_list_cannot_be_voided_on_the_founders_word(monkeypatch):
    store = _fake_database(monkeypatch, _journal("PURCHASED", shopify_label_gid="gid://shopify/ShippingLabel/9"))
    error = _http_error(lambda: _void(store, FakeShopify([]), confirm_not_in_shopify=True))
    assert error.status_code == 409 and not store.executed
    # A label the founder marked bought by hand has no Shopify id to check: their word is recorded.
    store = _fake_database(monkeypatch, _journal("PURCHASED"))
    assert _http_error(lambda: _void(store, FakeShopify([]))).status_code == 409
    assert _void(store, FakeShopify([]), confirm_not_in_shopify=True)["confirmed_by"] == "FOUNDER"


def test_shopifys_purchase_id_is_kept_whatever_state_the_row_is_in(monkeypatch):
    for status in ("UNKNOWN", "FAILED"):
        store = _fake_database(monkeypatch, _journal(status))
        row = asyncio.run(labels._keep_result_gid(object(), uuid4(), True, "req", store.row["id"], RESULT))
        assert row["shopify_result_gid"] == RESULT and row["status"] == status
        sql = next(s for s in store.executed if "shopify_result_gid=coalesce" in s)
        assert sql.split("where", 1)[1].split("returning", 1)[0].strip() == "id=$1", "stored in any state"
        assert store.alerts == ([] if status == "UNKNOWN" else ["LABEL_UNKNOWN"])
    # An UNKNOWN row holding the id is then resolved by polling it, not by matching fulfilments.
    store = _fake_database(monkeypatch, _journal("UNKNOWN", shopify_result_gid=RESULT))
    shopify = FakeShopify([], result=_poll("PURCHASED", "gid://shopify/ShippingLabel/31"))
    after = asyncio.run(labels._advance(object(), uuid4(), True, "req", dict(store.row), shopify))
    assert after["status"] == "PURCHASED" and shopify.queries == ["poll"]


def test_a_stuck_reserved_row_after_a_restart_is_resolved_by_reading_shopify_never_by_buying(monkeypatch):
    stuck = _journal("RESERVED", reserved_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    store = _fake_database(monkeypatch, stuck)
    # Shopify did buy it before the restart: the label on the order is adopted.
    created = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    shopify = FakeShopify([_fulfilment(9, [LINE_A], created=created)])
    after = asyncio.run(labels._advance(object(), uuid4(), True, "req", dict(store.row), shopify))
    assert store.moves == ["UNKNOWN", "PURCHASED"] and after["shopify_label_gid"].endswith("/9")
    assert store.alerts == ["LABEL_UNKNOWN"]
    # Shopify shows nothing: it stays unclear (locked) and the founder is told. Nothing is bought.
    store = _fake_database(monkeypatch, stuck)
    after = asyncio.run(labels._advance(object(), uuid4(), True, "req", dict(store.row), FakeShopify([])))
    assert after["status"] == "UNKNOWN" and labels.label_view(after)["can_get"] is False
    # A fresh reservation (a purchase still in flight) is left alone.
    store = _fake_database(monkeypatch, _journal("RESERVED", reserved_at=datetime.now(timezone.utc)))
    shopify = FakeShopify([])
    assert asyncio.run(labels._advance(object(), uuid4(), True, "req", dict(store.row), shopify))["status"] == "RESERVED"
    assert shopify.queries == []


def _route_request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                           state=SimpleNamespace(request_id="req"))


ADDRESS = labels.PostingAddress(first_name="Sam", last_name="Seller", address1="1 Seller Road", city="Leeds",
                                postcode="LS1 1AA")


def test_posting_address_routes_are_behind_the_master_switch(monkeypatch):
    store = _fake_database(monkeypatch, _journal("RESERVED"))
    user = SimpleNamespace(user_id=uuid4())
    for call in (lambda: labels.get_posting_address(_route_request(), user),
                 lambda: labels.save_posting_address(ADDRESS, _route_request(), user)):
        error = _http_error(lambda: asyncio.run(call()))
        assert error.status_code == 409 and error.detail["code"] == "LABELS_OFF"
    assert not store.executed


def test_posting_address_routes_answer_cleanly_before_the_migration_exists(monkeypatch):
    _configured(monkeypatch)
    _fake_database(monkeypatch, _journal("RESERVED"), missing_tables=True)
    user = SimpleNamespace(user_id=uuid4())
    for call in (lambda: labels.get_posting_address(_route_request(), user),
                 lambda: labels.save_posting_address(ADDRESS, _route_request(), user)):
        error = _http_error(lambda: asyncio.run(call()))
        assert error.status_code == 503 and error.detail["code"] == "LABELS_NOT_INSTALLED"


def test_with_no_document_hosts_set_the_label_document_is_never_fetched(monkeypatch, caplog):
    _configured(monkeypatch)
    bought = _journal("PURCHASED", shopify_label_gid="gid://shopify/ShippingLabel/9")
    store = _fake_database(monkeypatch, bought)

    async def parcel(connection, access, order_item_id):
        return {"latest": dict(store.row), "problem": None}

    fetched: list[str] = []

    async def fetch(link):
        fetched.append(link)
        return b"%PDF", "application/pdf"

    monkeypatch.setattr(labels, "_load_parcel", parcel)
    monkeypatch.setattr(labels, "fetch_document", fetch)
    shopify = FakeShopify(documents=[{"documentType": "LABEL", "format": "PDF",
                                      "url": "https://labels.shopifycdn.example/BUYER-NAME.pdf"}])
    with caplog.at_level("WARNING"):
        error = _http_error(lambda: asyncio.run(labels.label_document(object(), uuid4(), "req", uuid4(),
                                                                      client=shopify)))
    assert error.status_code == 503 and error.detail["code"] == "LABEL_HOSTS_NOT_SET" and not fetched
    assert "labels.shopifycdn.example" in caplog.text and "BUYER-NAME" not in caplog.text
    monkeypatch.setenv("TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS", "shopifycdn.example")
    response = asyncio.run(labels.label_document(object(), uuid4(), "req", uuid4(), client=shopify))
    assert response.body == b"%PDF" and len(fetched) == 1


def test_package_type_is_a_documented_assumption():
    assert labels.PACKAGE_TYPE == "ENVELOPE"
    source = (ROOT / "backend/app/shipping_labels.py").read_text(encoding="utf-8")
    assert "package_type=PACKAGE_TYPE" in source
