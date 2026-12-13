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


def test_a_printing_only_flag_asks_for_the_version_and_a_tap_then_sells():
    flag = {"flag": True, "disagreed": ["picture_printing"]}
    asked = _decide(_product(printings=2), _run(paid_check=flag))
    assert asked["offer"] == "VERSIONS" and asked["reasons"] == ["PRINTING_FLAGGED"]
    # Even when both readers agree, the doubted printing is the seller's to choose.
    agree = _run(paid_check=json.dumps(flag), free_live={"used": True, "candidate_id": str(CAT)})
    assert _decide(_product(printings=2), agree)["offer"] == "VERSIONS"
    assert _decide(_product(printings=2), _run(paid_check=flag), tapped=True)["offer"] == "SELL"
    # A card that exists in one printing only has nothing to choose.
    assert _decide(_product(printings=1), _run(paid_check=flag))["offer"] == "SELL"
    assert 'answer["likely_catalogue_id"] = (None if "PRINTING_FLAGGED" in answer["reasons"]' in \
        (ROOT / "backend/app/scan_sell.py").read_text(encoding="utf-8")


def test_a_paid_check_flag_means_add_and_versions_never_sell():
    for flag in ({"flag": True, "disagreed": ["number"]}, {"flag": True, "disagreed": ["picture_printing", "number"]},
                 {"flag": True, "disagreed": ["picture_card"]}, json.dumps({"flag": True})):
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


def test_off_says_whether_the_switch_is_off_for_everyone_or_only_for_this_account():
    # SWITCHED_OFF: the tile shows nothing. NOT_FOR_THIS_ACCOUNT: the tile says Sell isn't available here yet.
    import inspect  # noqa: PLC0415
    source = inspect.getsource(scan_sell.ready)
    assert '"NOT_FOR_THIS_ACCOUNT" if getattr(settings, "scan_sell_enabled", False) else "SWITCHED_OFF"' in source
    tile = (ROOT / "backend/app/static/scan-sell.js").read_text(encoding="utf-8")
    assert 'if (reasons.includes("NOT_FOR_THIS_ACCOUNT")) return WHY.NOT_FOR_THIS_ACCOUNT;' in tile


# --- several printings: the Sell button opens them in place, each with its own price (owner's ruling, 11 Dec) -----

def _version(cid, visual=None, price=420):
    return {"catalogue_id": cid, "visual": visual, "price_minor": price}


def test_we_think_its_this_one_only_when_the_picture_clearly_separates_the_printings():
    # The scan behind the owner's report: Royal Blood 0.644 vs the PRB-02 reprint 0.648. Nothing preselected.
    assert scan_sell.likely_version([_version("royal", 0.64453), _version("prb", 0.64844)]) is None
    assert scan_sell.likely_version([_version("a", 0.95), _version("b", 0.80)]) == "a"
    assert scan_sell.likely_version([_version("a", 0.95), _version("b", 0.90)]) is None      # gap under 0.08
    assert scan_sell.likely_version([_version("a", 0.85), _version("b", 0.10)]) is None      # top under 0.90
    assert scan_sell.likely_version([_version("a", 0.95), _version("b", None)]) == "a"      # the other has no match
    assert scan_sell.likely_version([_version("a", 0.99)]) is None                          # one printing: no choice
    assert scan_sell.likely_version([_version("a"), _version("b")]) is None


def test_the_printings_query_is_one_per_set_and_language_never_korean_with_this_scans_picture_match():
    sql = " ".join(scan_sell.VERSIONS_SQL.split())
    assert "distinct on (lower(btrim(coalesce(o.set_name,''))), lower(btrim(coalesce(o.language,''))))" in sql
    assert "lower(btrim(coalesce(o.language,''))) <> 'korean'" in sql
    assert "c.run_id=$2 and c.catalogue_id=o.id" in sql
    assert "nullif(upper(btrim(o.card_number)),'')=upper(btrim(p.card_number))" in sql
    assert scan_sell.version_label({"set_name": "Royal Blood", "language": "English", "variant": "Normal"}) == \
        "Royal Blood · English · Normal"


def test_ready_lists_each_printing_with_its_own_price_for_versions(monkeypatch):
    import inspect  # noqa: PLC0415
    from app import access_control  # noqa: PLC0415
    run_id, owner = uuid4(), uuid4()
    royal, prb = uuid4(), uuid4()
    product = {"id": royal, "product_type": "CARD", "game": "One Piece", "name": "Kyros", "set_name": "Royal Blood",
               "card_number": "OP10-046", "variant": "Normal", "language": "English", "printings": 2}
    rows = [{**product, "visual": 0.64453},
            {**product, "id": prb, "set_name": "PRB-02", "visual": 0.64844}]

    class Connection:
        async def fetchrow(self, sql, *args):
            if "recognition_runs" in sql:
                return {"id": run_id, "top_catalogue_id": royal, "object_type": "RAW_CARD", "free_live": None,
                        "paid_check": None}
            return product

        async def fetch(self, sql, *args):
            if "distinct on" in sql:
                assert args == (royal, run_id)
                return rows
            return [{"id": royal, "variant": "Normal", "language": "English"}]

        async def fetchval(self, sql, *args):
            return True

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def price(connection, row, owner_id):
        return (250, "eBay asking") if row["id"] == royal else (800, "eBay asking")

    monkeypatch.setattr(scan_sell, "user_connection", connect)
    monkeypatch.setattr(scan_sell, "_price", price)
    monkeypatch.setattr(scan_sell, "get_settings", lambda: SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=()))
    monkeypatch.setattr(access_control, "is_founder", lambda access: True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    answer = asyncio.run(scan_sell.ready(scan_sell.ReadyRequest(run_id=run_id, catalogue_id=royal), request,
                                         SimpleNamespace(user_id=uuid4()), {"owner_id": owner}))
    assert answer["offer"] == "VERSIONS" and answer["likely_catalogue_id"] is None
    assert [(v["catalogue_id"], v["label"], v["price_minor"]) for v in answer["versions"]] == [
        (str(royal), "Royal Blood · English · Normal", 250), (str(prb), "PRB-02 · English · Normal", 800)]
    assert inspect.iscoroutinefunction(scan_sell._versions)


def test_a_guide_under_the_one_pound_minimum_is_said_never_prefilled():
    answer = _decide(price=13)
    assert answer["offer"] == "SELL" and answer["price_minor"] is None and "price" in answer["missing"]
    assert answer["guide_minor"] == 13
    assert "guide_minor" not in _decide(price=None) and "guide_minor" not in _decide(price=0)
    assert _decide(price=420).get("guide_minor") is None
    assert scan_sell.under_minimum(99) == 99 and scan_sell.under_minimum(100) is None
    assert scan_sell.under_minimum(True) is None and scan_sell.under_minimum(None) is None


# --- slabs (12 Dec 2026): Sell on a slab scan, verified at Add by its grader's record ---------------------------

def test_a_slab_is_offered_sell_only_with_both_switches_and_asks_its_price(monkeypatch):
    slab = _run(object_type="GRADED_CARD")
    assert _decide(run=slab)["reasons"] == ["GRADED_SLAB"]
    answer = scan_sell.decide(_product(printings=3), slab, version_tapped=False, price_minor=420, price_label="x",
                              picture=False, slabs=True)
    assert answer["offer"] == "SELL" and answer["graded"] is True and answer["reasons"] == ["SLAB_VERIFIED_AT_ADD"]
    assert answer["missing"] == ["price"] and answer["price_minor"] is None   # a raw price never stands for a slab
    korean = scan_sell.decide(_product(language="Korean"), slab, version_tapped=False, price_minor=None,
                              price_label=None, picture=True, slabs=True)
    assert korean["offer"] == "ADD_ONLY" and korean["reasons"] == ["KOREAN"]
    monkeypatch.delenv("TCG_SCAN_SELL_SLABS_ENABLED", raising=False)
    assert scan_sell.slabs_enabled() is False
    monkeypatch.setenv("TCG_SCAN_SELL_SLABS_ENABLED", "true")
    monkeypatch.delenv("TCG_SLAB_CERT_VERIFIES_ENABLED", raising=False)
    assert scan_sell.slabs_enabled() is False                               # option A must be on too
    monkeypatch.setenv("TCG_SLAB_CERT_VERIFIES_ENABLED", "true")
    assert scan_sell.slabs_enabled() is True
    assert "slabs=slabs_enabled()" in (ROOT / "backend/app/scan_sell.py").read_text(encoding="utf-8")


def test_a_library_printing_is_answered_as_the_catalogue_card_it_is_verified_to(monkeypatch):
    """12 Dec 2026 (owner's Garp OP12-056 scan, run 78d9d0ae): every pick on the sheet was a library printing with no
    catalogue id, so no Sell and no reason showed. Bandai OP12-056_p2 (Japanese) is verified to catalogue 9cf9633c."""
    from app import access_control  # noqa: PLC0415
    run_id, owner, garp = uuid4(), uuid4(), uuid4()
    product = {"id": garp, "product_type": "CARD", "game": "One Piece", "name": "モンキー・Ｄ・ガープ",
               "set_name": "OP-17", "card_number": "OP12-056", "variant": "Foil", "language": "Japanese", "printings": 1}
    asked = []

    class Connection:
        async def fetchrow(self, sql, *args):
            if "recognition_runs" in sql:
                return {"id": run_id, "top_catalogue_id": None, "object_type": "CARD", "free_live": None, "paid_check": None}
            assert args == (garp,)
            return product

        async def fetch(self, sql, *args):
            return [{"id": garp, "variant": "Foil", "language": "Japanese"}]

        async def fetchval(self, sql, *args):
            if sql is scan_sell.REFERENCE_CATALOGUE_SQL:
                asked.append(args)
                return garp if args[2] == "OP12-056_p2" else None
            return True

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def price(connection, row, owner_id):
        return None, None                                 # this printing has no price yet: the seller sets it

    monkeypatch.setattr(scan_sell, "user_connection", connect)
    monkeypatch.setattr(scan_sell, "_price", price)
    monkeypatch.setattr(scan_sell, "get_settings", lambda: SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=()))
    monkeypatch.setattr(access_control, "is_founder", lambda access: True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))

    def ask(provider_id):
        ref = scan_sell.ReferenceSelection(provider="Bandai Official", system_code="ONE_PIECE_CARD_GAME",
                                           language="Japanese", provider_id=provider_id)
        return asyncio.run(scan_sell.ready(scan_sell.ReadyRequest(run_id=run_id, reference=ref), request,
                                           SimpleNamespace(user_id=uuid4()), {"owner_id": owner}))
    answer = ask("OP12-056_p2")
    assert answer["offer"] == "SELL" and answer["catalogue_id"] == str(garp) and "price" in answer["missing"]
    assert asked[0] == ("Bandai Official", "ONE_PIECE_CARD_GAME", "OP12-056_p2", "Japanese")
    unmapped = ask("OP11-095_p1")
    assert unmapped["offer"] == "ADD_ONLY" and unmapped["reasons"] == ["NOT_IN_CATALOGUE"] and unmapped["catalogue_id"] is None
    # Read only: the look-up is a select on the verified mappings, nothing is created.
    assert scan_sell.REFERENCE_CATALOGUE_SQL.lstrip().lower().startswith("select")
    assert "match_status='VERIFIED'" in scan_sell.REFERENCE_CATALOGUE_SQL
    with pytest.raises(Exception):
        asyncio.run(scan_sell.ready(scan_sell.ReadyRequest(run_id=run_id), request,
                                    SimpleNamespace(user_id=uuid4()), {"owner_id": owner}))


def test_an_unlinked_library_printing_sells_by_creating_its_card_at_the_tap_only_with_the_flag(monkeypatch):
    """Fable, 12 Dec 2026 (run 78d9d0ae): about a third of scans end on a library printing with no catalogue card.
    With TCG_SCAN_SELL_LIBRARY_ENABLED the Sell check answers it read only (the tap makes the card, as Add does), with
    a duplicate guard; off, it says NOT_IN_CATALOGUE."""
    from app import access_control  # noqa: PLC0415
    run_id, owner, other = uuid4(), uuid4(), uuid4()
    library = {"name": "モンキー・Ｄ・ガープ", "card_number": "OP12-056", "rarity": "SR", "language": "Japanese",
               "set_name": "OP-12", "finish": "Foil", "printings": 1}
    state = {"existing": []}

    class Connection:
        async def fetchrow(self, sql, *args):
            if sql is scan_sell.LIBRARY_SQL:
                return library
            if "recognition_runs" in sql:
                return {"id": run_id, "top_catalogue_id": None, "object_type": "CARD", "free_live": None, "paid_check": None}
            return {"id": other, "product_type": "CARD", "game": "One Piece", "name": "Garp", "set_name": "OP-12",
                    "card_number": "OP12-056", "variant": "Foil", "language": "Japanese", "printings": 1}

        async def fetch(self, sql, *args):
            if sql is scan_sell.EXISTING_SQL:
                return state["existing"]
            return []

        async def fetchval(self, sql, *args):
            return None if sql is scan_sell.REFERENCE_CATALOGUE_SQL else True

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def price(connection, row, owner_id):
        return None, None

    monkeypatch.setattr(scan_sell, "user_connection", connect)
    monkeypatch.setattr(scan_sell, "_price", price)
    monkeypatch.setattr(scan_sell, "get_settings", lambda: SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=()))
    monkeypatch.setattr(access_control, "is_founder", lambda access: True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    ref = scan_sell.ReferenceSelection(provider="Punk Records", system_code="ONE_PIECE_CARD_GAME", language="Japanese",
                                       provider_id="OP12-056")

    def ask():
        return asyncio.run(scan_sell.ready(scan_sell.ReadyRequest(run_id=run_id, reference=ref), request,
                                           SimpleNamespace(user_id=uuid4()), {"owner_id": owner}))
    monkeypatch.delenv("TCG_SCAN_SELL_LIBRARY_ENABLED", raising=False)
    assert ask()["reasons"] == ["NOT_IN_CATALOGUE"], "off by default"
    monkeypatch.setenv("TCG_SCAN_SELL_LIBRARY_ENABLED", "1")
    made = ask()
    assert made["offer"] == "SELL" and made["catalogue_id"] is None and made["creates_catalogue_card"] is True
    assert "price" in made["missing"] and made["no_value_yet"] is True and "finish" not in made["missing"]
    # Duplicate guard: one catalogue card of the same number, language and finish is the card itself.
    state["existing"] = [{"id": other, "variant": "Foil"}]
    same = ask()
    assert same["catalogue_id"] == str(other) and not same.get("creates_catalogue_card")
    # Several, or one of another finish: never a new card beside them.
    for existing in ([{"id": other, "variant": "Foil"}, {"id": uuid4(), "variant": "Foil"}], [{"id": other, "variant": "Normal"}]):
        state["existing"] = existing
        assert ask()["reasons"] == ["CHECK_EXISTING_CARD"]
    for sql in (scan_sell.LIBRARY_SQL, scan_sell.EXISTING_SQL):
        assert sql.lstrip().lower().startswith("select")


def test_the_tile_picture_check_asks_what_sell_will_do_with_the_flag(monkeypatch):
    """12 Dec 2026 (owner's live test, run 116620f7, ST26-005): the tile said "No shop picture" though the card has an
    APPROVED, READY English Foil shop picture: the catalogue row has no language, so the language-exact check failed.
    And 95 of 103 held cards with no shop picture have the one verified library picture Sell makes the stock picture
    from. With TCG_SCAN_SELL_PICTURE_AS_AT_SELL the tile asks the same question as Sell."""
    from app import stock_listing_image

    class Connection:
        def __init__(self, shop_any=False, shop_lang=False):
            self.shop_any, self.shop_lang, self.asked = shop_any, shop_lang, []

        async def fetchval(self, sql, *args):
            self.asked.append(sql)
            if sql is scan_sell.PICTURE_ANY_LANGUAGE_SQL:
                return self.shop_any
            if sql is scan_sell.PICTURE_SQL:
                return self.shop_lang
            raise AssertionError(sql)

    luffy = {"id": "fcb3016e", "language": None, "variant": "Foil"}
    # No catalogue language and no chip yet: the shop picture in any language of that finish counts.
    c = Connection(shop_any=True)
    assert asyncio.run(scan_sell.picture_at_sell(c, luffy, None)) is True
    assert c.asked == [scan_sell.PICTURE_ANY_LANGUAGE_SQL]
    # A chip language: checked in that language.
    c = Connection(shop_lang=True)
    assert asyncio.run(scan_sell.picture_at_sell(c, luffy, "English")) is True and c.asked == [scan_sell.PICTURE_SQL]

    # No shop picture: the one verified library picture Sell would use counts (the same function as Sell).
    async def one_reference(connection, item):
        assert item["catalogue_id"] == "masquerain" and item["language"] == "English"
        return "https://assets.tcgdex.net/en/me/me06/003/high.webp"
    monkeypatch.setattr(stock_listing_image, "_reference_url", one_reference)
    masquerain = {"id": "masquerain", "language": "English", "variant": "Unknown"}
    assert asyncio.run(scan_sell.picture_at_sell(Connection(), masquerain, None)) is True

    async def none(connection, item):
        return None
    monkeypatch.setattr(stock_listing_image, "_reference_url", none)
    assert asyncio.run(scan_sell.picture_at_sell(Connection(), masquerain, None)) is False

    async def broken(connection, item):
        raise RuntimeError("down")
    monkeypatch.setattr(stock_listing_image, "_reference_url", broken)
    assert asyncio.run(scan_sell.picture_at_sell(Connection(), masquerain, None)) is False, "never raises"
    monkeypatch.delenv("TCG_SCAN_SELL_PICTURE_AS_AT_SELL", raising=False)
    assert scan_sell.picture_as_at_sell_enabled() is False, "off by default"


def test_a_catalogue_card_with_no_language_takes_the_scans_language(monkeypatch):
    """13 Dec 2026 (owner's live test, run eca684f6, ST26-005): the catalogue row has no language, the tile asked
    "Which language?" with no choices, and Sell could never be tapped. The copy is saved in the scan candidate's
    language, so that is the card's language for the Sell check; Korean still blocks."""
    from app import access_control  # noqa: PLC0415
    run_id, owner, luffy = uuid4(), uuid4(), uuid4()
    product = {"id": luffy, "product_type": "CARD", "game": "One Piece", "name": "Monkey.D.Luffy (ST26-005)",
               "set_name": "Starter Deck 26", "card_number": "ST26-005", "variant": "Foil", "language": None,
               "printings": 1}
    hint = {"value": "English"}

    class Connection:
        async def fetchrow(self, sql, *args):
            if "recognition_runs" in sql:
                return {"id": run_id, "top_catalogue_id": luffy, "object_type": "CARD", "free_live": None, "paid_check": None}
            return product

        async def fetch(self, sql, *args):
            return [{"id": luffy, "variant": "Foil", "language": None}]

        async def fetchval(self, sql, *args):
            if sql is scan_sell.LANGUAGE_HINT_SQL:
                assert args == (run_id, owner, luffy)
                return hint["value"]
            return True

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def price(connection, row, owner_id):
        assert row["language"] == hint["value"]
        return None, None

    monkeypatch.setattr(scan_sell, "user_connection", connect)
    monkeypatch.setattr(scan_sell, "_price", price)
    monkeypatch.setattr(scan_sell, "get_settings", lambda: SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=()))
    monkeypatch.setattr(access_control, "is_founder", lambda access: True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))

    def ask():
        return asyncio.run(scan_sell.ready(scan_sell.ReadyRequest(run_id=run_id, catalogue_id=luffy), request,
                                           SimpleNamespace(user_id=uuid4()), {"owner_id": owner}))
    answer = ask()
    assert answer["offer"] == "SELL" and answer["missing"] == ["price"], answer
    hint["value"] = "Korean"
    assert ask()["reasons"] == ["KOREAN"]
