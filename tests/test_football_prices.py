"""Football card prices from matched UK eBay listings (football_prices.py, 20 Dec 2026).

CLAUDE.md section 13: happy path, fewer than three sellers, same seller twice, outlier, parallel
and base kept apart, print-run mismatch, expired and graded observations, invalid data, duplicate
and concurrent runs, partial failure keeping previous prices, switch off = no change, bare figure
on screens, value order, and never a total / settlement / prefill input.
"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app import football_prices as fp

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 20, 13, 0, tzinfo=timezone.utc)
CARD = "sportscardchecklist:1234"


def seller(n: int) -> str:
    return f"{n:064x}"


def obs(n, price, *, card=CARD, parallel=None, run=None, seller_n=None, ship=0, hours=1, item=None,
        condition="Ungraded", title="2024-25 Topps Chrome UCC Lamine Yamal #1", **extra):
    return {"provider_card_id": card, "checklist_id": int(card.split(":")[1]), "parallel": parallel,
            "print_run": run, "grade_company": None, "grade": None, "item_id": item or f"item-{card}-{parallel}-{n}",
            "seller_hash": seller(seller_n if seller_n is not None else n), "title": title,
            "condition": condition, "price_gbp_minor": price, "shipping_gbp_minor": ship,
            "observed_at": NOW - timedelta(hours=hours), **extra}


def priced(rows):
    return {(r["provider_card_id"], r["parallel"], r["print_run"]): r for r in fp.price_printings(rows, now=NOW)[0]}


# --- the rule ---------------------------------------------------------------------------------------

def test_three_sellers_give_the_middle_delivered_price_with_basis_and_expiry():
    rows, report = fp.price_printings([obs(1, 900, ship=100), obs(2, 1000), obs(3, 1100)], now=NOW)
    assert len(rows) == 1
    row = rows[0]
    assert row["price_gbp_minor"] == 1000 and row["seller_count"] == 3
    assert (row["observed_low_minor"], row["observed_high_minor"]) == (1000, 1100)
    assert row["parallel"] is None and row["print_run"] is None and row["basis"] == fp.BASIS
    assert row["reference_key"] == fp.reference_key(CARD) and re.fullmatch(r"x:[0-9a-f]{64}", row["reference_key"])
    assert row["expires_at"] == (NOW - timedelta(hours=1) + fp.WINDOW).isoformat()
    assert report["printings_priced"] == 1 and report["cards_priced"] == 1 and report["row_printings_priced"] == 1


def test_fewer_than_three_sellers_is_no_price():
    assert fp.price_printings([obs(1, 900), obs(2, 1000)], now=NOW)[0] == []


def test_same_seller_twice_counts_once():
    rows = [obs(1, 900), obs(2, 1000, seller_n=1), obs(3, 1100)]
    assert fp.price_printings(rows, now=NOW)[0] == []          # only two sellers
    rows.append(obs(4, 1050))
    assert priced(rows)[(CARD, None, None)]["seller_count"] == 3


def test_one_outlier_does_not_move_the_price():
    rows = [obs(n, 4000) for n in range(1, 10)] + [obs(10, 20000)]
    row = priced(rows)[(CARD, None, None)]
    assert row["price_gbp_minor"] == 4000 and row["seller_count"] == 9 and row["sellers_before_outliers"] == 10


def test_wide_spread_is_no_price():
    assert fp.price_printings([obs(1, 500), obs(2, 1500), obs(3, 3000)], now=NOW)[0] == []


def test_parallel_and_base_are_priced_apart_and_never_from_each_other():
    base = [obs(n, 300) for n in range(1, 4)]
    gold = [obs(n, 5000, parallel="Gold Refractor", run=50) for n in range(1, 3)]   # two sellers only
    found = priced(base + gold)
    assert set(found) == {(CARD, None, None)} and found[(CARD, None, None)]["price_gbp_minor"] == 300
    gold.append(obs(9, 5200, parallel="Gold Refractor", run=50))
    found = priced(base + gold)
    assert found[(CARD, "Gold Refractor", 50)]["price_gbp_minor"] == 5000
    assert found[(CARD, None, None)]["price_gbp_minor"] == 300


def test_print_runs_are_separate_printings():
    rows = ([obs(n, 2000, parallel="Gold", run=50) for n in range(1, 3)]
            + [obs(n, 2100, parallel="Gold", run=99) for n in range(3, 5)])
    assert fp.price_printings(rows, now=NOW)[0] == []          # 2 + 2 sellers, never 4 together


def test_own_printing_under_two_print_runs_is_left_blank():
    rows = [obs(n, 300, run=25) for n in range(1, 4)] + [obs(n, 300) for n in range(4, 7)]
    stored, report = fp.price_printings(rows, now=NOW)
    assert stored == [] and report["outcomes"]["AMBIGUOUS_OWN_PRINTING"] == 2


def test_expired_graded_and_below_mint_observations_do_not_count():
    rows = [obs(1, 300, hours=24 * 3 + 1), obs(2, 300, grade_company="PSA", grade="10"),
            obs(3, 300, condition="Used"), obs(4, 300, title="2024-25 Topps Chrome Yamal #1 creased"),
            obs(5, 300, title="Yamal #1 not mint"), obs(6, 300), obs(7, 300)]
    stored, report = fp.price_printings(rows, now=NOW)
    assert stored == []
    assert report["observations_rejected"] == {"CONDITION_BELOW_MINT": 2, "CONDITION_NOT_STATED_RAW": 1,
                                                "GRADED": 1, "STALE_OBSERVATION": 1}


def test_invalid_observations_are_refused_not_guessed():
    bad = [obs(1, 0), obs(2, "300"), obs(3, 300, seller_n=None, ship=-1), {**obs(4, 300), "seller_hash": "x"},
           {**obs(5, 300), "checklist_id": 999}, {**obs(6, 300), "observed_at": NOW + timedelta(hours=1)},
           {**obs(7, 300), "observed_at": datetime(2026, 12, 20)}, {**obs(8, 300), "print_run": 0}, "not a row"]
    stored, report = fp.price_printings(bad + [obs(9, 300), obs(10, 300)], now=NOW)
    assert stored == [] and report["observations_rejected"]["INVALID_OBSERVATION"] == len(bad)


def test_one_listing_seen_on_two_days_counts_once_at_its_latest_price():
    rows = [obs(1, 900, item="same", hours=30), obs(1, 1000, item="same", hours=2), obs(2, 1000), obs(3, 1000)]
    row = priced(rows)[(CARD, None, None)]
    assert row["seller_count"] == 3 and row["price_gbp_minor"] == 1000


def test_the_rule_is_deterministic():
    rows = [obs(n, 300 + n) for n in range(1, 6)]
    assert fp.price_printings(rows, now=NOW) == fp.price_printings(list(reversed(rows)), now=NOW)


# --- the job ----------------------------------------------------------------------------------------

class Conn:
    def __init__(self, db):
        self.db = db

    @asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()

    async def fetchval(self, sql, *args):
        self.db.calls.append(sql.split("(")[0])
        if sql == fp.READY_SQL:
            return self.db.migrated
        if sql == fp.OPEN_SQL:
            if self.db.busy:
                raise self.db.busy_error
            return args[0]
        if sql == fp.RECORD_SQL:
            self.db.batches += 1
            if self.db.batches in self.db.fail_batches:
                raise RuntimeError("write failed")
            self.db.written.extend(json.loads(args[1]))
            return len(json.loads(args[1]))
        if sql == fp.FINISH_SQL:
            self.db.finished.append((args[1], json.loads(args[2])))
            return None
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if sql == fp.OBSERVATIONS_SQL:
            if self.db.read_fails:
                raise RuntimeError("read failed")
            return self.db.observations
        raise AssertionError(sql)


class DB:
    def __init__(self, observations=(), migrated=True):
        import asyncpg
        self.observations, self.migrated = list(observations), migrated
        self.busy, self.busy_error = False, asyncpg.PostgresError("FOOTBALL_PRICE_RUN_BUSY")
        self.read_fails, self.fail_batches = False, set()
        self.calls, self.written, self.finished, self.batches = [], [], [], 0


@pytest.fixture
def job(monkeypatch):
    def install(db):
        @asynccontextmanager
        async def user_connection(pool, actor, request, **options):
            yield Conn(db)

        async def admin(connection):
            return {}
        monkeypatch.setattr("app.db.user_connection", user_connection)
        monkeypatch.setattr("app.access_control.require_platform_admin", admin)
        monkeypatch.setenv(fp.COMPUTE_SETTING, "true")
        return db
    return install


ACTOR = UUID(int=7)


def many_cards(count):
    return [obs(s, 300, card=f"sportscardchecklist:{c}", item=f"i{c}-{s}") for c in range(1, count + 1) for s in range(1, 4)]


def test_switch_off_reads_and_writes_nothing(monkeypatch):
    monkeypatch.delenv(fp.COMPUTE_SETTING, raising=False)
    assert asyncio.run(fp.run_once(object(), ACTOR, now=NOW)) == {"status": "DISABLED"}


def test_migration_missing_writes_nothing(job):
    db = job(DB(many_cards(2), migrated=False))
    assert asyncio.run(fp.run_once(object(), ACTOR, now=NOW))["status"] == "MIGRATION_MISSING"
    assert db.written == [] and db.finished == []


def test_complete_run_stores_every_priced_printing_with_a_receipt(job):
    db = job(DB(many_cards(3)))
    result = asyncio.run(fp.run_once(object(), ACTOR, now=NOW, batch=2))
    assert result["status"] == "COMPLETE" and result["printings_priced"] == 3 and result["rows_written"] == 3
    assert len(db.written) == 3 and db.finished[0][0] == "COMPLETE"
    # The same data again stores the same figures (the database keeps the newer computation).
    again = job(DB(many_cards(3)))
    asyncio.run(fp.run_once(object(), ACTOR, now=NOW, batch=2))
    assert again.written == db.written


def test_a_second_run_while_one_is_running_does_nothing(job):
    db = job(DB(many_cards(1)))
    db.busy = True
    assert asyncio.run(fp.run_once(object(), ACTOR, now=NOW))["status"] == "BUSY"
    assert db.written == [] and db.finished == []

    async def both():
        await fp._LOCAL.acquire()
        try:
            return await fp.run_once(object(), ACTOR, now=NOW)
        finally:
            fp._LOCAL.release()
    db.busy = False
    assert asyncio.run(both()) == {"status": "BUSY"}


def test_a_failed_write_stops_the_run_and_keeps_previous_prices(job):
    db = job(DB(many_cards(5)))
    db.fail_batches = {2}
    result = asyncio.run(fp.run_once(object(), ACTOR, now=NOW, batch=2))
    assert result["status"] == "PARTIAL" and result["rows_written"] == 2
    assert db.batches == 2 and db.finished[0][0] == "PARTIAL"
    assert result["failure"]["stage"] == "WRITE"


def test_a_failed_read_writes_nothing_and_records_the_failure(job):
    db = job(DB(many_cards(2)))
    db.read_fails = True
    result = asyncio.run(fp.run_once(object(), ACTOR, now=NOW))
    assert result["status"] == "FAILED" and db.written == [] and db.finished[0][0] == "FAILED"


def test_too_many_observations_fails_closed(job, monkeypatch):
    monkeypatch.setattr(fp, "MAX_OBSERVATIONS", 2)
    db = job(DB(many_cards(1)))
    assert asyncio.run(fp.run_once(object(), ACTOR, now=NOW))["status"] == "FAILED"
    assert db.written == []


# --- display ----------------------------------------------------------------------------------------

class ReadConn:
    def __init__(self, rows, fail=False, ready=True):
        self.rows, self.fail, self.ready, self.sql = rows, fail, ready, []

    @asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()

    async def fetchval(self, sql, *args):
        return self.ready

    async def fetch(self, sql, *args):
        self.sql.append((sql, args))
        if self.fail:
            raise RuntimeError("boom")
        return self.rows


def stored_row(**over):
    return {"reference_key": fp.reference_key(CARD), "provider_card_id": CARD, "print_run": None,
            "price_gbp_minor": 6499, "seller_count": 4, "observed_low_minor": 6000, "observed_high_minor": 7000,
            "computed_at": NOW, "expires_at": NOW + timedelta(days=2), "evidence_to": NOW, **over}


def browse_row(**over):
    return {"key": fp.reference_key(CARD), "provider": fp.PROVIDER, "system_code": "SPORTS_CARDS",
            "provider_id": CARD, "market_value_minor": None, "sports_card": {"parallel": "Base", "print_run": None},
            **over}


@pytest.fixture(autouse=True)
def fresh_ready():
    fp._READY.clear()
    yield
    fp._READY.clear()


def test_display_off_leaves_rows_exactly_as_they_were(monkeypatch):
    monkeypatch.delenv(fp.DISPLAY_SETTING, raising=False)
    rows = [browse_row()]
    before = json.dumps(rows)
    connection = ReadConn([stored_row()])
    assert asyncio.run(fp.attach_prices(connection, rows)) == rows and json.dumps(rows) == before
    assert connection.sql == []


def test_display_on_shows_the_row_s_own_figure_in_one_read(monkeypatch):
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    rows = [browse_row(), browse_row(key="x:" + "0" * 64, provider_id="sportscardchecklist:5")]
    connection = ReadConn([stored_row()])
    asyncio.run(fp.attach_prices(connection, rows))
    assert len(connection.sql) == 1
    assert rows[0]["market_value_minor"] == 6499 and rows[0]["market_value_source"] == fp.SOURCE
    assert rows[0]["basis_condition"] == "Raw" and rows[0]["football_price"]["seller_count"] == 4
    assert rows[1]["market_value_minor"] is None


@pytest.mark.parametrize("row,stored", [
    (browse_row(sports_card={"parallel": "Base", "print_run": 99}), stored_row()),         # print run differs
    (browse_row(), stored_row(print_run=25)),
    (browse_row(provider_id="sportscardchecklist:9"), stored_row()),                         # another card
    (browse_row(), stored_row(seller_count=2)),
    (browse_row(market_value_minor=100), stored_row()),                                     # own value wins
])
def test_display_fails_closed(monkeypatch, row, stored):
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    own = row.get("market_value_minor")
    asyncio.run(fp.attach_prices(ReadConn([stored]), [row]))
    assert row["market_value_minor"] == own and "football_price" not in row


def test_a_failed_or_missing_table_read_leaves_the_page(monkeypatch):
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    for connection in (ReadConn([stored_row()], fail=True), ReadConn([stored_row()], ready=False)):
        fp._READY.clear()
        rows = [browse_row()]
        asyncio.run(fp.attach_prices(connection, rows))
        assert rows[0]["market_value_minor"] is None


def held(**over):
    return {"catalogue_id": "00000000-0000-0000-0000-000000000001", "game": "Sports Cards", "product_type": "CARD",
            "market_value_minor": None, "reference_value": {"status": "UNAVAILABLE", "market_value_minor": None}, **over}


def held_row(parallel=None, print_run=None, row_parallel="Base", row_print_run=None, **over):
    return {"catalogue_id": UUID(int=1), "parallel": parallel, "print_run": print_run, "price_gbp_minor": 6499,
            "seller_count": 3, "observed_low_minor": 6000, "observed_high_minor": 7000, "computed_at": NOW,
            "expires_at": NOW + timedelta(days=1), "evidence_to": NOW, "row_parallel": row_parallel,
            "row_print_run": row_print_run, **over}


def test_collection_copy_gets_a_display_only_figure_and_no_value_field_changes(monkeypatch):
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    item = held()
    asyncio.run(fp.add_to_held_items(ReadConn([held_row(), held_row(parallel="Gold", print_run=50)]), [item], now=NOW))
    assert item["football_price"]["estimate_minor"] == 6499 and item["football_price"]["use"] == fp.USE
    assert item["market_value_minor"] is None and item["reference_value"]["market_value_minor"] is None


def test_a_parallel_copy_takes_only_its_own_parallel(monkeypatch):
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    item = held()
    rows = [held_row(row_parallel="Gold", row_print_run="50"),
            held_row(parallel="Gold", print_run=50, row_parallel="Gold", row_print_run="50", price_gbp_minor=9000)]
    asyncio.run(fp.add_to_held_items(ReadConn(rows), [item], now=NOW))
    assert item["football_price"]["estimate_minor"] == 9000
    other = held()
    asyncio.run(fp.add_to_held_items(ReadConn([held_row(row_parallel="Gold", row_print_run="99"),
                                                held_row(parallel="Gold", print_run=50, row_parallel="Gold",
                                                         row_print_run="99")]), [other], now=NOW))
    assert "football_price" not in other


@pytest.mark.parametrize("item", [held(grading_company="PSA", grade="10"), held(game="Pokemon"),
                                  held(market_value_minor=500),
                                  held(reference_value={"status": "AVAILABLE", "market_value_minor": 400})])
def test_graded_other_lines_and_valued_copies_are_left_alone(monkeypatch, item):
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    connection = ReadConn([held_row()])
    asyncio.run(fp.add_to_held_items(connection, [item], now=NOW))
    assert "football_price" not in item and connection.sql == []


# --- value order ------------------------------------------------------------------------------------

def test_value_order_sql_is_unchanged_with_the_display_off(monkeypatch):
    from app import r2_first_value_sort as vs
    monkeypatch.delenv(fp.DISPLAY_SETTING, raising=False)
    assert "football" not in vs.keyed_sql(True) and "football" not in vs.walk_sql(True, resume=True)


def test_value_order_ranks_football_by_the_shown_rule_once_the_table_exists(monkeypatch):
    from app import r2_first_value_sort as vs
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    assert "football" not in vs.walk_sql(True, resume=False)          # table not seen yet
    fp._READY["prices"] = True
    walk, keyed = vs.walk_sql(True, resume=True), vs.keyed_sql(False)
    assert "tcg.football_listing_prices" in walk and fp.SHOWN_RULE in walk and "parallel_key=''" in walk
    assert "(price_gbp_minor,reference_key)<($4::bigint,$5::text)" in walk
    assert "coalesce(g.market_value_minor,f.price_gbp_minor)" in keyed and "f.expires_at>now()" in keyed


def test_whole_football_line_value_order_needs_both_switches(monkeypatch):
    from app import r2_collectible_browse as rb
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    monkeypatch.setenv("TCG_R2_VALUE_SORT_ENABLED", "true")
    assert rb.football_value_sort("SPORTS_CARDS", "value_desc", True) == "value_desc"
    assert rb.football_value_sort("SPORTS_CARDS", "name", True) is None
    assert rb.football_value_sort("FIGURES", "value_desc", True) is None
    monkeypatch.delenv(fp.DISPLAY_SETTING)
    assert rb.football_value_sort("SPORTS_CARDS", "value_desc", True) is None


def test_value_page_ranks_priced_football_first_then_unpriced_by_name():
    from app import catalogue_browser as browser
    rows = [{"key": "a", "name": "Zed", "market_value_minor": None}, {"key": "b", "name": "Amy", "market_value_minor": 300},
            {"key": "c", "name": "Bob", "market_value_minor": 6499}, {"key": "d", "name": "Ann", "market_value_minor": None}]
    ordered = browser._sort_explicit_reference_rows(rows, sort="value_desc")
    assert [row["key"] for row in ordered] == ["c", "b", "d", "a"]


# --- coverage receipt -------------------------------------------------------------------------------

def publication(provider="sportscardchecklist", system="SPORTS_CARDS"):
    return {"provider": provider, "system_code": system, "language": "English", "record_count": 130378,
            "released_record_count": 130378, "generation": 1, "active": True, "manifest_sha256": "a" * 64}


def test_coverage_counts_football_rows_as_exact_when_counted():
    from app import catalogue_coverage, catalogue_coverage_context as ctx
    off = ctx.catalogue_context([], [publication()], r2_enabled=True)
    source = off["published_sources"][0]
    assert source["pricing_feed"] == "NONE" and source["none_by_reason"]["NO_SOURCE"] == 130378
    on = ctx.catalogue_context([], [publication()], r2_enabled=True, football={"priced": 231, "at_100": 120})
    source = on["published_sources"][0]
    assert source["pricing_feed"] == ctx.FOOTBALL_FEED and source["exact_prices"] == 231
    assert source["without_value"] == 130378 - 231
    line = [row for row in catalogue_coverage.coverage_by_line({}, {}, on) if row["system_code"] == "SPORTS_CARDS"][0]
    assert line["exact"] == 231 and line["none"] == 130378 - 231 and line["priced_at_100_minor_or_more"] == 120
    with pytest.raises(ValueError):
        ctx.catalogue_context([], [publication()], r2_enabled=True, football={"priced": "231", "at_100": 0})
    other = ctx.catalogue_context([], [publication("cardcollectorcapital")], r2_enabled=True,
                                  football={"priced": 5, "at_100": 0})
    assert other["published_sources"][0]["pricing_feed"] == "NONE"


# --- never a total, settlement, payout, store price or prefill --------------------------------------

def test_no_money_path_reads_football_prices():
    money_modules = [path for path in (ROOT / "backend" / "app").glob("*.py")
                     if re.search(r"settlement|payout|ledger|shopify|ebay_listing|whatnot|store_price|quick_sell|"
                                  r"pool_price|commission|valuation|portfolio", path.name)]
    assert money_modules
    for path in money_modules:
        source = path.read_text(encoding="utf-8")
        assert "football_prices" not in source and "football_listing_prices" not in source, path.name
    for name in ("inventory_reference_values.py", "market_price.py", "catalogue_shown_prices.py"):
        assert "football_prices" not in (ROOT / "backend" / "app" / name).read_text(encoding="utf-8"), name


def test_static_totals_and_prefill_never_read_the_football_field():
    for path in (ROOT / "backend" / "app" / "static").glob("*.js"):
        source = path.read_text(encoding="utf-8")
        if "football_price" in source:
            assert path.name == "reference-value-display.js", path.name
    display = (ROOT / "backend" / "app" / "static" / "reference-value-display.js").read_text(encoding="utf-8")
    market = display[display.index("  marketMinor(item)"):display.index("  compactText(item")]
    assert "football" not in market.lower() and "dropRate" not in market


# --- migration --------------------------------------------------------------------------------------

def test_migration_is_unique_forced_rls_append_safe_and_carries_its_rollback():
    files = sorted((ROOT / "database" / "migrations").glob("20261220100000_*.sql"))
    assert [f.name for f in files] == ["20261220100000_football_listing_prices.sql"]
    sql = files[0].read_text(encoding="utf-8")
    assert "NOT APPLIED" in sql and "-- Rollback" in sql
    for table in ("tcg.football_price_runs", "tcg.football_listing_prices"):
        assert f"alter table {table} force row level security" in sql
    assert "grant select on tcg.football_price_runs,tcg.football_listing_prices to tcg_api" in sql
    assert re.search(r"create unique index if not exists football_price_runs_one_running[^;]+where status='RUNNING'", sql)
    body = sql.split("\nbegin;\n", 1)[1]
    assert not re.search(r"\b(delete\s+from|truncate|drop\s+table)\b", body, re.I)
    assert not re.search(r"(update|insert into|delete from)\s+tcg\.football_listing_observations", body, re.I)
    assert "where tcg.football_listing_prices.computed_at<=excluded.computed_at" in body
    assert "check(grade_key='RAW')" in body and "seller_count integer not null check(seller_count>=3)" in body


# --- sweep order that keeps priced lines fresh (switch, default off) -------------------------------

def test_productive_lines_are_reswept_inside_the_price_life_only_with_the_switch(monkeypatch):
    from app import football_listing_sweep as sweep
    keys = [("2025-26", "good"), ("2025-26", "better"), ("2025-26", "poor"), ("2026", "new"), ("2024-25", "part")]
    done = NOW - timedelta(days=3)
    state = {("2025-26", "good"): {"next_offset": 0, "last_completed_at": done, "listings_seen": 10000, "listings_matched": 1200},
             ("2025-26", "better"): {"next_offset": 0, "last_completed_at": done, "listings_seen": 3000, "listings_matched": 430},
             ("2025-26", "poor"): {"next_offset": 0, "last_completed_at": done, "listings_seen": 3000, "listings_matched": 30},
             ("2024-25", "part"): {"next_offset": 400, "last_completed_at": None}}
    # Off: exactly the previous order (productive lines still rest seven days).
    assert sweep.plan_lines(keys, state, NOW) == [("2024-25", "part"), ("2026", "new")]
    assert sweep.plan_lines(keys, state, NOW, keep_fresh=True) == [
        ("2024-25", "part"), ("2025-26", "better"), ("2025-26", "good"), ("2026", "new")]
    # Swept two days ago: not due yet (60 hours).
    recent = {**state, ("2025-26", "good"): {**state[("2025-26", "good")], "last_completed_at": NOW - timedelta(days=2)}}
    assert ("2025-26", "good") not in sweep.plan_lines(keys, recent, NOW, keep_fresh=True)
    monkeypatch.delenv(sweep.FRESH_SETTING, raising=False)
    assert sweep.keep_fresh_enabled() is False
