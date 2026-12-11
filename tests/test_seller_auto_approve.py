"""Plan 18 WP-A: one way to sell, no approval request.

Owner decision 29 Nov 2026 ("Auto approve all"): a seller's listing goes on
sale with no Drop Rate check. The old listing form must use the same rules as
the one-tap Sell button, and anything that does wait must be visible to
founders.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import owner_inventory as api
from app import quick_sell as qs
from app import seller_checks as sc

CAT = str(uuid4())
RUN = {"decision": "EXACT_CANDIDATE", "top_catalogue_id": CAT, "risk_flags": []}
FEEDBACK = {"outcome": "CONFIRMED_TOP", "selected_catalogue_id": CAT}
SELLER = {"owner_id": uuid4(), "owner_type": "CONSIGNOR", "access_role": "OWNER"}
FOUNDER = {"owner_id": uuid4(), "owner_type": "FOUNDER", "access_role": "PLATFORM_ADMIN", "business_allowed": True}


def _item(**overrides):
    return {"product_type": "CARD", "catalogue_id": CAT, "language": "English", "condition": "Near Mint",
            "grading_company": None, "grade": None, "identity_ready": False,
            "market_value_minor": 120, "recommended_retail_minor": 150, **overrides}


@pytest.fixture(autouse=True)
def _default_switch(monkeypatch):
    monkeypatch.delenv("TCG_SELLER_LISTING_CHECK_ENABLED", raising=False)


def test_the_check_is_off_unless_switched_on(monkeypatch):
    assert qs.seller_listing_check_enabled() is False
    monkeypatch.setenv("TCG_SELLER_LISTING_CHECK_ENABLED", " TRUE ")
    assert qs.seller_listing_check_enabled() is True


@pytest.mark.parametrize("item, run, feedback, price, basis", [
    (_item(), RUN, FEEDBACK, 150, qs.SELLER_BASIS_UNDER_LIMIT),
    (_item(), RUN, FEEDBACK, 5_000, qs.SELLER_BASIS_AUTO),
    (_item(market_value_minor=30_000), RUN, FEEDBACK, 150, qs.SELLER_BASIS_AUTO),
    (_item(grading_company="PSA", grade="10"), RUN, FEEDBACK, 150, qs.SELLER_BASIS_AUTO),
    (_item(), {**RUN, "risk_flags": ["PROVIDER_PRINTING_AMBIGUITY"]}, FEEDBACK, 150, qs.SELLER_BASIS_UNDER_LIMIT),
    (_item(), None, None, 150, qs.SELLER_BASIS_UNDER_LIMIT),
    (_item(), RUN, None, 150, qs.SELLER_BASIS_UNDER_LIMIT),
])
def test_seller_listings_are_approved_without_a_check(item, run, feedback, price, basis):
    assert qs.identity_decision(item, founder=False, run=run, feedback=feedback, price_minor=price) == (basis, None)


@pytest.mark.parametrize("feedback", [
    {**FEEDBACK, "outcome": "REJECTED_ALL"},
    {**FEEDBACK, "selected_catalogue_id": str(uuid4())},
])
def test_a_scan_that_disagrees_with_the_saved_card_still_waits(feedback):
    basis, reason = qs.identity_decision(_item(), founder=False, run=RUN, feedback=feedback, price_minor=150)
    assert basis == "" and "do not match" in reason


def test_a_finish_picked_for_the_same_card_counts_as_a_match():
    other = {**FEEDBACK, "selected_catalogue_id": str(uuid4())}
    assert qs.identity_decision(_item(), founder=False, run=RUN, feedback=other, price_minor=150,
                                scan_same_card=True) == (qs.SELLER_BASIS_UNDER_LIMIT, None)
    # A rejected scan is still a mismatch, whatever the saved card is.
    rejected = {**other, "outcome": "REJECTED_ALL"}
    basis, reason = qs.identity_decision(_item(), founder=False, run=RUN, feedback=rejected, price_minor=150,
                                         scan_same_card=True)
    assert basis == "" and "do not match" in reason


def test_same_card_rule_compares_game_number_and_name():
    sql = " ".join(qs.SAME_CARD_SQL.split())
    for part in ("scanned.game=saved.game", "upper(btrim(scanned.card_number))", "lower(btrim(scanned.name))",
                 "scanned.product_type='CARD'"):
        assert part in sql
    # An empty card number never makes two cards "the same".
    assert "nullif(upper(btrim(scanned.card_number)),'')" in sql


def test_seller_confirmed_card_can_be_relisted_or_repriced_at_any_price():
    item = _item(identity_ready=True)
    assert qs.identity_decision(item, founder=False, run=None, feedback=None, price_minor=30_000,
                                prior_basis=qs.SELLER_BASIS_UNDER_LIMIT) == ("ALREADY_CONFIRMED", None)
    live = {"status": "APPROVED", "source_record": {"quick_sell": {"identity_basis": qs.SELLER_BASIS_UNDER_LIMIT}}}
    assert api.seller_confirmed_price_over_limit(live, SELLER, 30_000) is False


def test_founder_queue_lists_every_waiting_seller_item_not_only_one_tap_ones():
    assert "i.status='INSPECTION' and i.sale_intent='FOR_SALE'" in sc.QUEUE_SQL
    assert "? 'quick_sell'" not in sc.QUEUE_SQL


# --- 24-G: the old listing form no longer sells cards; a stale page is told to refresh ---

def _old_form(monkeypatch, product_type, exists=True):
    item_id, catalogue = uuid4(), uuid4()

    class Connection:
        async def fetchrow(self, sql, *args):
            assert sql == "select * from tcg.inventory_items where id=$1 and owner_id=$2"
            return {"id": item_id, "catalogue_id": catalogue} if exists else None

        async def fetchval(self, sql, *args):
            assert args == (catalogue,)
            return product_type

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    old = AsyncMock(return_value={"item": {"status": "INSPECTION"}, "message": "old path"})
    monkeypatch.setattr(api, "user_connection", connection)
    monkeypatch.setattr(api, "save_selling_price", old)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="r"))
    return item_id, request, SimpleNamespace(user_id=uuid4()), old


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [SELLER, FOUNDER])
async def test_old_form_refuses_cards_with_a_plain_refresh_message(monkeypatch, access):
    item_id, request, user, old = _old_form(monkeypatch, "CARD")
    sell = AsyncMock()
    monkeypatch.setattr(qs, "sell", sell)
    payload = api.ListingRequest(version=4, store_price_minor=200, condition="Near Mint")
    with pytest.raises(HTTPException) as error:
        await api.approval_request(item_id, payload, request, user, access)
    assert error.value.status_code == 410
    assert error.value.detail == "Please refresh the page. Cards are now sold with the Sell button."
    assert not sell.called and not old.called, "nothing is saved or listed"


@pytest.mark.asyncio
@pytest.mark.parametrize("access, product_type, exists", [
    (FOUNDER, "COMIC", True), (SELLER, "COMIC", True), (SELLER, "SEALED", True), (SELLER, "CARD", False),
])
async def test_other_item_types_and_unknown_items_keep_the_old_path(monkeypatch, access, product_type, exists):
    item_id, request, user, old = _old_form(monkeypatch, product_type, exists)
    sell = AsyncMock()
    monkeypatch.setattr(qs, "sell", sell)
    result = await api.approval_request(item_id, api.SellingPrice(version=4, store_price_minor=200), request, user, access)
    assert result["message"] == "old path" and not sell.called
    assert old.await_args.kwargs == {"approval_request": True}
