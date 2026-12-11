"""Plan 27 (Fable, 11 Dec 2026): "Sell for £X" on the scanner tile, server side (scan_sell.py)."""
from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import inventory_sale_intent, quick_sell, scan_sell
from app.schemas import InventorySaleIntentChange

ROOT = Path(__file__).resolve().parents[1]
CAT = uuid4()


def _product(**changes):
    return {"id": CAT, "product_type": "CARD", "game": "Pokemon", "name": "Pikachu", "set_name": "Base",
            "card_number": "58/102", "variant": "Normal", "language": "English", "printings": 1, **changes}


def _run(**changes):
    return {"id": uuid4(), "top_catalogue_id": CAT, "object_type": "RAW_CARD", "free_live": None,
            "paid_check": None, **changes}


def _decide(product=None, run=None, *, tapped=False, price=420, picture=True):
    return scan_sell.decide(product if product is not None else _product(), run if run is not None else _run(),
                            version_tapped=tapped, price_minor=price, price_label="eBay asking · 4 sellers",
                            picture=picture)


# --- printing-level confidence (Fable addition 1) ---------------------------------------------------------------

def test_a_single_printing_offers_sell_with_the_price_on_the_button():
    answer = _decide()
    assert answer["offer"] == "SELL" and answer["price_minor"] == 420 and answer["missing"] == []
    assert answer["reasons"] == ["SINGLE_PRINTING"] and answer["condition"] == "Near Mint"
    assert answer["grace_seconds"] == 10


def test_several_printings_show_the_version_tiles_first():
    answer = _decide(_product(printings=3))
    assert answer["offer"] == "VERSIONS" and answer["reasons"] == ["PRINTING_NOT_CERTAIN"]
    assert answer["price_minor"] is None


def test_a_tapped_version_tile_offers_sell():
    assert _decide(_product(printings=3), tapped=True)["reasons"] == ["VERSION_TAPPED"]


def test_both_readers_agreeing_on_the_printing_offers_sell():
    run = _run(free_live={"used": True, "branch": "number_picture", "candidate_id": str(CAT)})
    assert _decide(_product(printings=3), run)["reasons"] == ["READERS_AGREE"]
    other = _run(free_live={"used": True, "candidate_id": str(uuid4())})
    assert _decide(_product(printings=3), other)["offer"] == "VERSIONS"
    text = _run(free_live=json.dumps({"used": True, "candidate_id": str(CAT)}))
    assert _decide(_product(printings=3), text)["offer"] == "SELL"


def test_a_paid_check_flag_means_add_and_versions_never_sell():
    for flag in ({"flag": True, "disagreed": ["number"]}, json.dumps({"flag": True})):
        answer = _decide(run=_run(paid_check=flag), tapped=True)
        assert answer["offer"] == "ADD_ONLY" and answer["reasons"] == ["PAID_CHECK_FLAGGED"]
    assert _decide(run=_run(paid_check={"flag": False}))["offer"] == "SELL"


# --- never Sell, as today ----------------------------------------------------------------------------------------

def test_slabs_korean_and_non_cards_are_add_only():
    assert _decide(run=_run(object_type="GRADED_CARD"))["reasons"] == ["GRADED_SLAB"]
    assert _decide(_product(language="Korean"))["reasons"] == ["KOREAN"]
    assert _decide(_product(product_type="SEALED"))["reasons"] == ["NOT_A_CARD"]
    assert scan_sell.decide(None, _run(), version_tapped=False, price_minor=1, price_label=None,
                            picture=True)["reasons"] == ["NOT_FOUND"]


# --- missing facts are asked on the tile, never a founder queue ---------------------------------------------------

def test_missing_price_finish_and_language_are_asked_inline():
    assert _decide(price=None)["missing"] == ["price"] and _decide(price=None)["offer"] == "SELL"
    assert _decide(price=99)["missing"] == ["price"]                           # under £1 is not a price
    unknown = _decide(_product(variant="Unknown"))
    assert unknown["missing"] == ["finish", "price"] and unknown["price_minor"] is None
    assert _decide(_product(language=""))["missing"] == ["language"]


def test_no_stock_picture_still_offers_sell_when_ready():
    answer = _decide(picture=False)
    assert answer["offer"] == "SELL" and answer["picture"] == "NONE"


# --- the switch ---------------------------------------------------------------------------------------------------

def test_off_by_default_and_founders_or_listed_owners_only():
    owner = uuid4()
    off = SimpleNamespace(scan_sell_enabled=False, scan_sell_owner_ids=(str(owner),))
    assert not scan_sell.allowed_owner(off, owner, True)
    on = SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=(str(owner).upper(),))
    assert scan_sell.allowed_owner(on, owner, False) and scan_sell.allowed_owner(on, uuid4(), True)
    assert not scan_sell.allowed_owner(on, uuid4(), False)
    settings_source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert 'scan_sell_enabled=_failsafe_boolean("TCG_SCAN_SELL_ENABLED", False)' in settings_source


def test_the_all_sellers_switch_is_off_by_default_and_needs_the_main_switch():
    seller = uuid4()
    settings_source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert 'scan_sell_all_sellers=_failsafe_boolean("TCG_SCAN_SELL_ALL_SELLERS", False)' in settings_source
    assert "scan_sell_all_sellers: bool = False" in settings_source
    # Off: founders and listed owners only, as before.
    assert not scan_sell.allowed_owner(SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=()), seller, False)
    assert not scan_sell.allowed_owner(SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=(),
                                                       scan_sell_all_sellers=False), seller, False)
    # On, with the main switch: any seller.
    every = SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=(), scan_sell_all_sellers=True)
    assert scan_sell.allowed_owner(every, seller, False) and scan_sell.allowed_owner(every, uuid4(), True)
    # On, but the main switch off: nobody, founders included.
    main_off = SimpleNamespace(scan_sell_enabled=False, scan_sell_owner_ids=(), scan_sell_all_sellers=True)
    assert not scan_sell.allowed_owner(main_off, seller, False) and not scan_sell.allowed_owner(main_off, seller, True)


@pytest.mark.parametrize("changes, reason", [
    ({"run": {"object_type": "GRADED_CARD"}}, "GRADED_SLAB"),
    ({"product": {"language": "Korean"}}, "KOREAN"),
    ({"run": {"paid_check": {"flag": True}}}, "PAID_CHECK_FLAGGED"),
])
def test_every_seller_check_still_applies_when_all_sellers_get_the_tile(changes, reason):
    # Who sees the tile is decided before decide(); decide() takes no account of who the seller is, so a slab, a
    # Korean card or a flagged answer gets no Sell for every seller exactly as for founders.
    assert "owner" not in inspect.signature(scan_sell.decide).parameters
    answer = _decide(product=_product(**changes.get("product", {})), run=_run(**changes.get("run", {})))
    assert answer["offer"] == "ADD_ONLY" and reason in answer["reasons"]


def test_the_tap_still_goes_through_the_ordinary_sell_route_for_every_seller():
    # The tile never lists anything itself: it adds through the scanner intake and sells through /sell, where the
    # listing checks and the one-price rule live; the database's Korean guard stands behind both.
    tile = (ROOT / "backend/app/static/scan-sell.js").read_text(encoding="utf-8")
    assert "/sell" in tile and "shopify" not in tile.casefold()
    ready_source = inspect.getsource(scan_sell.ready)
    assert "allowed_owner(settings, owner_id, is_founder(access))" in ready_source
    assert ready_source.index("allowed_owner(") < ready_source.index("decide(")


# --- the tag: every listing made this way can be traced to its scan (Fable addition 4) ----------------------------

def test_sell_accepts_only_the_scan_sell_origin_and_records_it_with_the_scan():
    assert quick_sell.SellRequest(version=1, store_price_minor=420, origin="SCAN_SELL").origin == "SCAN_SELL"
    with pytest.raises(Exception):
        quick_sell.SellRequest(version=1, store_price_minor=420, origin="ANYTHING")
    source = (ROOT / "backend/app/quick_sell.py").read_text(encoding="utf-8")
    assert 'quick_sell["origin"] = payload.origin' in source
    assert 'quick_sell["scan_run_id"]' in source and 'scan_source.get("recognition_run_id")' in source


def test_the_trail_table_is_owner_scoped_and_founders_read_it():
    sql = (ROOT / "database/migrations/20261209130000_scan_sell_events.sql").read_text(encoding="utf-8")
    assert "create table tcg.scan_sell_events" in sql and "force row level security" in sql
    assert "created_by_user_id=(select tcg.current_user_id())" in sql
    assert "platform_admin_scan_sell_events_reads" in sql and "grant select, insert on tcg.scan_sell_events" in sql
    assert set(scan_sell.EVENTS) == {"OFFERED", "TAPPED", "UNDONE", "LIVE", "STOPPED", "FAILED"}
    report = " ".join(scan_sell.REPORT_SQL.split())
    assert "stopped_within_a_minute" in report and "median_seconds_scan_to_live" in report


def test_the_routes_need_a_signed_in_owner_and_the_report_a_founder():
    paths = {route.path: route for route in scan_sell.router.routes}
    assert {"/api/v1/owner/scan-sell/ready", "/api/v1/owner/scan-sell/events",
            "/api/v1/founder/scan-sell/report"} <= set(paths)
    founder = [d.call.__name__ for d in paths["/api/v1/founder/scan-sell/report"].dependant.dependencies]
    assert "require_platform_admin_request" in founder


# --- Stop selling afterwards withdraws from every channel (Fable addition 3) --------------------------------------

def test_stop_selling_withdraws_from_shopify_ebay_and_whatnot(monkeypatch):
    item_id, owner_id = uuid4(), uuid4()
    calls = []

    class Connection:
        async def fetchrow(self, sql, *args):
            if "returning" in sql:
                return {"id": item_id, "owner_id": owner_id, "inventory_code": "INV-1", "status": "APPROVED",
                        "sale_intent": "PERSONAL_COLLECTION", "version": 4}
            return {"id": item_id, "owner_id": owner_id, "inventory_code": "INV-1", "status": "APPROVED",
                    "sale_intent": "FOR_SALE", "version": 3}

        async def fetchval(self, sql, *args):
            return True

        @asynccontextmanager
        async def transaction(self):
            yield

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def owner(connection):
        return {"id": owner_id}

    async def paused(*args, **kwargs):
        return []

    async def ebay(pool, ids, *, reason):
        calls.append(("EBAY", ids, reason))

    async def whatnot(pool, ids, *, reason):
        calls.append(("WHATNOT", ids, reason))

    async def shopify(pool, ids, **kwargs):
        calls.append(("SHOPIFY", ids, kwargs["reason"]))
        return [{"status": "WITHDRAWN"}]

    monkeypatch.setattr(inventory_sale_intent, "user_connection", connect)
    monkeypatch.setattr(inventory_sale_intent, "_owner", owner)
    monkeypatch.setattr(inventory_sale_intent, "_pause_marketplace_memberships", paused)
    monkeypatch.setattr(inventory_sale_intent, "withdraw_ebay_for_inventory", ebay)
    monkeypatch.setattr(inventory_sale_intent, "withdraw_whatnot_for_inventory", whatnot)
    monkeypatch.setattr(inventory_sale_intent, "withdraw_shopify_for_inventory", shopify)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="stop"))
    result = asyncio.run(inventory_sale_intent.change_inventory_sale_intent(
        item_id, InventorySaleIntentChange(version=3, sale_intent="PERSONAL_COLLECTION"), request,
        SimpleNamespace(user_id=uuid4())))
    assert sorted(channel for channel, _, _ in calls) == ["EBAY", "SHOPIFY", "WHATNOT"]
    assert all(ids == [str(item_id)] and reason == "PERSONAL_COLLECTION" for _, ids, reason in calls)
    assert result["channels"]["ebay"] == "WITHDRAWN" and result["inventory"]["sale_intent"] == "PERSONAL_COLLECTION"


# --- missing finish or language: chips pick the card's own version (same set, number, name) -----------------------

SIBLINGS = [{"id": "normal-en", "variant": "Normal", "language": "English"},
            {"id": "reverse-en", "variant": "Reverse Holofoil", "language": "English"},
            {"id": "normal-jp", "variant": "Normal", "language": "Japanese"},
            {"id": "unknown-en", "variant": "Unknown", "language": "English"},
            {"id": "normal-ko", "variant": "Normal", "language": "Korean"}]


def test_chips_offer_only_known_finishes_and_sellable_languages():
    options = scan_sell.chip_options(_product(variant="Unknown"), SIBLINGS)
    assert options == {"finish": ["Normal", "Reverse Holofoil"], "language": ["English", "Japanese"]}


def test_a_chip_choice_selects_that_versions_own_entry_or_nothing():
    unknown = _product(variant="Unknown", language="English")
    assert scan_sell.chosen_sibling(unknown, SIBLINGS, finish="Reverse Holofoil", language=None)["id"] == "reverse-en"
    assert scan_sell.chosen_sibling(unknown, SIBLINGS, finish="Normal", language="Japanese")["id"] == "normal-jp"
    assert scan_sell.chosen_sibling(unknown, SIBLINGS, finish="Foil", language=None) is None


def test_printings_count_set_and_language_in_catalogue_and_library():
    sql = " ".join(scan_sell.PRODUCT_SQL.split())
    assert "greatest(" in sql and "tcg.reference_cards" in sql and "count(distinct (r.set_id" in sql
    assert "o.variant" not in sql  # finishes of one printing are not versions
