"""Football minimum sellers 3 -> 2 (owner decision, 24 Dec 2026), football_prices.py.

CLAUDE.md section 13: the default (3) is today's rule exactly; 2 prices exactly-two-seller printings
at the lower ask only when the two agree; a one-seller printing is never priced; outlier cut to two;
stale evidence; setting unreadable or out of range means 3; the job prices with three until the
migration is applied (no failed write); display shows two-seller rows only while the setting is 2;
founder text names the sellers; the sweep keeps lines that hold a shown price fresh.
"""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest

from app import football_listing_sweep as sweep
from app import football_prices as fp
from test_football_prices import ACTOR, CARD, DB, NOW, Conn, ReadConn, browse_row, job, obs, stored_row  # noqa: F401


def keyed(rows):
    return {(r["provider_card_id"], r["parallel"], r["print_run"]): r for r in rows}


# --- the setting -------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [(None, 3), ("", 3), ("3", 3), ("2", 2), (" 2 ", 2), ("1", 3), ("4", 3),
                                          ("two", 3), ("2.0", 3), ("-2", 3)])
def test_setting_is_two_or_three_and_anything_else_is_three(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(fp.MIN_SELLERS_SETTING, raising=False)
    else:
        monkeypatch.setenv(fp.MIN_SELLERS_SETTING, raw)
    assert fp.min_sellers() == expected


def test_rule_refuses_any_other_minimum():
    with pytest.raises(ValueError):
        fp.price_printings([], now=NOW, minimum=1)
    with pytest.raises(ValueError):
        fp.shown_rule(4)


# --- default is exactly today's rule ---------------------------------------------------------------

DATA = ([obs(1, 900), obs(2, 1000), obs(3, 1100)]                                           # 3 sellers
        + [obs(n, 400, card="sportscardchecklist:2") for n in (1, 2)]                       # 2 agreeing
        + [obs(n, p, card="sportscardchecklist:3") for n, p in ((1, 1000), (2, 3000))]      # 2 disagreeing
        + [obs(1, 700, card="sportscardchecklist:4")])                                      # 1 seller


def test_default_minimum_is_the_rule_until_now_exactly():
    default = fp.price_printings(DATA, now=NOW)
    three = fp.price_printings(DATA, now=NOW, minimum=3)
    assert default == three
    assert [r["provider_card_id"] for r in default[0]] == [CARD]
    assert default[0][0]["method_version"] == fp.METHOD_VERSION and default[0][0]["evidence"]["minimum_sellers"] == 3


def test_three_or_more_sellers_are_priced_the_same_with_either_minimum():
    three = keyed(fp.price_printings(DATA, now=NOW, minimum=3)[0])
    two = keyed(fp.price_printings(DATA, now=NOW, minimum=2)[0])
    for field in ("price_gbp_minor", "low_minor", "high_minor", "seller_count", "confidence", "method_version"):
        assert two[(CARD, None, None)][field] == three[(CARD, None, None)][field]


# --- two sellers ------------------------------------------------------------------------------------

def test_two_agreeing_sellers_give_the_lower_ask():
    rows, report = fp.price_printings(DATA, now=NOW, minimum=2)
    row = keyed(rows)[("sportscardchecklist:2", None, None)]
    assert row["price_gbp_minor"] == 400 and row["seller_count"] == 2 and row["confidence"] == "LOW"
    assert row["method_version"] == fp.METHOD_VERSION_TWO and row["evidence"]["rule"] == "football_prices.two_seller_figure"
    assert report["outcomes"]["READY_TWO_SELLERS"] == 1 and report["two_seller_printings"] == 1
    assert report["minimum_sellers"] == 2
    assert ("sportscardchecklist:3", None, None) not in keyed(rows)      # GBP 10 vs GBP 30: refused
    assert report["outcomes"]["TWO_SELLER_SPREAD"] == 1
    assert ("sportscardchecklist:4", None, None) not in keyed(rows)      # one seller: never
    assert report["outcomes"]["INSUFFICIENT_COMPARABLES"] == 1


@pytest.mark.parametrize("low,high,ok", [
    (1000, 1250, True),     # exactly 25% above
    (1000, 1251, False),    # just over 25% and over GBP 1
    (200, 300, True),       # 50% but only GBP 1.00 apart: postage noise
    (200, 301, False),      # GBP 1.01 apart and over 25%
    (10000, 12500, True),
    (10000, 12600, False),
    (500, 500, True),
])
def test_two_seller_spread_guard(low, high, ok):
    rows, _ = fp.price_printings([obs(1, low), obs(2, high)], now=NOW, minimum=2)
    assert bool(rows) is ok
    if ok:
        assert rows[0]["price_gbp_minor"] == low and (rows[0]["low_minor"], rows[0]["high_minor"]) == (low, high)
        assert rows[0]["observed_low_minor"] == low and rows[0]["observed_high_minor"] == high


def test_two_listings_from_one_seller_are_one_seller():
    rows, _ = fp.price_printings([obs(1, 500), obs(2, 510, seller_n=1)], now=NOW, minimum=2)
    assert rows == []


def test_three_sellers_cut_to_two_by_the_outlier_rule_use_the_two_seller_figure():
    # Median 1000, one ask far out: the card rule keeps two, which then must agree.
    rows, _ = fp.price_printings([obs(1, 1000), obs(2, 1050), obs(3, 9000)], now=NOW, minimum=2)
    assert rows and rows[0]["seller_count"] == 2 and rows[0]["price_gbp_minor"] == 1000
    assert rows[0]["sellers_before_outliers"] == 3
    assert fp.price_printings([obs(1, 1000), obs(2, 1050), obs(3, 9000)], now=NOW, minimum=3)[0] == []


def test_two_sellers_with_stale_evidence_are_not_priced():
    rows, report = fp.price_printings([obs(1, 500, hours=80), obs(2, 510)], now=NOW, minimum=2)
    assert rows == [] and report["observations_rejected"]["STALE_OBSERVATION"] == 1


def test_two_seller_parallel_is_its_own_printing():
    rows, _ = fp.price_printings([obs(1, 300), obs(2, 310), obs(3, 2000, parallel="Gold", run=50),
                                  obs(4, 2100, parallel="Gold", run=50)], now=NOW, minimum=2)
    got = keyed(rows)
    assert got[(CARD, None, None)]["price_gbp_minor"] == 300
    assert got[(CARD, "Gold", 50)]["price_gbp_minor"] == 2000


def test_two_seller_rule_is_deterministic():
    shuffled = list(reversed(DATA))
    assert fp.price_printings(DATA, now=NOW, minimum=2) == fp.price_printings(shuffled, now=NOW, minimum=2)


# --- the job ----------------------------------------------------------------------------------------

class TwoConn(Conn):
    async def fetchval(self, sql, *args):
        if sql == fp.TWO_SELLER_READY_SQL:
            self.db.calls.append("TWO_READY")
            return self.db.two_ready
        return await super().fetchval(sql, *args)


@pytest.fixture
def two_job(monkeypatch):
    from contextlib import asynccontextmanager

    def install(db, two_ready):
        db.two_ready = two_ready

        @asynccontextmanager
        async def user_connection(pool, actor, request, **options):
            yield TwoConn(db)

        async def admin(connection):
            return {}
        monkeypatch.setattr("app.db.user_connection", user_connection)
        monkeypatch.setattr("app.access_control.require_platform_admin", admin)
        monkeypatch.setenv(fp.COMPUTE_SETTING, "true")
        return db
    return install


def test_job_with_three_never_asks_about_the_two_seller_migration(two_job, monkeypatch):
    monkeypatch.delenv(fp.MIN_SELLERS_SETTING, raising=False)
    db = two_job(DB(DATA), two_ready=False)
    result = asyncio.run(fp.run_once(object(), ACTOR, now=NOW))
    assert result["status"] == "COMPLETE" and result["minimum_sellers"] == 3
    assert "TWO_READY" not in db.calls and len(db.written) == 1


def test_job_with_two_prices_two_seller_printings_once_the_migration_is_applied(two_job, monkeypatch):
    monkeypatch.setenv(fp.MIN_SELLERS_SETTING, "2")
    db = two_job(DB(DATA), two_ready=True)
    result = asyncio.run(fp.run_once(object(), ACTOR, now=NOW))
    assert result["status"] == "COMPLETE" and result["minimum_sellers"] == 2 and result["rows_written"] == 2
    assert sorted(r["seller_count"] for r in db.written) == [2, 3]
    assert db.finished[0][1]["minimum_sellers_setting"] == 2


def test_job_with_two_but_no_migration_prices_with_three_and_says_so(two_job, monkeypatch):
    monkeypatch.setenv(fp.MIN_SELLERS_SETTING, "2")
    db = two_job(DB(DATA), two_ready=False)
    result = asyncio.run(fp.run_once(object(), ACTOR, now=NOW))
    assert result["status"] == "COMPLETE" and result["minimum_sellers"] == 3
    assert result["two_seller_migration_missing"] is True
    assert [r["seller_count"] for r in db.written] == [3]


def test_job_rerun_with_two_is_idempotent(two_job, monkeypatch):
    monkeypatch.setenv(fp.MIN_SELLERS_SETTING, "2")
    first = two_job(DB(DATA), two_ready=True)
    asyncio.run(fp.run_once(object(), ACTOR, now=NOW))
    second = two_job(DB(DATA), two_ready=True)
    asyncio.run(fp.run_once(object(), ACTOR, now=NOW))
    assert first.written == second.written


# --- display ----------------------------------------------------------------------------------------

def test_display_rule_follows_the_setting_in_force(monkeypatch):
    monkeypatch.delenv(fp.MIN_SELLERS_SETTING, raising=False)
    assert fp.shown_rule() == fp.SHOWN_RULE == "expires_at>now() and seller_count>=3"
    assert fp.rows_sql() == fp.ROWS_SQL and fp.held_sql() == fp.HELD_SQL
    assert "seller_count>=3" in fp.keyed_join() and "seller_count>=3" in fp.walk_union("desc", "")
    monkeypatch.setenv(fp.MIN_SELLERS_SETTING, "2")
    assert fp.shown_rule() == "expires_at>now() and seller_count>=2"
    assert fp.rows_sql().endswith("seller_count>=2") and fp.held_sql().endswith("seller_count>=2")
    assert "seller_count>=2" in fp.keyed_join() and "seller_count>=2" in fp.walk_union("asc", "")


def test_a_two_seller_row_shows_only_while_the_setting_is_two(monkeypatch):
    monkeypatch.setenv(fp.DISPLAY_SETTING, "true")
    fp._READY.clear()
    monkeypatch.delenv(fp.MIN_SELLERS_SETTING, raising=False)
    rows = [browse_row()]
    asyncio.run(fp.attach_prices(ReadConn([stored_row(seller_count=2)]), rows))
    assert rows[0]["market_value_minor"] is None
    monkeypatch.setenv(fp.MIN_SELLERS_SETTING, "2")
    rows = [browse_row()]
    connection = ReadConn([stored_row(seller_count=2)])
    asyncio.run(fp.attach_prices(connection, rows))
    assert rows[0]["market_value_minor"] == 6499 and rows[0]["football_price"]["seller_count"] == 2
    assert "seller_count>=2" in str(connection.sql[0])
    assert fp.payload(stored_row(seller_count=1)) is None
    fp._READY.clear()


def test_founder_text_names_the_sellers(monkeypatch):
    assert fp.seller_basis(2) == "UK eBay asking · 2 sellers · lower ask"
    assert fp.seller_basis(5) == "UK eBay asking · 5 sellers · median"
    assert "3+ independent sellers" in fp.basis_text(3)
    assert "Exactly 2 sellers: the lower of the two asks" in fp.basis_text(2)
    assert "seller_count=2" in fp.status_sql(2) and "seller_count>=2" in fp.sample_sql(2)


def test_migration_only_relaxes_the_seller_check_and_carries_its_rollback():
    from pathlib import Path
    body = (Path(__file__).resolve().parents[1] / "database/migrations/20261224180000_football_two_sellers.sql").read_text()
    statements = [line for line in body.splitlines() if line.strip() and not line.lstrip().startswith("--")]
    assert all(line.startswith(("alter table tcg.football_listing_prices", "  check(seller_count>=2)")) for line in statements)
    assert "football_listing_prices_seller_count_min2" in body and "drop policy" not in body.lower()
    assert "disable row level security" not in body.lower() and "Reverse" in body


# --- price life vs resweep --------------------------------------------------------------------------

def test_a_line_holding_a_shown_price_is_reswept_inside_the_price_life():
    keys = [("2026-27", "thin"), ("2025-26", "poor")]
    done = NOW - timedelta(hours=61)
    state = {("2026-27", "thin"): {"next_offset": 0, "last_completed_at": done, "listings_seen": 10000, "listings_matched": 413},
             ("2025-26", "poor"): {"next_offset": 0, "last_completed_at": done, "listings_seen": 3000, "listings_matched": 30}}
    # Not productive (under 1 in 20): before this change it rested seven days while its prices expired in three.
    assert sweep.plan_lines(keys, state, NOW, keep_fresh=True) == []
    assert sweep.plan_lines(keys, state, NOW, keep_fresh=True, priced=[("2026-27", "thin")]) == [("2026-27", "thin")]
    # Switch off: unchanged, priced or not.
    assert sweep.plan_lines(keys, state, NOW, priced=[("2026-27", "thin")]) == []
    # Inside 60 hours: not due yet.
    recent = {k: {**v, "last_completed_at": NOW - timedelta(hours=59)} for k, v in state.items()}
    assert sweep.plan_lines(keys, recent, NOW, keep_fresh=True, priced=[("2026-27", "thin")]) == []


def test_fresh_resweep_is_inside_the_price_life():
    assert sweep.FRESH_RESWEEP < fp.WINDOW
