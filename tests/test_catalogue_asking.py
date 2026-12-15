"""Football card asking prices (15 Dec 2026): collector, strict matcher, storage, display."""
import asyncio
import json
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import catalogue_asking as ca
from app import inventory_reference_values as irv
from app import reference_asking_schedule as schedule
from app import no_cardmarket_asking as nocm
from app.ebay_budget import NO_CARDMARKET
from app.ebay_official_client import EbayApiError

NOW = datetime(2026, 12, 15, 9, 20, tzinfo=timezone.utc)
CAT_ID = "11111111-1111-1111-1111-111111111111"


def attributes(**changes):
    card = {"team": "Arsenal", "sport": "Football", "league": "Premier League", "season": "2025/26",
            "parallel": "Base", "set_name": "Premier League 2025/26", "print_run": None, "card_number": "12",
            "system_code": "SPORTS_CARDS", "manufacturer": "Topps", "release_year": 2025,
            "subject_name": "Bukayo Saka"}
    card.update(changes)
    return {"sports_card": card}


def card(**changes):
    value, reason = ca.card_identity(attributes(**changes))
    assert reason is None, reason
    return value


def listing(title, seller, price="6.00", **aspects):
    return {"itemId": f"v1|{abs(hash((title, seller, price))) % 10**11 + 10**11}|0", "title": title,
            "price": {"value": price, "currency": "GBP"}, "buyingOptions": ["FIXED_PRICE"],
            "itemLocation": {"country": "GB"}, "seller": {"username": seller},
            "shippingOptions": [{"shippingCost": {"value": "1.00", "currency": "GBP"}}],
            "condition": "Ungraded", "conditionId": "4000",
            "localizedAspects": [{"name": name.replace("_", " ").title(), "value": value}
                                 for name, value in {"card_condition": "Near Mint or Better", **aspects}.items()]}


BASE_TITLE = "Topps Premier League 2025/26 Bukayo Saka #12 Arsenal"


def estimate(rows, value=None):
    return ca.estimate_catalogue_asking_price(value or card(), rows, observed_at=NOW, now=NOW)


# --- settings ---------------------------------------------------------------------------------------

def test_own_setting_defaults_off_and_needs_the_feed_too():
    from app import settings as settings_module
    assert {f.name: f.default for f in fields(settings_module.Settings)}["asking_sports_cards_enabled"] is False
    source = Path(settings_module.__file__).read_text(encoding="utf-8")
    assert 'asking_sports_cards_enabled=_failsafe_boolean("TCG_ASKING_SPORTS_CARDS_ENABLED", False)' in source
    assert ca.enabled(SimpleNamespace(asking_sports_cards_enabled=True)) is False
    assert ca.enabled(SimpleNamespace(asking_no_cardmarket_feed_enabled=True)) is False
    assert ca.enabled(SimpleNamespace(asking_no_cardmarket_feed_enabled=True, asking_sports_cards_enabled="true")) is False
    assert ca.enabled(SimpleNamespace(asking_no_cardmarket_feed_enabled=True, asking_sports_cards_enabled=True))


# --- identity ---------------------------------------------------------------------------------------

def test_identity_and_query_come_from_the_profile():
    value = card()
    assert value["query"] == "Topps Premier League 2025/26 Bukayo Saka 12"
    assert value["subject_name"] == "Bukayo Saka" and value["season"] == "2025/26"
    assert ca.card_identity(json.dumps(attributes()))[1] is None


@pytest.mark.parametrize("change,reason", [
    ({"subject_name": None}, "IDENTITY_TOO_THIN:subject_name"),
    ({"parallel": None}, "IDENTITY_TOO_THIN:parallel"),
    ({"season": None, "release_year": None}, "IDENTITY_TOO_THIN:season"),
    ({"sport": "Basketball"}, "SPORT_NOT_ALLOWED"),
])
def test_thin_identity_is_refused(change, reason):
    assert ca.card_identity(attributes(**change)) == (None, reason)


def test_only_football_even_when_another_sport_is_allowed(monkeypatch):
    monkeypatch.setenv("TCG_ALLOWED_SPORTS", "Football,Baseball")
    assert ca.card_identity(attributes(sport="Baseball")) == (None, "SPORT_NOT_ALLOWED")
    assert ca.card_identity(attributes(sport="Soccer"))[1] is None
    assert ca.card_identity("not json") == (None, "INVALID_PROFILE")


# --- matching and the estimate ----------------------------------------------------------------------

def test_happy_path_three_sellers_price_the_base_card():
    rows = [listing(BASE_TITLE, f"s{n}", price=p) for n, p in enumerate(("5.00", "6.00", "6.50"))]
    result = estimate(rows)
    assert result["status"] == "READY" and result["seller_count"] == 3
    assert result["selected_finish"] == "Normal" and result["estimate_minor"] == 700  # delivered median
    assert result["comparables"][0]["match_proof"]["parallel"] == "Base"


def test_season_written_other_ways_and_number_in_the_specific():
    rows = [listing("Topps Premier League 25/26 Bukayo Saka Arsenal", "a", Card_Number="12"),
            listing("Bukayo Saka Topps Premier League 2025-26 No. 12", "b"),
            listing("Topps Premier League 2025-2026 Bukayo Saka #012 Base", "c")]
    assert estimate(rows)["status"] == "READY"


@pytest.mark.parametrize("title,reason", [
    ("Topps Premier League 2025/26 Bukayo Saka #12 Gold /50", "PARALLEL_MISMATCH"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 Blue Refractor", "PARALLEL_MISMATCH"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 23/99", "PRINT_RUN_MISMATCH"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 Auto", "PARALLEL_MISMATCH"),
    ("Topps Premier League 2025/26 Bukayo Saka #14 Arsenal", "CARD_NUMBER_MISMATCH"),
    ("Topps Premier League 2024/25 Bukayo Saka #12 Arsenal", "SEASON_MISMATCH"),
    ("Topps Premier League Bukayo Saka #12 Arsenal", "SEASON_MISMATCH"),
    ("Topps Premier League 2025/26 Declan Rice #12 Arsenal", "PLAYER_MISMATCH"),
    ("Topps Champions League 2025/26 Bukayo Saka #12", "SET_MISMATCH"),
    ("Panini Premier League 2025/26 Bukayo Saka #12", "MANUFACTURER_MISMATCH"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 PSA 10", "GRADED_OR_SLAB"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 x3 lot", "MULTI_ITEM_OR_NON_PHYSICAL"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 reprint", "MULTI_ITEM_OR_NOT_THE_CARD"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 digital", "MULTI_ITEM_OR_NON_PHYSICAL"),
    ("Topps Premier League 2025/26 Bukayo Saka #12 sticker", "MULTI_ITEM_OR_NOT_THE_CARD"),
])
def test_a_base_card_refuses_anything_that_is_not_exactly_it(title, reason):
    got = ca.match_sports_listing(listing(title, "s"), card())
    assert got == reason or (reason == "MULTI_ITEM_OR_NON_PHYSICAL" and got == "MULTI_ITEM_OR_NOT_THE_CARD")


def test_a_parallel_never_takes_the_base_price_and_needs_its_own_print_run():
    gold = card(parallel="Gold Refractor", print_run=50, set_name="Topps Chrome UEFA", season="2024/25")
    good = "Topps Chrome UEFA 2024/25 Bukayo Saka #12 Gold Refractor /50"
    assert ca.match_sports_listing(listing(good, "s"), gold) is None
    assert ca.match_sports_listing(listing(good.replace("/50", "12/50"), "s"), gold) is None
    assert ca.match_sports_listing(listing("Topps Chrome UEFA 2024/25 Bukayo Saka #12", "s"), gold) == \
        "PARALLEL_MISMATCH"  # the base card
    assert ca.match_sports_listing(listing(good.replace("/50", "/99"), "s"), gold) == "PRINT_RUN_MISMATCH"
    assert ca.match_sports_listing(listing(good.replace(" /50", ""), "s"), gold) == "PRINT_RUN_MISMATCH"
    assert ca.match_sports_listing(listing(good.replace("Gold", "Gold Wave"), "s"), gold) == "PARALLEL_MISMATCH"
    rows = [listing(good, f"s{n}") for n in range(3)]
    assert estimate(rows, gold)["selected_finish"] == "Parallel"
    # The base card's estimate never takes the gold listings.
    base = card(set_name="Topps Chrome UEFA", season="2024/25")
    assert estimate(rows, base)["rejection_counts"] == {"PARALLEL_MISMATCH": 3}


def test_summary_check_refuses_only_conflicts():
    bare = listing("Bukayo Saka Topps Premier League card", "s")
    assert ca.match_sports_listing(bare, card(), strict=False) is None
    assert ca.match_sports_listing(bare, card()) == "CARD_NUMBER_MISMATCH"
    assert ca.match_sports_listing(listing("Bukayo Saka Gold /50", "s"), card(), strict=False) == "PARALLEL_MISMATCH"


def test_fewer_than_three_sellers_is_not_a_price():
    rows = [listing(BASE_TITLE, "same", price=p) for p in ("5.00", "5.50", "6.00")]
    rows.append(listing(BASE_TITLE, "other"))
    result = estimate(rows)
    assert result["status"] == "INSUFFICIENT_COMPARABLES" and result["seller_count"] == 2


def test_not_near_mint_and_non_uk_are_refused():
    worn = listing(BASE_TITLE, "a", Card_Condition="Excellent")
    abroad = dict(listing(BASE_TITLE, "b"), itemLocation={"country": "US"})
    result = estimate([worn, abroad])
    assert result["rejection_counts"] == {"CONDITION_OUTSIDE_NM_MINT": 1, "NON_GB_OR_UNKNOWN_LOCATION": 1}


# --- the collector ----------------------------------------------------------------------------------

class FakeConnection:
    def __init__(self, db):
        self.db = db

    def transaction(self, **_):
        db = self.db

        class Tx:
            async def __aenter__(self):
                db["tx"] += 1
                return self

            async def __aexit__(self, *exc):
                return False
        return Tx()

    async def execute(self, sql, *args):
        if "insert into tcg.reference_asking_runs" in sql:
            self.db["runs"][args[0]] = {"status": "RUNNING", "requests": 0, "report": json.loads(args[2])}
        elif "update tcg.reference_asking_runs" in sql:
            self.db["runs"][args[0]].update(status=args[1], report=json.loads(args[2]))
        return "OK"

    async def fetchval(self, sql, *args):
        if "pg_try_advisory_lock" in sql:
            return self.db.get("lock_free", True)
        if "pg_advisory_unlock" in sql:
            self.db["unlocked"] = True
            return True
        if "reserve_reference_asking_request" in sql:
            run = self.db["runs"][args[0]]
            if self.db["used"] >= self.db["ceiling"]:
                raise RuntimeError("REFERENCE_ASKING_DAILY_BUDGET")
            run["requests"] += 1
            self.db["used"] += 1
            return run["requests"]
        if "insert into tcg.catalogue_asking_history" in sql:
            snapshot = uuid4()
            self.db["history"].append({"snapshot_id": snapshot, "catalogue_id": str(args[2]),
                                       "estimate_minor": args[5], "seller_count": args[8],
                                       "identity": json.loads(args[4]), "evidence": json.loads(args[13])})
            return snapshot
        if "insert into tcg.catalogue_asking_prices" in sql:
            row = next(h for h in self.db["history"] if h["snapshot_id"] == args[0])
            self.db["prices"][row["catalogue_id"]] = row
            return args[0]
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        raise AssertionError(sql)


class FakePool:
    def __init__(self, **state):
        self.db = {"runs": {}, "history": [], "prices": {}, "used": 0, "ceiling": 10_000, "tx": 0, **state}

    def acquire(self):
        pool = self

        class Acquire:
            async def __aenter__(self):
                return FakeConnection(pool.db)

            async def __aexit__(self, *exc):
                return False
        return Acquire()


class FakeClient:
    def __init__(self, summaries, *, fail=False):
        self.summaries, self.fail, self.calls = summaries, fail, []

    async def search_items(self, **kwargs):
        self.calls.append(("search", kwargs["query"]))
        if self.fail:
            raise EbayApiError("eBay unavailable", status_code=503)
        return {"itemSummaries": self.summaries}

    async def get_item(self, item_id):
        self.calls.append(("item", item_id))
        return next(row for row in self.summaries if row["itemId"] == item_id)


@pytest.fixture(autouse=True)
def no_capacity_or_admin_checks(monkeypatch):
    async def ok(connection):
        return SimpleNamespace(refresh_allowed=True, reason=None)

    async def admin(connection):
        return None
    monkeypatch.setattr(ca, "check_database_capacity", ok)
    monkeypatch.setattr(ca, "require_platform_admin", admin)


def run_pass(pool, client, *, max_calls=50, targets=None):
    targets = targets if targets is not None else [{"catalogue_id": CAT_ID, "card": card()}]
    return asyncio.run(ca.catalogue_asking_pass(pool, uuid4(), client, targets, max_calls=max_calls,
                                                postcode="SW1A 1AA", clock=lambda: NOW))


def test_pass_prices_and_stores_history_then_cache_with_evidence():
    pool = FakePool()
    client = FakeClient([listing(BASE_TITLE, f"s{n}", price=p) for n, p in enumerate(("5.00", "6.00", "6.50"))])
    report = run_pass(pool, client)
    assert report["status"] == "COMPLETE" and report["priced"] == 1 and report["requests"] == 4
    stored = pool.db["prices"][CAT_ID]
    assert stored["estimate_minor"] == 700 and stored["seller_count"] == 3
    assert stored["identity"]["query"] == "Topps Premier League 2025/26 Bukayo Saka 12"
    evidence = stored["evidence"]
    assert evidence["source"] == "EBAY_OFFICIAL_BROWSE" and evidence["physical_valuation_eligible"] is False
    assert evidence["shipping_context"] == "CONFIGURED_SHOP_POSTCODE_BENCHMARK" and len(evidence["comparables"]) == 3
    run = next(iter(pool.db["runs"].values()))
    assert run["requests"] == 4 and run["status"] == "COMPLETE"
    assert run["report"]["catalogue_ids"] == [CAT_ID] and run["report"]["job"] == ca.JOB
    assert pool.db["unlocked"]


def test_budget_is_respected_and_each_call_is_reserved_first():
    pool = FakePool()
    client = FakeClient([listing(BASE_TITLE, f"s{n}") for n in range(6)])
    report = run_pass(pool, client, max_calls=2)
    assert len(client.calls) == 2 == report["requests"] == pool.db["used"]
    assert pool.db["prices"] == {}


def test_the_shared_daily_ceiling_refusal_stops_before_any_call():
    pool = FakePool(ceiling=0)
    client = FakeClient([listing(BASE_TITLE, f"s{n}") for n in range(3)])
    report = run_pass(pool, client)
    assert report["status"] == "STOPPED" and report["stop_reason"] == "LEDGER_RESERVATION_REFUSED"
    assert client.calls == [] and pool.db["prices"] == {}


def test_ebay_failure_stops_with_a_receipt_and_stores_nothing():
    pool = FakePool()
    report = run_pass(pool, FakeClient([], fail=True))
    assert report["status"] == "STOPPED" and report["stop_reason"] == "EBAY_PROVIDER_ERROR"
    assert report["provider_status"] == 503 and pool.db["prices"] == {} and pool.db["history"] == []
    assert next(iter(pool.db["runs"].values()))["status"] == "STOPPED" and pool.db["unlocked"]


def test_no_detail_call_when_three_sellers_cannot_be_reached():
    pool = FakePool()
    client = FakeClient([listing(BASE_TITLE, "a"), listing(BASE_TITLE, "b"),
                         listing("Topps Premier League 2025/26 Bukayo Saka #12 Gold /50", "c")])
    report = run_pass(pool, client)
    assert [kind for kind, _ in client.calls] == ["search"] and report["requests"] == 1
    assert report["outcomes"] == {"INSUFFICIENT_COMPARABLES": 1}


def test_collector_already_running_skips_without_calls():
    pool = FakePool(lock_free=False)
    client = FakeClient([listing(BASE_TITLE, "a")])
    assert run_pass(pool, client)["stop_reason"] == "ASKING_COLLECTOR_RUNNING" and client.calls == []


# --- selection and idempotency ----------------------------------------------------------------------

class SelectionConnection:
    def __init__(self, stock, busy=()):
        self.stock, self.busy, self.args = stock, list(busy), []

    async def fetch(self, sql, *args, timeout=None):
        if sql is ca.STOCK_SQL:
            return self.stock
        assert sql is ca.BUSY_SQL
        self.args.append(args)
        return [{"catalogue_id": value} for value in self.busy]


def test_held_targets_skip_busy_cards_and_count_refusals():
    stock = [{"catalogue_id": CAT_ID, "attributes": json.dumps(attributes())},
             {"catalogue_id": "b", "attributes": attributes(card_number="")},
             {"catalogue_id": "c", "attributes": attributes(sport="Basketball")}]
    ready, refused = asyncio.run(ca.held_targets(SelectionConnection(stock), NOW))
    assert [row["catalogue_id"] for row in ready] == [CAT_ID]
    assert refused == {"IDENTITY_TOO_THIN": 1, "SPORT_NOT_ALLOWED": 1}
    connection = SelectionConnection(stock, busy=[CAT_ID])
    again, _ = asyncio.run(ca.held_targets(connection, NOW))
    assert again == [] and connection.args == [(NOW - timedelta(days=3), ca.JOB)]


def test_selection_sql_reads_raw_held_sports_cards_and_the_busy_ledger():
    sql = " ".join(ca.STOCK_SQL.split())
    assert "pr.system_code='SPORTS_CARDS'" in sql and "i.grading_company is null" in sql
    assert "i.status in ('APPROVED','DRAFT')" in sql
    busy = " ".join(ca.BUSY_SQL.split())
    assert "tcg.catalogue_asking_prices where expires_at>now()" in busy and "report->>'job'=$2" in busy


class ScheduleConnection:
    def __init__(self, naruto_pool, sports_ready):
        self.naruto_pool, self.sports_ready, self.queries = naruto_pool, sports_ready, []

    async def execute(self, sql, *args):
        pass

    async def fetch(self, sql, *args, timeout=None):
        if sql is nocm.NARUTO_POOL_SQL:
            return self.naruto_pool
        if sql is ca.STOCK_SQL:
            self.queries.append("sports_stock")
            return [{"catalogue_id": f"c{n}", "attributes": attributes()} for n in range(self.sports_ready)]
        if sql is ca.BUSY_SQL:
            return []
        if sql is schedule.VALID_SQL:
            wanted = {tuple(item[k] for k in schedule.KEYS) for item in json.loads(args[0])}
            return [row for row in self.naruto_pool if schedule._key(row) in wanted]
        return []


def naruto(n):
    return {"provider": "Naruto Card Game Archive", "system_code": "NARUTO_KAYOU", "language": "Unknown",
            "provider_id": f"card-{n:04d}", "guide_minor": 0}


def test_held_football_cards_take_the_claims_first_slots_ahead_of_naruto():
    for cache in (schedule._pool_cache, nocm._pool_cache):
        cache.update(read_at=None, rows=None)
    connection = ScheduleConnection([naruto(n) for n in range(1, 40)], sports_ready=1)
    targets, _, plan = asyncio.run(schedule.choose_targets(connection, NOW, no_cardmarket=True, sports=True))
    claim = plan["slots"][NO_CARDMARKET]
    naruto_targets = [key for key in targets if key[1] == "NARUTO_KAYOU"]
    assert [t["catalogue_id"] for t in plan["catalogue_targets"]] == ["c0"]
    assert len(naruto_targets) == claim - 1  # the claim's share is unchanged, the football card goes first
    assert plan["sports_cards"] == {"held_ready": 1, "asking": 1, "refused": {}}
    for cache in (schedule._pool_cache, nocm._pool_cache):
        cache.update(read_at=None, rows=None)
    off = ScheduleConnection([naruto(n) for n in range(1, 40)], sports_ready=1)
    _, _, plan = asyncio.run(schedule.choose_targets(off, NOW, no_cardmarket=True, sports=False))
    assert "sports_stock" not in off.queries and "catalogue_targets" not in plan


# --- display ----------------------------------------------------------------------------------------

class DisplayConnection:
    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    async def fetch(self, sql, *args):
        assert sql is ca.DISPLAY_SQL
        self.calls += 1
        return self.rows


def stock_item(**changes):
    item = {"catalogue_id": CAT_ID, "product_type": "CARD", "game": "Sports Cards", "condition": "Near Mint",
            "grading_company": None, "grade": None, "seal_status": None, "market_value_minor": None,
            "reference_value": {"status": "UNAVAILABLE"}}
    item.update(changes)
    return item


def price_row(**changes):
    row = {"catalogue_id": CAT_ID, "estimate_minor": 700, "seller_count": 3, "observed_at": NOW,
           "expires_at": NOW + timedelta(days=3), "finish": "Normal"}
    row.update(changes)
    return row


def test_display_feeds_market_value_labelled_asking_not_sold(monkeypatch):
    monkeypatch.delenv("TCG_ONE_MARKET_PRICE", raising=False)
    items = [stock_item()]
    asyncio.run(irv.add_catalogue_asking_values(DisplayConnection([price_row()]), items, now=NOW))
    item = items[0]
    assert item["market_value_minor"] == 700 and item["pricing_method"] == irv.ASKING
    assert item["reference_value"]["label"] == irv.ASKING_LABEL
    assert "Not a sale price" in item["reference_value"]["reason"]
    monkeypatch.setenv("TCG_ONE_MARKET_PRICE", "true")
    items = [stock_item()]
    asyncio.run(irv.add_catalogue_asking_values(DisplayConnection([price_row()]), items, now=NOW))
    assert items[0]["reference_value"]["label"] == "eBay asking · 3 sellers"


def test_display_never_shows_under_three_sellers_expired_or_for_graded_copies():
    for row in (price_row(seller_count=2), price_row(expires_at=NOW - timedelta(minutes=1))):
        items = [stock_item()]
        asyncio.run(irv.add_catalogue_asking_values(DisplayConnection([row]), items, now=NOW))
        assert items[0]["market_value_minor"] is None
    graded = [stock_item(grading_company="PSA", grade="10", condition=None)]
    connection = DisplayConnection([price_row()])
    asyncio.run(irv.add_catalogue_asking_values(connection, graded, now=NOW))
    assert graded[0]["market_value_minor"] is None and connection.calls == 0
    pokemon = [stock_item(game="Pokemon")]
    connection = DisplayConnection([price_row()])
    asyncio.run(irv.add_catalogue_asking_values(connection, pokemon, now=NOW))
    assert connection.calls == 0
