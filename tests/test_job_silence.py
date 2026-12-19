"""Silent job watch (job_silence.py, 19 Dec 2026): the rule, the alert, self-closing, fail-closed, the wiring."""
from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from app import job_health, job_silence

OWNER = UUID("00000000-0000-4000-8000-0000000000aa")
ACTOR = UUID("00000000-0000-4000-8000-000000000003")
NOW = datetime(2026, 12, 19, 17, 30, tzinfo=timezone.utc)
FRESH = {"generation": 5, "published_generation": 5, "published_at": NOW - timedelta(days=3)}


def _ok(job, hours):
    return {"job": job, "last_ok": NOW - timedelta(hours=hours)}


def test_a_job_is_silent_only_past_its_own_limit():
    rows = [_ok("REFERENCE_PRICES", 47), _ok("CARDMARKET_VALUES", 49), _ok("SEALED_REFERENCE_PRICES", 8 * 24),
            _ok("CATALOGUE_VALUES", 9 * 24 + 1), _ok("CARDTRADER_EXPANSION_GUIDES", 25)]
    assert [row["job"] for row in job_silence.silent(rows, NOW)] == [
        "CARDMARKET_VALUES", "CATALOGUE_VALUES", "CARDTRADER_EXPANSION_GUIDES"]


def test_jobs_off_on_purpose_unknown_jobs_and_bad_dates_never_alert():
    rows = [_ok("POKEWALLET_PRICES", 400), _ok("LIVE_EBAY_MARKET_V1", 1000), _ok("SOMETHING_NEW", 999),
            {"job": "REFERENCE_PRICES", "last_ok": "2026-01-01"}, {"job": "REFERENCE_PRICES", "last_ok": None},
            {"job": "REFERENCE_PRICES", "last_ok": datetime(2026, 1, 1)}, {"last_ok": NOW}]
    assert job_silence.silent(rows, NOW) == []
    assert "POKEWALLET_PRICES" not in job_silence.EXPECTED and "LIVE_EBAY_MARKET_V1" not in job_silence.EXPECTED
    assert job_silence.silent([_ok("REFERENCE_PRICES", 90)], NOW, {"REFERENCE_PRICES"}) == []


def test_the_catalogue_list_is_stuck_only_when_behind_and_old():
    stuck = job_silence.publication_stuck
    assert stuck(None, NOW) is None and stuck(FRESH, NOW) is None
    behind = {"generation": 169742, "published_generation": 166066, "published_at": NOW - timedelta(days=13)}
    assert stuck(behind, NOW)["published_generation"] == 166066       # the state found on 19 Dec
    assert stuck({**behind, "published_at": NOW - timedelta(hours=5)}, NOW) is None      # a republish in progress
    assert stuck({**behind, "published_at": None}, NOW)["published_at"] is None          # never published


class _Connection:
    def __init__(self, rows, state=FRESH, open_keys=(), fail_state=False):
        self.rows, self.state, self.open_keys, self.fail_state = rows, state, set(open_keys), fail_state
        self.upserts, self.resolved = [], []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql, *args):
        return OWNER

    async def fetchrow(self, sql):
        assert sql == job_silence.PUBLICATION_SQL
        if self.fail_state:
            raise RuntimeError("permission denied")
        return self.state

    async def fetch(self, sql, *args):
        if sql == job_silence.LAST_SUCCESS_SQL:
            assert args == (NOW, sorted(job_silence.EXPECTED))
            return self.rows
        assert args == (OWNER, job_silence.ALERT_CODE)
        return [{"dedupe_key": key} for key in self.open_keys]


def _watch(monkeypatch, connection, *, switch="true", delivery="true", hold=False):
    @asynccontextmanager
    async def connect(pool, user_id, request_id, **kwargs):
        yield connection

    async def upsert(conn, **item):
        connection.upserts.append(item)

    async def resolve(conn, *, owner_id, dedupe_key, actor_user_id):
        connection.resolved.append(dedupe_key)
    from app import action_required, database_capacity, db
    monkeypatch.setattr(db, "user_connection", connect)
    monkeypatch.setattr(action_required, "upsert_action_required", upsert)
    monkeypatch.setattr(action_required, "resolve_action_required", resolve)
    monkeypatch.setattr(database_capacity, "operator_bulk_hold_requested", lambda: hold)
    monkeypatch.setenv("TCG_JOB_SILENCE_WATCH_ENABLED", switch)
    monkeypatch.setenv("TCG_R2_LIVE_CATALOGUE_DELIVERY_ENABLED", delivery)
    return asyncio.run(job_silence.watch_once(None, ACTOR, NOW))


def test_a_silent_job_opens_one_high_founder_item(monkeypatch):
    connection = _Connection([_ok("REFERENCE_PRICES", 60), _ok("CARDMARKET_VALUES", 13)])
    done = _watch(monkeypatch, connection)
    [item] = connection.upserts
    assert done == {"opened": ["silent_job:REFERENCE_PRICES"], "resolved": [], "alerting": ["REFERENCE_PRICES"]}
    assert item["owner_id"] == OWNER and item["severity"] == "HIGH" and item["code"] == "SCHEDULED_JOB_SILENT"
    assert item["title"] == "Reference prices (daily) has not run successfully since 17 Dec 05:30 UTC"
    assert item["metadata"]["limit_hours"] == 48


def test_a_second_check_does_not_open_it_twice_and_recovery_closes_it(monkeypatch):
    connection = _Connection([_ok("REFERENCE_PRICES", 60)], open_keys={"silent_job:REFERENCE_PRICES"})
    assert _watch(monkeypatch, connection)["opened"] == []            # same dedupe key, already open
    assert connection.resolved == []
    connection = _Connection([_ok("REFERENCE_PRICES", 2)], open_keys={"silent_job:REFERENCE_PRICES"})
    assert _watch(monkeypatch, connection)["resolved"] == ["silent_job:REFERENCE_PRICES"]
    assert connection.upserts == []


def test_a_stuck_catalogue_list_alerts_beside_a_silent_job(monkeypatch):
    behind = {"generation": 9, "published_generation": 7, "published_at": NOW - timedelta(days=13)}
    connection = _Connection([_ok("CATALOGUE_VALUES", 300)], state=behind)
    done = _watch(monkeypatch, connection)
    assert done["alerting"] == ["CATALOGUE_VALUES", "LIVE_CATALOGUE_PUBLICATION"]
    assert connection.upserts[1]["title"] == "Catalogue list for browse pages not republished since 06 Dec 17:30 UTC"


def test_an_unreadable_publication_state_neither_alerts_nor_closes_and_jobs_are_still_checked(monkeypatch):
    key = "silent_job:LIVE_CATALOGUE_PUBLICATION"
    connection = _Connection([_ok("REFERENCE_PRICES", 60)], open_keys={key}, fail_state=True)
    done = _watch(monkeypatch, connection)
    assert done["alerting"] == ["REFERENCE_PRICES"] and done["resolved"] == [] and connection.resolved == []


def test_delivery_switched_off_never_reads_the_publication_and_closes_its_item(monkeypatch):
    connection = _Connection([], open_keys={"silent_job:LIVE_CATALOGUE_PUBLICATION"}, fail_state=True)
    done = _watch(monkeypatch, connection, delivery="false")
    assert done["resolved"] == ["silent_job:LIVE_CATALOGUE_PUBLICATION"] and done["alerting"] == []


@pytest.mark.parametrize("switch,hold,reason", [("false", False, "switched off"), ("maybe", False, "switched off"),
                                                 ("true", True, "operator bulk hold")])
def test_switched_off_or_held_touches_nothing(monkeypatch, switch, hold, reason):
    connection = _Connection([_ok("REFERENCE_PRICES", 600)], open_keys={"silent_job:CATALOGUE_VALUES"})
    done = _watch(monkeypatch, connection, switch=switch, hold=hold)
    assert done["skipped"] == reason and connection.upserts == [] and connection.resolved == []


def test_ignore_list_drops_a_job_switched_off_on_purpose(monkeypatch):
    monkeypatch.setenv("TCG_JOB_SILENCE_IGNORE", "reference_prices, ")
    connection = _Connection([_ok("REFERENCE_PRICES", 600)], open_keys={"silent_job:REFERENCE_PRICES"})
    done = _watch(monkeypatch, connection)
    assert done["alerting"] == [] and done["resolved"] == ["silent_job:REFERENCE_PRICES"]


def test_it_is_off_by_default_and_runs_inside_the_job_watch_loop_without_stopping_it(monkeypatch):
    monkeypatch.delenv("TCG_JOB_SILENCE_WATCH_ENABLED", raising=False)
    assert job_silence.enabled() is False
    loop = inspect.getsource(job_health.run_watch_loop)
    assert "job_silence.enabled()" in loop and "SILENT_JOB_WATCH_FAILED" in loop
    assert loop.index("await watch_once(pool, actor)") < loop.index("job_silence.watch_once(")
    sql = " ".join(job_silence.LAST_SUCCESS_SQL.split())
    assert "status = 'COMPLETE'" in sql and "status = 'SUCCEEDED'" in sql
    for word in ("insert", "update", "delete"):
        assert word not in sql.lower()
