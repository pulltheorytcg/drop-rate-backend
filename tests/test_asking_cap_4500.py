"""Owner, 11 Dec 2026: the wide asking day may rise from 2,500 to 4,500 Browse calls
(TCG_ASKING_WIDE_DAILY_CAP, default 2,500), with a reserve for the other ledger callers until
20:00 UTC and a 429 watch that steps the day back down to 2,500."""
from __future__ import annotations

from dataclasses import fields
from datetime import datetime, timezone

import pytest

from app import reference_asking_schedule as schedule
from app.reference_asking_backfill import MAX_DAILY
from tests.test_reference_asking_schedule import (ACTOR, collector, key, run, settings,
                                                  wired)  # noqa: F401  (fixture)
from tests.test_reference_asking_wide_stock import WideConnection as Connection

MORNING = datetime(2026, 12, 12, 9, 20, tzinfo=timezone.utc)
EVENING = datetime(2026, 12, 12, 21, 5, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fresh_state():
    schedule._pool_cache.update(read_at=None, rows=None)
    schedule._last_step_down_log["at"] = None
    yield
    schedule._pool_cache.update(read_at=None, rows=None)


def wide(cap=None):
    extra = {} if cap is None else {"asking_wide_daily_cap": cap}
    return settings(asking_wide_stock_enabled=True, **extra)


def test_default_and_unset_keep_todays_2500():
    defaults = {f.name: f.default for f in fields(__import__("app.settings", fromlist=["Settings"]).Settings)}
    assert defaults["asking_wide_daily_cap"] == 2500
    assert schedule.daily_cap(wide()) == 2500
    assert schedule.daily_cap(wide(2500), now=MORNING) == 2500
    assert schedule.daily_cap(settings()) == MAX_DAILY  # wide mode off: unchanged
    assert schedule.daily_cap(wide("4500")) == 2500     # never trusts a non-number


@pytest.mark.parametrize("others,now,expected", [
    (0, MORNING, 4000),      # 500 kept for book / new-line / graded / probe callers
    (300, MORNING, 4300),    # they already used 300 of it
    (900, MORNING, 4500),
    (0, EVENING, 4500),      # released at 20:00 UTC, like the asked-for hold-back
])
def test_4500_keeps_a_reserve_for_other_callers_until_the_release_hour(others, now, expected):
    assert schedule.daily_cap(wide(4500), others_used=others, now=now) == expected


def test_a_429_today_steps_the_day_back_down():
    assert schedule.daily_cap(wide(4500), throttled=True, now=EVENING) == schedule.WIDE_DAILY_CAP
    assert schedule.daily_cap(wide(4500), throttled=True, others_used=900, now=MORNING) == 2500


def test_the_cap_never_passes_ebays_allowance_less_headroom():
    assert schedule.daily_cap(wide(9000), now=EVENING) == MAX_DAILY == 4500
    assert schedule.daily_cap(wide(1000), now=EVENING) == 2500


def test_state_reads_todays_429s_and_other_callers_use():
    sql = " ".join(schedule.STATE_SQL.split())
    assert "report->>'provider_status'='429'" in sql and "as throttled_today" in sql
    assert "report ? 'job'" in sql and "as others_used_today" in sql
    assert "budget_day=(clock_timestamp() at time zone 'UTC')::date" in sql


def test_setting_falls_back_instead_of_stopping_startup():
    source = open("backend/app/settings.py", encoding="utf-8").read()
    assert '_failsafe_int("TCG_ASKING_WIDE_DAILY_CAP", 2500, minimum=2500, maximum=4500)' in source


def test_at_4500_the_evening_run_goes_ahead_past_2500(wired):
    connection = Connection(used_today=3000, stock=[key(1)], guide=[key(9, guide=5000)], now=EVENING)
    wired(connection)
    calls = []
    result = run(schedule.scheduled_asking_pass("pool", ACTOR, wide(4500), now=EVENING, client="client",
                                                collect=collector(calls)))
    assert result is not None and len(calls) == 1 and calls[0]["max_queries"] >= 1


def test_still_2500_by_default_so_the_same_run_is_skipped(wired, caplog):
    connection = Connection(used_today=3000, stock=[key(1)], now=EVENING)
    wired(connection)
    assert run(schedule.scheduled_asking_pass("pool", ACTOR, wide(), now=EVENING, client="client",
                                              collect=collector([]))) is None
    assert "DAILY_CAP_REACHED" in caplog.text


def test_after_a_429_the_day_stops_at_2500_and_says_so(wired, caplog):
    connection = Connection(used_today=3000, stock=[key(1)], now=EVENING)
    connection.state.update(throttled_today=1, others_used_today=0)
    wired(connection)
    assert run(schedule.scheduled_asking_pass("pool", ACTOR, wide(4500), now=EVENING, client="client",
                                              collect=collector([]))) is None
    assert "EBAY_ASKING_429_STEP_DOWN" in caplog.text
    assert '"cap": 2500' in caplog.text
