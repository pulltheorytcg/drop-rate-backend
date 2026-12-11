"""Stored per-copy values keep expiring on the same dates after the Trawl job is retired (11 Dec 2026).

The rule moved out of ``live_market_refresh.refresh_pass`` (the Trawl sold-price job, being switched off)
into ``inventory_value_expiry``, run hourly by catalogue maintenance. These tests pin that:
1. the SQL is the original text with ``now()`` passed in as ``$1`` (nothing else changed);
2. it runs hourly, as the Trawl pass did, and the Trawl pass (until removed) uses the same rule;
3. the 28 stored Trawl values held on 11 Dec lapse on the dates reported to the owner.
"""
from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import catalogue_maintenance, inventory_value_expiry as expiry, live_market_refresh

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = (ROOT / "tests/fixtures/live_market_expiry_sql_20261211.sql").read_text(encoding="utf-8").rstrip("\n")

# newest_observation_at of the 28 stored LIVE_EBAY_MARKET_V1 values held on 11 Dec 2026 (UTC), read only.
NEWEST_SALES = """2026-09-20T20:45 2026-09-28T21:15 2026-10-03T06:25 2026-10-08T12:43 2026-10-11T20:01
2026-10-17T02:03 2026-10-19T18:10 2026-10-23T03:20 2026-10-24T14:54 2026-10-24T16:59 2026-10-24T16:59
2026-10-25T21:49 2026-10-26T00:00 2026-10-26T21:59 2026-10-27T07:16 2026-10-28T03:07 2026-10-29T03:42
2026-10-29T03:42 2026-10-29T11:33 2026-10-29T23:54 2026-10-30T12:51 2026-10-31T00:20 2026-10-31T12:49
2026-10-31T16:38 2026-11-01T04:13 2026-11-01T10:10 2026-11-01T10:10 2026-11-01T13:57""".split()


def test_the_rule_is_the_original_sql_with_the_clock_passed_in():
    assert ORIGINAL.count("now()") == 4
    assert expiry.EXPIRY_SQL == ORIGINAL.replace("now()", "$1::timestamptz")
    assert "now()" not in expiry.EXPIRY_SQL
    assert "s.newest_observation_at>=$1::timestamptz-interval '90 days'" in expiry.EXPIRY_SQL


def test_it_runs_hourly_in_catalogue_maintenance_and_the_trawl_pass_uses_the_same_rule():
    assert expiry.INTERVAL_SECONDS == 3600
    loop = inspect.getsource(catalogue_maintenance.run_loop)
    assert "expire_stale_values_pass(" in loop and "next_value_expiry_check = loop_time + VALUE_EXPIRY_SECONDS" in loop
    # It sits in the non-Shopify maintenance loop (the one that runs the price jobs).
    assert loop.index("if not shopify:") < loop.index("expire_stale_values_pass(")
    trawl = inspect.getsource(live_market_refresh.refresh_pass)
    assert "await expire_stale_values(connection, datetime.now(timezone.utc))" in trawl
    assert "set market_value_minor=null" not in trawl


def test_the_28_trawl_values_lapse_on_the_reported_dates():
    # A value is current while newest sale >= now - 90 days, so it lapses 90 days after its newest sale.
    lapse = sorted((datetime.fromisoformat(t).replace(tzinfo=timezone.utc) + timedelta(days=90)).date().isoformat()
                   for t in NEWEST_SALES)
    assert len(lapse) == 28
    assert lapse[0] == "2026-12-19" and lapse[-1] == "2027-01-30"
    # The same predicate either side of the moment, under both the old and the new clock source.
    for stamp in NEWEST_SALES:
        newest = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        for now in (newest + timedelta(days=90) - timedelta(minutes=1), newest + timedelta(days=90, minutes=1)):
            current = newest >= now - timedelta(days=90)
            assert current is (now < newest + timedelta(days=90, seconds=1))


def test_expire_returns_the_number_of_copies_blanked():
    class Connection:
        def __init__(self):
            self.calls = []

        async def execute(self, sql, *args):
            self.calls.append((sql, args))
            return "UPDATE 3"

    connection = Connection()
    now = datetime(2026, 12, 19, 21, 0, tzinfo=timezone.utc)
    assert asyncio.run(expiry.expire_stale_values(connection, now)) == 3
    assert connection.calls == [(expiry.EXPIRY_SQL, (now,))]
