"""Scheduled job watch (job_health.py, Fable 11 Dec 2026): the rule, the founder alert, self-closing, the wiring."""
from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID

from app import job_health, main, settings as settings_module

OWNER = UUID("00000000-0000-4000-8000-0000000000aa")
ACTOR = UUID("00000000-0000-4000-8000-000000000003")
NOW = datetime(2026, 12, 11, 21, 30, tzinfo=timezone.utc)


def _row(job, *, failed=2, succeeded=0, failed_days=2, error="PROVIDER_UNAVAILABLE"):
    return {"job": job, "failed": failed, "succeeded": succeeded, "failed_days": failed_days,
            "first_failed_at": NOW - timedelta(hours=40), "last_failed_at": NOW - timedelta(hours=19),
            "last_error": error}


def test_only_jobs_with_no_success_and_failures_on_two_days_alert():
    rows = [
        _row("LIVE_EBAY_MARKET_V1"),                                   # failed daily, never succeeded: alerts
        _row("N8N:dr-98-x-yu-gi-oh", failed=9),                        # n8n failing on two days: alerts
        _row("N8N:dr-98-x-sports-bowman", failed_days=1),              # one bad day only: not yet
        _row("EBAY_ASKING_PRICES", failed=3, succeeded=90),            # failures but it also succeeds: fine
    ]
    assert [row["job"] for row in job_health.failing(rows)] == ["LIVE_EBAY_MARKET_V1", "N8N:dr-98-x-yu-gi-oh"]


def test_the_journals_and_what_counts():
    sql = " ".join(job_health.JOBS_SQL.split())
    for table in ("tcg.reference_asking_runs", "tcg.market_ingestion_runs", "tcg.catalogue_job_runs",
                  "tcg.reference_sync_runs", "tcg.automation_runs"):
        assert table in sql
    # Normal pauses are neither success nor failure: only these map to FAILED.
    assert "when 'FAILED' then 'FAILED' else 'OTHER'" in sql
    assert "case when result->>'status' in ('FAILED', 'ERROR') then 'FAILED' else 'OK' end" in sql
    assert "STOPPED" not in sql and "BLOCKED" not in sql and "INCOMPLETE" not in sql
    assert job_health.WINDOW_HOURS == 48 and job_health.MIN_FAILED_DAYS == 2


class _Connection:
    def __init__(self, rows, open_keys=()):
        self.rows, self.open_keys, self.upserts, self.resolved = rows, set(open_keys), [], []

    async def fetchval(self, sql, *args):
        if sql == job_health.LAST_SUCCESS_SQL:
            return datetime(2026, 11, 1, 23, 2, tzinfo=timezone.utc) if args[0] == "LIVE_EBAY_MARKET_V1" else None
        return OWNER                                                  # _admin_owner

    async def fetch(self, sql, *args):
        if sql == job_health.JOBS_SQL:
            assert args == (NOW, job_health.WINDOW_HOURS)
            return self.rows
        assert args == (OWNER, job_health.ALERT_CODE)
        return [{"dedupe_key": key} for key in self.open_keys]


def _watch(monkeypatch, rows, open_keys=()):
    connection = _Connection(rows, open_keys)

    @asynccontextmanager
    async def connect(pool, user_id, request_id, **kwargs):
        yield connection

    async def upsert(conn, **item):
        connection.upserts.append(item)

    async def resolve(conn, *, owner_id, dedupe_key, actor_user_id):
        connection.resolved.append(dedupe_key)
    from app import action_required, db
    monkeypatch.setattr(db, "user_connection", connect)
    monkeypatch.setattr(action_required, "upsert_action_required", upsert)
    monkeypatch.setattr(action_required, "resolve_action_required", resolve)
    return asyncio.run(job_health.watch_once(None, ACTOR, NOW)), connection


def test_a_failing_job_opens_one_high_founder_item_with_its_last_success(monkeypatch):
    done, connection = _watch(monkeypatch, [_row("LIVE_EBAY_MARKET_V1")])
    [item] = connection.upserts
    assert done["opened"] == ["scheduled_job:LIVE_EBAY_MARKET_V1"] and done["alerting"] == ["LIVE_EBAY_MARKET_V1"]
    assert item["owner_id"] == OWNER and item["category"] == "AUTOMATION" and item["severity"] == "HIGH"
    assert item["code"] == "SCHEDULED_JOB_FAILING"
    assert item["title"] == "Daily eBay sold-price job (Trawl) has failed for 2 days running"
    assert "PROVIDER_UNAVAILABLE" in item["detail"] and "Last success: 01 Nov 23:02 UTC" in item["detail"]
    assert item["metadata"]["last_success_at"] == "2026-11-01T23:02:00+00:00"


def test_a_job_that_recovered_closes_itself_and_a_still_failing_one_stays_open(monkeypatch):
    done, connection = _watch(monkeypatch, [_row("N8N:dr-98-x-yu-gi-oh", failed=9)],
                              open_keys={"scheduled_job:LIVE_EBAY_MARKET_V1", "scheduled_job:N8N:dr-98-x-yu-gi-oh"})
    assert connection.resolved == ["scheduled_job:LIVE_EBAY_MARKET_V1"]
    assert [item["dedupe_key"] for item in connection.upserts] == ["scheduled_job:N8N:dr-98-x-yu-gi-oh"]
    assert done["opened"] == []                                      # it was already open
    assert connection.upserts[0]["title"] == "n8n workflow dr-98-x-yu-gi-oh has failed for 2 days running"


def test_it_is_on_by_default_starts_with_the_api_and_backfills_a_minute_after_start():
    settings_source = inspect.getsource(settings_module)
    assert 'job_failure_watch_enabled=_failsafe_boolean("TCG_JOB_FAILURE_WATCH_ENABLED", True)' in settings_source
    source = inspect.getsource(main)
    assert "job_health.run_watch_loop(" in source and "settings.job_failure_watch_enabled" in source
    assert job_health.FIRST_CHECK_AFTER_S == 60 and job_health.WATCH_EVERY_S == 1800
    loop = inspect.getsource(job_health.run_watch_loop)
    assert loop.index("FIRST_CHECK_AFTER_S") < loop.index("watch_once(")
