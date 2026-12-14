from __future__ import annotations

import json
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from fastapi import HTTPException

from app import quick_sell as qs

OWNER, USER, ITEM, CAT, RUN_ID, LOC = (uuid4() for _ in range(6))


def _settings(enabled=True):
    return SimpleNamespace(shopify_seller_sync_enabled=enabled, shopify_publish_enabled=enabled)


@pytest.fixture
def harness(monkeypatch):
    # Most tests here describe the optional Drop Rate check (plan 16 WP-B).
    # Plan 18 WP-A made it off by default; `auto` below tests the default.
    monkeypatch.setenv("TCG_SELLER_LISTING_CHECK_ENABLED", "true")
    state = {
        "item": {"id": ITEM, "owner_id": OWNER, "version": 3, "status": "DRAFT",
                 "sale_intent": "PERSONAL_COLLECTION", "storage_location_id": None,
                 "source_record": {"recognition_run_id": str(RUN_ID)}},
        "detail": {"product_type": "CARD", "catalogue_id": CAT, "language": "English",
                   "condition": "Near Mint", "grading_company": None, "grade": None,
                   "identity_ready": False, "market_value_minor": 120, "recommended_retail_minor": 150},
        "run": {"decision": "EXACT_CANDIDATE", "top_catalogue_id": CAT, "risk_flags": []},
        "feedback": {"outcome": "CONFIRMED_TOP", "selected_catalogue_id": CAT},
        "locations": [],  # founder's active locations
        "usual": None,  # where most of the founder's stock for sale is kept
        "picture": {"state": "READY", "reason": None}, "picture_calls": [],
        "dispatch": None,
        "update": None,
        "published": [],
        "publish_error": None,
        "settings": _settings(),
        "profiles": set(),
        "profile_inserts": [],
        # The value the seller is shown (defaults to the stored one: £1.20).
        "screen": {"market_value_minor": 120, "recommended_retail_minor": 150},
        "screen_error": None,
        "value_lookups": 0,
        "savepoints": 0,
        # Same game, number and name as the scan's confirmed card (finish picked later).
        "same_card": False, "same_card_calls": [],
    }

    class Connection:
        async def fetchrow(self, sql, *args):
            if sql.startswith("select * from tcg.inventory_items"):
                assert args == (ITEM, OWNER) or args[1] == OWNER
                return deepcopy(state["item"]) if args[0] == ITEM else None
            if sql == qs.DETAIL_SQL:
                return deepcopy(state["detail"])
            if "from tcg.recognition_runs" in sql:
                assert args[1] == OWNER
                return deepcopy(state["run"])
            if "from tcg.recognition_feedback" in sql:
                assert args[1] == OWNER
                return deepcopy(state["feedback"])
            if sql.lstrip().startswith("update tcg.inventory_items"):
                assert "owner_id=$2 and version=$3" in sql and args[1] == OWNER
                state["update"] = {"price": args[3], "condition": args[4], "location": args[5],
                                   "status": args[6], "confirm": args[7], "quick_sell": json.loads(args[8]),
                                   "language": args[10]}
                state["updates"] = state.get("updates", 0) + 1
                state["item"].update(version=args[2] + 1, status=args[6], sale_intent="FOR_SALE")
                return {"id": ITEM, "inventory_code": "INV-1", "status": args[6], "sale_intent": "FOR_SALE",
                        "version": args[2] + 1, "store_price_minor": args[3]}
            raise AssertionError(sql)

        async def fetchval(self, sql, *args):
            if sql == qs.SAME_CARD_SQL:
                state["same_card_calls"].append(args)
                return state["same_card"]
            if "from tcg.storage_locations where owner_id=$1 and code=$2" in sql:
                assert args == (OWNER, qs.SELLER_DISPATCH_CODE)
                return state["dispatch"]
            if "insert into tcg.storage_locations" in sql:
                assert args == (OWNER, qs.SELLER_DISPATCH_CODE)
                state["dispatch"] = uuid4()
                return state["dispatch"]
            if "group by i.storage_location_id" in sql:
                assert args == (OWNER,)
                return state["usual"]
            if "exists(select 1 from tcg.storage_locations where id=$1" in sql:
                return args[0] in state["locations"] and args[1] == OWNER
            if "from tcg.shopify_shipping_profiles" in sql:
                assert args[0] == OWNER
                if len(args) == 1:  # does this owner have any active profile at all?
                    return bool(state["profiles"])
                return args[1] in state["profiles"]
            raise AssertionError(sql)

        async def fetch(self, sql, *args):
            if sql == qs.GAME_LANGUAGES_SQL:
                state.setdefault("language_lookups", []).append(args)
                return [{"language": language} for language in state.get("game_languages", ["Japanese", "EN", "Korean"])]
            if "from tcg.storage_locations where owner_id=$1 and active" in sql:
                return [{"id": loc} for loc in state["locations"][:2]]
            raise AssertionError(sql)

        async def execute(self, sql, *args):
            if "insert into tcg.shopify_shipping_profiles" in sql:
                assert args[0] == OWNER and args[4] == USER
                state["profiles"].add(args[1])
                state["profile_inserts"].append(args[1])
            return "UPDATE 0"

        @asynccontextmanager
        async def transaction(self):
            state["savepoints"] += 1
            yield

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    async def shared_values(connection, items):
        """Stand-in for add_shared_reference_values: what the seller's screen shows."""
        state["value_lookups"] += 1
        if state["screen_error"]:
            raise state["screen_error"]
        for item in items:
            item.update(deepcopy(state["screen"]))
        return items

    async def publish(connection, **kwargs):
        if state["publish_error"]:
            raise state["publish_error"]
        state["published"].append(kwargs)
        return dict(state.get("publish_result") or {"status": "PUBLISHED"})

    monkeypatch.setattr(qs, "user_connection", connection)
    async def picture(connection, **kwargs):
        state["picture_calls"].append(kwargs)
        return state["picture"]

    monkeypatch.setattr(qs, "ensure_stock_image", picture)
    monkeypatch.setattr(qs, "publish_inventory_to_shopify", publish)
    monkeypatch.setattr(qs, "request_shopify_sync", lambda request: None)
    monkeypatch.setattr(qs, "get_settings", lambda: state["settings"])
    monkeypatch.setattr(qs, "add_shared_reference_values", shared_values)
    return state


REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                          state=SimpleNamespace(request_id="req-1"))
USER_OBJ = SimpleNamespace(user_id=USER)
SELLER = {"owner_id": OWNER, "owner_type": "CONSIGNOR", "access_role": "OWNER"}
FOUNDER = {"owner_id": OWNER, "owner_type": "FOUNDER", "access_role": "PLATFORM_ADMIN", "business_allowed": True}


async def _sell(access, **body):
    payload = qs.SellRequest(version=3, store_price_minor=body.pop("price", 150), **body)
    return await qs.sell(ITEM, payload, REQUEST, USER_OBJ, access)


@pytest.mark.asyncio
async def test_seller_exact_match_under_50_goes_live_with_own_dispatch_location(harness):
    result = await _sell(SELLER, condition="Near Mint")
    assert result["state"] == "LIVE"
    assert harness["update"]["status"] == "APPROVED" and harness["update"]["confirm"] is True
    assert harness["update"]["location"] == harness["dispatch"] is not None
    assert harness["update"]["quick_sell"]["identity_basis"] == "SELLER_CONFIRMED_UNDER_LIMIT"
    assert harness["update"]["quick_sell"]["who_posts"] == "SELF"
    published = harness["published"][0]
    assert published["actor_user_id"] == USER and published["expected_version"] == 4
    assert published["owner_id"] == OWNER and published["test_mode"] is False


@pytest.mark.asyncio
async def test_seller_card_worth_50_waits_for_a_person_and_is_not_published(harness):
    result = await _sell(SELLER, price=5_000)
    assert result["state"] == "CHECKING" and "£50" in result["reasons"][0]
    assert harness["update"]["status"] == "INSPECTION" and harness["update"]["confirm"] is False
    assert harness["published"] == []


@pytest.mark.asyncio
async def test_seller_choosing_drop_rate_to_post_waits_for_arrival(harness):
    result = await _sell(SELLER, who_posts="DROP_RATE")
    assert result["state"] == "SEND_TO_DROP_RATE"
    assert harness["update"]["status"] == "INSPECTION" and harness["update"]["location"] is None
    assert harness["dispatch"] is None and harness["published"] == []


@pytest.mark.asyncio
async def test_founder_confirmation_goes_live_with_their_only_location(harness):
    harness["locations"] = [LOC]
    harness["run"] = None
    result = await _sell(FOUNDER, price=20_000)
    assert result["state"] == "LIVE"
    assert harness["update"]["location"] == LOC
    assert harness["update"]["quick_sell"]["identity_basis"] == "FOUNDER_CONFIRMED"


@pytest.mark.asyncio
async def test_founder_with_several_locations_and_no_stock_for_sale_must_choose(harness):
    harness["locations"] = [LOC, uuid4()]
    with pytest.raises(HTTPException) as exc:
        await _sell(FOUNDER)
    assert exc.value.status_code == 422 and exc.value.detail["needs"] == "storage_location"
    assert harness["update"] is None
    result = await _sell(FOUNDER, storage_location_id=LOC)
    assert result["state"] == "LIVE" and harness["update"]["location"] == LOC


@pytest.mark.asyncio
async def test_founder_cannot_pick_someone_elses_location(harness):
    harness["locations"] = [LOC]
    with pytest.raises(HTTPException) as exc:
        await _sell(FOUNDER, storage_location_id=uuid4())
    assert exc.value.status_code == 422 and harness["update"] is None


@pytest.mark.asyncio
async def test_not_near_mint_is_blocked_before_any_change(harness):
    with pytest.raises(HTTPException) as exc:
        await _sell(SELLER, condition="Lightly Played")
    assert exc.value.detail["state"] == "BLOCKED"
    assert "Near Mint" in exc.value.detail["reasons"][0]
    assert harness["update"] is None and harness["published"] == []


@pytest.mark.asyncio
async def test_stale_version_is_refused(harness):
    harness["item"]["version"] = 4
    with pytest.raises(HTTPException) as exc:
        await _sell(SELLER)
    assert exc.value.status_code == 409 and harness["update"] is None


@pytest.mark.asyncio
async def test_sold_card_cannot_be_put_on_sale(harness):
    harness["item"]["status"] = "SOLD"
    with pytest.raises(HTTPException) as exc:
        await _sell(SELLER)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_listing_switched_off_leaves_card_approved_and_queued(harness):
    harness["settings"] = _settings(enabled=False)
    result = await _sell(SELLER)
    assert result["state"] == "QUEUED" and "switched off" in result["reasons"][0]
    assert harness["update"]["status"] == "APPROVED" and harness["published"] == []


@pytest.mark.asyncio
async def test_publisher_blockers_come_back_as_plain_reasons(harness):
    harness["publish_error"] = HTTPException(422, {"message": "not eligible", "missing": ["FRONT/BACK photos"]})
    result = await _sell(SELLER)
    assert result["state"] == "QUEUED"
    assert any("front and back photos" in reason and "£50" not in reason for reason in result["reasons"])
    # A definite blocker is not something the background pass will fix by itself.
    assert result["retrying"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    pytest.param(lambda: __import__("asyncpg").exceptions.QueryCanceledError("statement timeout"), id="database"),
    pytest.param(lambda: __import__("app.shopify_client", fromlist=["ShopifyApiError"]).ShopifyApiError(
        "Shopify Admin API request timed out", retryable=True), id="shopify"),
    pytest.param(lambda: RuntimeError("unexpected"), id="other"),
])
async def test_publish_failure_after_approval_is_queued_not_a_500(harness, caplog, error):
    harness["publish_error"] = error()
    with caplog.at_level("ERROR", logger="app.quick_sell"):
        result = await _sell(SELLER)
    assert result["state"] == "QUEUED"
    assert result["reasons"] == ["Listing is taking longer than usual; we'll keep trying."]
    # The approval committed before publishing stays consistent: the card is
    # APPROVED and FOR_SALE at the new version, so the background pass lists it.
    assert harness["update"]["status"] == "APPROVED"
    assert result["item"]["status"] == "APPROVED" and result["item"]["version"] == 4
    assert harness["item"]["sale_intent"] == "FOR_SALE"
    record = next(r for r in caplog.records if "QUICK_SELL_PUBLISH_FAILED" in r.getMessage())
    message = record.getMessage()
    assert type(harness["publish_error"]).__name__ in message and "test_quick_sell_endpoint.py:publish:" in message
    assert "statement timeout" not in message and "timed out" not in message and "unexpected" not in message


@pytest.mark.asyncio
async def test_cancellation_during_publish_is_not_swallowed(harness):
    import asyncio
    harness["publish_error"] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _sell(SELLER)


@pytest.mark.asyncio
async def test_seller_gets_drop_rates_raw_card_shipping_default_once(harness):
    await _sell(SELLER)
    assert harness["profile_inserts"] == ["RAW_CARD"]
    harness["item"]["version"] = 3
    await _sell(SELLER)
    assert harness["profile_inserts"] == ["RAW_CARD"]  # existing profile untouched


@pytest.mark.asyncio
async def test_no_shipping_default_for_cards_waiting_for_a_check_or_a_founder_who_has_profiles(harness):
    await _sell(SELLER, price=5_000)
    harness["item"]["version"] = 3
    harness["locations"] = [LOC]
    harness["profiles"] = {"FOUNDER_OWN_PROFILE"}
    await _sell(FOUNDER)
    assert harness["profile_inserts"] == []


@pytest.mark.asyncio
async def test_founder_with_no_location_and_no_profile_lists_in_one_call_like_a_seller(harness):
    # Owner rule (4 Dec 2026): a founder presses the same Sell button as a seller.
    harness["run"] = None
    assert harness["locations"] == [] and harness["profiles"] == set()
    result = await _sell(FOUNDER)
    assert result["state"] == "LIVE"
    assert harness["update"]["status"] == "APPROVED"
    assert harness["update"]["location"] == harness["dispatch"] is not None   # "I post it myself"
    assert harness["profile_inserts"] == ["RAW_CARD"]
    assert harness["published"] and harness["published"][0]["owner_id"] == OWNER
    # A second card reuses both; nothing is created twice.
    harness["item"].update(version=3, status="DRAFT", sale_intent="PERSONAL_COLLECTION")
    first = harness["dispatch"]
    await _sell(FOUNDER)
    assert harness["dispatch"] == first and harness["profile_inserts"] == ["RAW_CARD"]


@pytest.mark.asyncio
async def test_existing_dispatch_location_is_reused(harness):
    harness["dispatch"] = existing = uuid4()
    await _sell(SELLER)
    assert harness["update"]["location"] == existing


# Plan 16 WP-B3: the £50 check uses the value the seller is shown, not only the stored column.

@pytest.mark.asyncio
@pytest.mark.parametrize("screen", [
    {"market_value_minor": 6_000, "recommended_retail_minor": None},
    {"market_value_minor": None, "recommended_retail_minor": 5_000},
    {"market_value_minor": None, "recommended_retail_minor": None,
     "catalogue_reference": {"market_value_minor": 30_000, "status": "CONDITION_REFERENCE"}},
], ids=["shown-market-60", "shown-retail-50", "near-mint-guide-300"])
async def test_card_shown_at_50_or_more_is_checked_even_with_no_stored_value(harness, screen):
    harness["detail"].update(market_value_minor=None, recommended_retail_minor=None)
    harness["screen"] = screen
    result = await _sell(SELLER, price=4_900)
    assert result["state"] == "CHECKING"
    assert result["reasons"] == ["Cards worth £50 or more are checked by Drop Rate before they go on sale."]
    assert harness["update"]["status"] == "INSPECTION" and harness["update"]["confirm"] is False
    assert harness["published"] == []
    assert harness["savepoints"] == 1


@pytest.mark.asyncio
async def test_card_with_no_value_known_anywhere_still_goes_live_on_the_sellers_word(harness):
    # Owner decision 29 Nov 2026 (B3 option a): unknown value -> seller's confirmation stands.
    harness["detail"].update(market_value_minor=None, recommended_retail_minor=None)
    harness["screen"] = {"market_value_minor": None, "recommended_retail_minor": None}
    result = await _sell(SELLER, price=4_900)
    assert result["state"] == "LIVE"
    assert harness["update"]["quick_sell"]["identity_basis"] == qs.SELLER_BASIS_UNDER_LIMIT


@pytest.mark.asyncio
async def test_screen_value_under_50_goes_live_and_is_never_written_to_the_card(harness):
    harness["detail"].update(market_value_minor=None)
    harness["screen"] = {"market_value_minor": 4_999, "recommended_retail_minor": None}
    result = await _sell(SELLER, price=4_900)
    assert result["state"] == "LIVE"
    # The sale's UPDATE carries price/condition/location/status only: no value is persisted.
    assert set(harness["update"]) == {"price", "condition", "location", "status", "confirm", "quick_sell", "language"}
    assert harness["detail"]["market_value_minor"] is None


@pytest.mark.asyncio
async def test_value_lookup_failure_sends_a_seller_confirmed_card_to_a_check(harness):
    harness["screen_error"] = asyncpg.exceptions.QueryCanceledError("statement timeout")
    result = await _sell(SELLER, price=4_900)
    assert result["state"] == "CHECKING"
    assert result["reasons"] == ["Drop Rate will check this card's value before it goes on sale."]
    assert harness["update"]["status"] == "INSPECTION" and harness["published"] == []


@pytest.mark.asyncio
async def test_value_lookup_failure_does_not_block_a_card_drop_rate_already_confirmed(harness):
    harness["detail"]["identity_ready"] = True
    harness["screen_error"] = RuntimeError("lookup down")
    result = await _sell(SELLER, price=4_900)
    assert result["state"] == "LIVE"
    assert harness["update"]["quick_sell"]["identity_basis"] == "ALREADY_CONFIRMED"


@pytest.mark.asyncio
async def test_relisting_a_seller_only_card_uses_the_shown_value_too(harness):
    harness["detail"].update(identity_ready=True, market_value_minor=None, recommended_retail_minor=None)
    harness["item"]["source_record"]["quick_sell"] = {"identity_basis": qs.SELLER_BASIS_UNDER_LIMIT}
    harness["screen"] = {"market_value_minor": 7_500, "recommended_retail_minor": None}
    result = await _sell(SELLER, price=1_000)
    assert result["state"] == "CHECKING"
    assert harness["update"]["quick_sell"]["identity_basis"] == qs.SELLER_BASIS_UNDER_LIMIT


@pytest.mark.asyncio
async def test_founder_sale_does_not_look_up_values(harness):
    harness["locations"] = [LOC]
    harness["screen"] = {"market_value_minor": 90_000}
    result = await _sell(FOUNDER, price=4_900)
    assert result["state"] == "LIVE" and harness["value_lookups"] == 0


# --- plan 18 WP-A: "Auto approve all" is the default --------------------------

@pytest.fixture
def auto(harness, monkeypatch):
    monkeypatch.delenv("TCG_SELLER_LISTING_CHECK_ENABLED", raising=False)
    return harness


@pytest.mark.asyncio
async def test_auto_seller_card_worth_50_goes_live_and_records_why(auto):
    result = await _sell(SELLER, price=5_000)
    assert result["state"] == "LIVE"
    assert auto["update"]["status"] == "APPROVED" and auto["update"]["confirm"] is True
    assert auto["update"]["quick_sell"]["identity_basis"] == qs.SELLER_BASIS_AUTO
    assert len(auto["published"]) == 1


@pytest.mark.asyncio
async def test_auto_graded_card_goes_live_with_the_graded_shipping_default(auto):
    auto["detail"].update(grading_company="PSA", grade="9", condition=None)
    result = await _sell(SELLER, price=2_000)
    assert result["state"] == "LIVE"
    assert auto["update"]["quick_sell"]["identity_basis"] == qs.SELLER_BASIS_AUTO
    assert len(auto["profile_inserts"]) == 1


@pytest.mark.asyncio
async def test_auto_card_the_seller_picked_without_a_scan_goes_live(auto):
    auto["item"]["source_record"] = {}
    result = await _sell(SELLER)
    assert result["state"] == "LIVE"
    assert auto["update"]["quick_sell"]["identity_basis"] == qs.SELLER_BASIS_UNDER_LIMIT


@pytest.mark.asyncio
async def test_auto_alternate_art_warning_no_longer_holds_the_card(auto):
    auto["run"]["risk_flags"] = ["ART_TREATMENT_CONFLICT"]
    assert (await _sell(SELLER))["state"] == "LIVE"


@pytest.mark.asyncio
@pytest.mark.parametrize("feedback", [
    {"outcome": "REJECTED_ALL", "selected_catalogue_id": None},
    {"outcome": "CONFIRMED_TOP", "selected_catalogue_id": str(uuid4())},
])
async def test_auto_scan_that_disagrees_with_the_saved_card_still_waits(auto, feedback):
    auto["feedback"] = feedback
    result = await _sell(SELLER)
    assert result["state"] == "CHECKING" and "do not match" in result["reasons"][0]
    assert auto["update"]["status"] == "INSPECTION" and auto["update"]["confirm"] is False
    assert auto["published"] == []
    # It waits where founders can see it: the one-tap marker is always written.
    assert auto["update"]["quick_sell"]["who_posts"] == "SELF"


@pytest.mark.asyncio
async def test_auto_finish_picked_after_the_scan_goes_live(auto):
    # The seller confirmed the scan, then picked Holofoil: the copy moved to
    # the Holofoil entry of the same card, so its catalogue id changed.
    holo = uuid4()
    auto["detail"]["catalogue_id"] = holo
    auto["same_card"] = True
    result = await _sell(SELLER)
    assert result["state"] == "LIVE"
    assert auto["same_card_calls"] == [(CAT, holo)]
    assert auto["update"]["status"] == "APPROVED" and len(auto["published"]) == 1


@pytest.mark.asyncio
async def test_auto_different_card_after_the_scan_still_waits(auto):
    # Another card number or name: the guard still sends it to a founder.
    auto["detail"]["catalogue_id"] = uuid4()
    auto["same_card"] = False
    result = await _sell(SELLER)
    assert result["state"] == "CHECKING" and "do not match" in result["reasons"][0]
    assert len(auto["same_card_calls"]) == 1 and auto["published"] == []


@pytest.mark.asyncio
async def test_auto_same_card_does_not_excuse_a_rejected_scan(auto):
    auto["feedback"] = {"outcome": "REJECTED_ALL", "selected_catalogue_id": str(uuid4())}
    auto["same_card"] = True
    result = await _sell(SELLER)
    assert result["state"] == "CHECKING" and "do not match" in result["reasons"][0]


@pytest.mark.asyncio
async def test_matching_ids_never_ask_the_database(auto):
    assert (await _sell(SELLER))["state"] == "LIVE" and auto["same_card_calls"] == []


@pytest.mark.asyncio
async def test_a_scanner_tile_sale_is_tagged_with_its_scan(auto):
    # Plan 27: the one tap on the scanner tile sells with origin SCAN_SELL; the listing keeps the scan's run id.
    result = await _sell(SELLER, origin="SCAN_SELL")
    assert result["state"] == "LIVE"
    tag = auto["update"]["quick_sell"]
    assert tag["origin"] == "SCAN_SELL" and tag["scan_run_id"] == str(RUN_ID)


@pytest.mark.asyncio
async def test_an_ordinary_sale_carries_no_scan_tag(auto):
    await _sell(SELLER)
    assert "origin" not in auto["update"]["quick_sell"] and "scan_run_id" not in auto["update"]["quick_sell"]


@pytest.mark.asyncio
async def test_auto_value_lookup_failure_does_not_hold_the_card(auto):
    auto["screen_error"] = RuntimeError("values down")
    assert (await _sell(SELLER))["state"] == "LIVE"


@pytest.mark.asyncio
async def test_auto_card_with_no_condition_recorded_sells_as_near_mint(auto):
    auto["detail"]["condition"] = None
    result = await _sell(SELLER)
    assert result["state"] == "LIVE" and auto["update"]["condition"] == "Near Mint"


@pytest.mark.asyncio
async def test_auto_seller_stated_played_condition_is_still_refused(auto):
    with pytest.raises(HTTPException) as error:
        await _sell(SELLER, condition="Lightly Played")
    assert error.value.status_code == 422 and auto["update"] is None


@pytest.mark.asyncio
async def test_auto_founder_with_no_condition_is_not_defaulted(auto):
    auto["detail"]["condition"] = None
    auto["locations"] = [LOC]
    with pytest.raises(HTTPException) as error:
        await _sell(FOUNDER)
    assert error.value.status_code == 422


# --- plan 18 third test: stock picture (F1) and the founder's place (F2) ------

@pytest.mark.asyncio
async def test_stock_picture_is_prepared_before_the_listing_is_published(harness):
    result = await _sell(SELLER)
    assert result["state"] == "LIVE"
    assert harness["picture_calls"] == [{"inventory_id": ITEM, "owner_id": OWNER, "user_id": USER}]


@pytest.mark.asyncio
async def test_missing_stock_picture_is_the_reason_given_not_a_photo_request(harness):
    harness["picture"] = {"state": "NONE", "reason": "There is no stock picture for this exact printing yet."}
    harness["publish_error"] = HTTPException(422, {"message": "not eligible", "missing": ["canonical front image"]})
    result = await _sell(SELLER)
    assert result["state"] == "QUEUED"
    # 14 Dec 2026, "Sell when ready": one plain reason, never a request for photos, never "cannot be listed".
    assert result["reasons"] == ["Waiting for a shop picture. It lists by itself when the picture is ready."]
    assert harness["update"]["status"] == "APPROVED"


@pytest.mark.asyncio
async def test_no_picture_work_when_shopify_listing_is_switched_off_or_card_waits(harness):
    harness["settings"] = _settings(False)
    await _sell(SELLER)
    assert harness["picture_calls"] == []


@pytest.mark.asyncio
async def test_founder_with_several_locations_uses_the_usual_one_without_asking(harness):
    other = uuid4()
    harness["locations"], harness["usual"] = [other, LOC], LOC
    result = await _sell(FOUNDER)
    assert result["state"] == "LIVE" and harness["update"]["location"] == LOC


# --- 3 Dec 2026 video review: Sell must say whether the card is really listed --

@pytest.mark.asyncio
async def test_resold_copy_of_a_shared_listing_goes_back_on_it(harness):
    # Monkey.D.Luffy OP05-119 (3 Dec 2026): the publisher now re-joins the
    # pooled listing itself; Sell no longer stops before publishing.
    harness["publish_result"] = {"status": "PUBLISHED_TO_POOL", "rejoined": True}
    result = await _sell(SELLER)
    assert result["state"] == "LIVE" and result["retrying"] is False
    assert len(harness["published"]) == 1


@pytest.mark.asyncio
async def test_pool_price_mismatch_reason_and_pool_price_are_shown(harness, caplog):
    from app.shopify_pool_rejoin import price_mismatch_reason
    harness["publish_error"] = HTTPException(409, {
        "message": "Copy's Store Price differs from the live pooled price",
        "reason_code": "POOL_PRICE_MISMATCH", "seller_reason": price_mismatch_reason(100),
        "retryable": False, "pool_price_minor": 100, "store_price_minor": 1066})
    with caplog.at_level("WARNING", logger="app.quick_sell"):
        result = await _sell(SELLER)
    assert result["state"] == "QUEUED" and result["retrying"] is False
    assert result["reasons"] == [price_mismatch_reason(100)] and "£1.00" in result["reasons"][0]
    assert result["pool_price_minor"] == 100
    assert any("POOL_PRICE_MISMATCH" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_undone_pool_rejoin_is_retried_with_a_plain_reason(harness):
    from app.shopify_pool_rejoin import SHOPIFY_FAILED_REASON
    harness["publish_error"] = HTTPException(502, {
        "message": "Shopify re-join failed", "reason_code": "POOL_REJOIN_SHOPIFY_FAILED",
        "seller_reason": SHOPIFY_FAILED_REASON, "retryable": True})
    result = await _sell(SELLER)
    assert result["state"] == "QUEUED" and result["retrying"] is True
    assert result["reasons"] == [SHOPIFY_FAILED_REASON]


@pytest.mark.asyncio
async def test_resold_single_copy_with_an_archived_link_is_published_again(harness):
    result = await _sell(SELLER)
    assert result["state"] == "LIVE" and result["retrying"] is False
    assert len(harness["published"]) == 1


@pytest.mark.asyncio
async def test_publisher_refusal_is_logged_with_our_reason(harness, caplog):
    harness["picture"] = {"state": "FAILED", "reason": "The stock picture could not be prepared just now. It will be tried again."}
    harness["publish_error"] = HTTPException(422, {"message": "Inventory is not eligible for Shopify publication",
                                                   "missing": ["canonical front image"]})
    with caplog.at_level("WARNING", logger="app.quick_sell"):
        result = await _sell(SELLER)
    # A picture that failed for now is retried by the background pass.
    assert result["state"] == "QUEUED" and result["retrying"] is True
    message = next(r.getMessage() for r in caplog.records if "QUICK_SELL_NOT_LISTED" in r.getMessage())
    assert "status=422" in message and "canonical front image" in message and "picture=FAILED" in message


@pytest.mark.asyncio
async def test_no_stock_picture_is_not_retried_forever(harness):
    harness["picture"] = {"state": "NONE", "reason": "There is no stock picture for this exact printing yet."}
    harness["publish_error"] = HTTPException(422, {"message": "not eligible", "missing": ["canonical front image"]})
    result = await _sell(SELLER)
    assert result["retrying"] is False


# --- 14 Dec 2026: "Sell when ready" from the collection, the same answer the scan tile's sale gets -------------

NO_PICTURE = {"state": "NONE", "reason": "There is no stock picture for this exact printing yet, so it cannot be listed."}
NOT_ELIGIBLE = {"message": "Inventory is not eligible for Shopify publication", "missing": ["canonical front image"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, "SCAN_SELL"])
async def test_card_with_no_shop_picture_is_put_on_sale_and_waits_for_the_picture(auto, origin):
    auto["picture"] = dict(NO_PICTURE)
    auto["publish_error"] = HTTPException(422, dict(NOT_ELIGIBLE))
    result = await _sell(SELLER, **({"origin": origin} if origin else {}))
    # One behaviour for the collection sheet and the scan tile: the same route, the same answer.
    assert result["state"] == "QUEUED" and result["waiting_for"] == "PICTURE" and result["retrying"] is False
    assert result["reasons"] == [qs.NO_PICTURE_REASON]
    assert "cannot be listed" not in result["reasons"][0] and "photo" not in result["reasons"][0]
    # On sale in Drop Rate: approved and for sale, so the background pass lists it. No founder step.
    assert auto["update"]["status"] == "APPROVED" and auto["update"]["confirm"] is True
    assert auto["item"]["sale_intent"] == "FOR_SALE" and auto["item"]["status"] != "INSPECTION"
    assert auto["published"] == [], "nothing is listed without a stock picture; the scan photo is never used"


@pytest.mark.asyncio
@pytest.mark.parametrize("detail,expected", [
    ({"message": "not eligible", "missing": ["canonical front image", "registered storage location"]},
     ["The shop could not list it yet. Still needed: registered storage location.", qs.ALSO_NO_PICTURE]),
    ({"message": "launch incomplete", "blockers": ["exact storefront-allowed canonical front image",
                                                    "active shipping profile"]},
     ["Drop Rate needs to finish the shipping setup for this kind of card.", qs.ALSO_NO_PICTURE]),
    ({"message": "not eligible", "missing": ["Near Mint condition"], "blockers": ["canonical front image"]},
     ["Drop Rate needs to confirm the card's condition.", qs.ALSO_NO_PICTURE]),
])
async def test_another_blocker_beside_the_picture_is_said_and_never_called_sell_when_ready(auto, detail, expected):
    # Lead review: the seller is never told it lists by itself while something else also stops it.
    auto["picture"] = dict(NO_PICTURE)
    auto["publish_error"] = HTTPException(422, detail)
    result = await _sell(SELLER)
    assert result["state"] == "QUEUED" and "waiting_for" not in result and result["retrying"] is False
    assert result["reasons"] == expected
    assert all("lists by itself" not in reason for reason in result["reasons"])


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["Shopify refused", {"message": "not eligible"}, {"message": "x", "missing": []}])
async def test_a_refusal_with_no_list_of_reasons_is_not_called_sell_when_ready(auto, detail):
    auto["picture"] = dict(NO_PICTURE)
    auto["publish_error"] = HTTPException(422, detail)
    result = await _sell(SELLER)
    assert "waiting_for" not in result and qs.NO_PICTURE_REASON not in result["reasons"]


def test_the_waiting_reason_reads_on_its_own_and_after_not_on_sale_yet():
    # The scan tile prints the reason alone; the sheet puts "Not on sale yet:" in front.
    assert qs.NO_PICTURE_REASON == "Waiting for a shop picture. It lists by itself when the picture is ready."
    assert "goes on sale now" not in qs.NO_PICTURE_REASON and "cannot be listed" not in qs.NO_PICTURE_REASON


@pytest.mark.asyncio
async def test_sell_when_ready_pressed_twice_changes_nothing_the_second_time(auto):
    auto["picture"] = dict(NO_PICTURE)
    auto["publish_error"] = HTTPException(422, dict(NOT_ELIGIBLE))
    assert (await _sell(SELLER))["waiting_for"] == "PICTURE"
    first = dict(auto["update"])
    with pytest.raises(HTTPException) as refused:           # the second press carries the old version
        await _sell(SELLER)
    assert refused.value.status_code == 409 and auto["update"] == first and auto["item"]["version"] == 4


@pytest.mark.asyncio
async def test_sell_when_ready_on_someone_elses_card_is_not_found(auto):
    auto["picture"] = dict(NO_PICTURE)
    with pytest.raises(HTTPException) as refused:
        await qs.sell(uuid4(), qs.SellRequest(version=3, store_price_minor=150), REQUEST, USER_OBJ, SELLER)
    assert refused.value.status_code == 404 and auto["update"] is None and auto["picture_calls"] == []


@pytest.mark.asyncio
async def test_a_slab_with_no_stock_picture_keeps_the_publishers_reason(auto):
    # A slab also needs its own photos: it is never told the picture alone will list it.
    auto["detail"].update(grading_company="PSA", grade="10")
    auto["picture"] = dict(NO_PICTURE)
    auto["publish_error"] = HTTPException(422, dict(NOT_ELIGIBLE))
    result = await _sell(SELLER)
    assert result["state"] == "QUEUED" and "waiting_for" not in result
    assert result["reasons"] == [NO_PICTURE["reason"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["PREPARING", "FAILED", "REJECTED"])
async def test_other_picture_states_are_not_called_sell_when_ready(auto, state):
    auto["picture"] = {"state": state, "reason": "The stock picture reason."}
    auto["publish_error"] = HTTPException(422, dict(NOT_ELIGIBLE))
    result = await _sell(SELLER)
    assert "waiting_for" not in result and result["reasons"] == ["The stock picture reason."]
    assert result["retrying"] is (state in {"PREPARING", "FAILED"})


@pytest.mark.asyncio
async def test_a_card_with_a_picture_is_listed_as_before(auto):
    result = await _sell(SELLER)
    assert result["state"] == "LIVE" and "waiting_for" not in result


@pytest.fixture
def picture_route(monkeypatch):
    state = {"row": {"grading_company": None, "grade": None}, "outlook": "NONE", "outlook_calls": [], "opened": []}

    class Connection:
        async def fetchrow(self, sql, *args):
            assert sql.startswith("select grading_company,grade from tcg.inventory_items where id=$1 and owner_id=$2")
            return state["row"] if args == (ITEM, OWNER) else None

    @asynccontextmanager
    async def connection(*args, **kwargs):
        state["opened"].append(kwargs)
        yield Connection()

    async def outlook(connection, **kwargs):
        state["outlook_calls"].append(kwargs)
        return state["outlook"]

    monkeypatch.setattr(qs, "user_connection", connection)
    monkeypatch.setattr(qs, "stock_picture_outlook", outlook)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("outlook,answer", [("NONE", "NONE"), ("READY", "READY"), ("REJECTED", "UNKNOWN"),
                                            ("SKIPPED", "UNKNOWN")])
async def test_sell_picture_route_answers_read_only_for_the_owners_card(picture_route, outlook, answer):
    picture_route["outlook"] = outlook
    assert await qs.sell_picture(ITEM, REQUEST, USER_OBJ, SELLER) == {"picture": answer}
    assert picture_route["opened"] == [{"readonly_snapshot": True}]
    assert picture_route["outlook_calls"] == [{"inventory_id": ITEM, "owner_id": OWNER}]


@pytest.mark.asyncio
async def test_sell_picture_route_does_not_offer_sell_when_ready_for_a_slab(picture_route):
    picture_route["row"] = {"grading_company": "PSA", "grade": "10"}
    assert await qs.sell_picture(ITEM, REQUEST, USER_OBJ, SELLER) == {"picture": "UNKNOWN"}
    assert picture_route["outlook_calls"] == []


@pytest.mark.asyncio
async def test_sell_picture_route_is_not_found_for_another_owners_card(picture_route):
    with pytest.raises(HTTPException) as refused:
        await qs.sell_picture(uuid4(), REQUEST, USER_OBJ, SELLER)
    assert refused.value.status_code == 404 and picture_route["outlook_calls"] == []


def test_sell_when_ready_needs_no_flag_and_does_not_read_the_scan_tiles_flag():
    import inspect
    source = inspect.getsource(qs)
    assert "TCG_SCAN_SELL_PICTURE_AS_AT_SELL" not in source and "picture_as_at_sell_enabled" not in source
    assert "os.getenv" not in inspect.getsource(qs.sell_picture)


@pytest.mark.asyncio
async def test_busy_or_slow_publication_is_retried(harness):
    harness["publish_error"] = HTTPException(503, {"message": "Shopify publication is already in progress"})
    result = await _sell(SELLER)
    assert result["state"] == "QUEUED" and result["retrying"] is True


# 14 Dec 2026: a card with no language recorded is asked for it on the Sell sheet, not refused.
def _no_language(harness, value=None):
    # Neither the copy nor its catalogue card has a language.
    harness["detail"].update(language=value, catalogue_language=None, game="One Piece")
    return harness


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", ["Unknown", "unknown", "", "  "])
@pytest.mark.parametrize("tapped", [None, "Japanese", "Klingon"])
async def test_catalogue_language_wins_no_question_and_the_tap_cannot_override_it(auto, recorded, tapped):
    # Lead review, 14 Dec: coalesce(i.language, p.language) keeps '' and 'Unknown' from the copy, so a copy marked
    # "Unknown" on an English printing was asked and could be sold as Japanese. The printing's language is used.
    auto["detail"].update(language=recorded, catalogue_language="English", game="One Piece")
    result = await _sell(SELLER, **({"language": tapped} if tapped else {}))
    assert result["state"] == "LIVE"
    assert auto["update"]["language"] == "English", "the catalogue language is written to the copy"
    assert "language_lookups" not in auto, "no chips are worked out: nothing is asked"


@pytest.mark.asyncio
@pytest.mark.parametrize("tapped", [None, "English"])
async def test_unknown_copy_of_a_korean_printing_is_refused_whatever_is_tapped(auto, tapped):
    auto["detail"].update(language="Unknown", catalogue_language="Korean", game="Pokemon")
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER, **({"language": tapped} if tapped else {}))
    assert refused.value.status_code == 409
    assert refused.value.detail == "Korean cards can be kept in your collection but not sold on Drop Rate yet"
    assert auto["update"] is None and auto["published"] == []


@pytest.mark.asyncio
async def test_catalogue_language_alias_is_written_in_its_clean_form(auto):
    auto["detail"].update(language=None, catalogue_language="jp", game="One Piece")
    assert (await _sell(SELLER))["state"] == "LIVE"
    assert auto["update"]["language"] == "Japanese"


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [None, "", "  ", "Unknown"])
async def test_card_with_no_language_is_asked_which_one_and_nothing_is_saved(auto, recorded):
    _no_language(auto, recorded)
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER)
    assert refused.value.status_code == 422
    assert refused.value.detail == {"state": "BLOCKED", "reasons": ["Which language?"], "needs": "language",
                                    "languages": ["English", "Japanese", "Korean"]}
    assert auto["language_lookups"] == [("One Piece",)]
    assert auto["update"] is None and auto["published"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tapped", ["English", "english", "EN"])
async def test_tapped_language_is_saved_with_the_sale_and_the_card_goes_live(auto, tapped):
    _no_language(auto)
    result = await _sell(SELLER, language=tapped)
    assert result["state"] == "LIVE"
    assert auto["update"]["language"] == "English" and auto["update"]["status"] == "APPROVED"
    assert auto["updates"] == 1 and len(auto["published"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tapped", ["Korean", "korean", "KR", " ko "])
async def test_korean_is_answered_plainly_and_never_listed_or_saved(auto, tapped):
    _no_language(auto)
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER, language=tapped)
    assert refused.value.status_code == 409
    assert refused.value.detail == "Korean cards can be kept in your collection but not sold on Drop Rate yet"
    assert auto["update"] is None and auto["published"] == []


@pytest.mark.asyncio
async def test_a_language_that_is_not_one_of_the_choices_is_asked_again(auto):
    _no_language(auto)
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER, language="Klingon")
    assert refused.value.status_code == 422 and refused.value.detail["needs"] == "language"
    assert auto["update"] is None


@pytest.mark.asyncio
async def test_a_recorded_language_is_never_overwritten_from_the_sheet(auto):
    result = await _sell(SELLER, language="Japanese")       # the card is recorded as English
    assert result["state"] == "LIVE"
    assert auto["update"]["language"] is None, "coalesce($11, language) keeps the recorded one"
    assert "language_lookups" not in auto


@pytest.mark.asyncio
async def test_a_recorded_korean_card_is_refused_whatever_language_is_sent(auto):
    auto["item"]["language"] = "Korean"
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER, language="English")
    assert refused.value.status_code == 409 and "Korean" in refused.value.detail
    assert auto["update"] is None


@pytest.mark.asyncio
async def test_game_with_no_languages_held_offers_english_japanese_and_korean(auto):
    _no_language(auto)
    auto["game_languages"] = ["Unknown", "Elvish"]
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER)
    assert refused.value.detail["languages"] == ["English", "Japanese", "Korean"]


@pytest.mark.asyncio
async def test_language_tap_on_someone_elses_card_is_not_found(auto):
    _no_language(auto)
    payload = qs.SellRequest(version=3, store_price_minor=150, language="English")
    with pytest.raises(HTTPException) as refused:
        await qs.sell(uuid4(), payload, REQUEST, USER_OBJ, SELLER)
    assert refused.value.status_code == 404 and auto["update"] is None
    assert "language_lookups" not in auto, "nothing about the card is read for another owner"


@pytest.mark.asyncio
async def test_language_tap_with_a_stale_version_is_refused_before_anything_is_saved(auto):
    _no_language(auto)
    auto["item"]["version"] = 4
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER, language="English")
    assert refused.value.status_code == 409 and auto["update"] is None


@pytest.mark.asyncio
async def test_pressing_the_language_twice_saves_and_lists_once(auto):
    _no_language(auto)
    assert (await _sell(SELLER, language="English"))["state"] == "LIVE"
    auto["detail"]["language"] = "English"                  # what the first press saved
    with pytest.raises(HTTPException) as refused:           # the second press carries the old version
        await _sell(SELLER, language="English")
    assert refused.value.status_code == 409 and refused.value.detail == "This card changed. Refresh and try again."
    assert auto["updates"] == 1 and len(auto["published"]) == 1


@pytest.mark.asyncio
async def test_language_question_comes_before_other_refusals_are_listed_and_keeps_them(auto):
    # A played card with no language: the language is asked first; once given, the condition refusal still stands.
    _no_language(auto)
    with pytest.raises(HTTPException) as refused:
        await _sell(SELLER, language="Japanese", condition="Lightly Played")
    assert refused.value.detail == {"state": "BLOCKED", "reasons": ["Only Near Mint raw cards can be listed right now."]}
    assert auto["update"] is None


def test_the_update_writes_the_language_only_through_coalesce():
    import inspect
    source = inspect.getsource(qs.sell)
    assert "language=coalesce($11,language)" in source
    assert "where id=$1 and owner_id=$2 and version=$3" in source
