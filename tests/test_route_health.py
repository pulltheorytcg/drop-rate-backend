"""Route error watch (route_health.py, Fable 8 Dec 2026): counts, threshold, exclusions, the founder alert."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import route_health

NOW = 1_800_000_000.0
STATUS = SimpleNamespace(path="/api/v1/recognition/status")
OWNER = UUID("00000000-0000-4000-8000-0000000000aa")
ACTOR = UUID("00000000-0000-4000-8000-000000000003")


@pytest.fixture(autouse=True)
def fresh_counts():
    route_health._COUNTS.clear()
    yield
    route_health._COUNTS.clear()


def _calls(route, statuses, now=NOW, method="GET"):
    for status in statuses:
        route_health.record(method, route, status, now=now)


def test_a_route_failing_on_more_than_a_fifth_of_twenty_calls_alerts():
    _calls(STATUS, [422] * 5 + [200] * 15)          # 25% of 20
    [row] = route_health.window(NOW)
    assert row["alert"] and row["calls"] == 20 and row["failed"] == 5 and row["statuses"] == {422: 5}


@pytest.mark.parametrize("statuses", [[422] * 4 + [200] * 16,       # exactly 20%: not more than a fifth
                                      [500] * 19])                   # 19 calls: too few to judge
def test_at_the_limit_or_with_too_few_calls_nothing_alerts(statuses):
    _calls(STATUS, statuses)
    assert route_health.window(NOW)[0]["alert"] is False


def test_signed_out_public_probes_and_unmatched_paths_are_not_counted():
    _calls(STATUS, [401] * 50)
    _calls(SimpleNamespace(path="/owner"), [404] * 50)
    _calls(None, [404, 500] * 25)
    assert route_health.window(NOW) == []
    _calls(SimpleNamespace(path="/api/v1/owner/inventory/{inventory_id}"), [404] * 20)
    assert route_health.window(NOW)[0]["alert"] is True          # an API 404 storm is counted


def test_only_the_last_fifteen_minutes_count():
    _calls(STATUS, [500] * 30, now=NOW - 16 * 60)
    _calls(STATUS, [200] * 20, now=NOW)
    [row] = route_health.window(NOW)
    assert row["calls"] == 20 and row["failed"] == 0 and row["alert"] is False


def test_the_app_counts_every_answer_by_route_template_not_by_real_path(monkeypatch):
    from fastapi.testclient import TestClient
    for name, value in {"TCG_DATABASE_URL": "postgresql://invalid.example/unused",
                        "TCG_AUTH_ISSUER": "https://example.supabase.co/auth/v1",
                        "TCG_AUTH_AUDIENCE": "authenticated",
                        "TCG_SUPABASE_PUBLISHABLE_KEY": "test-only-public-key"}.items():
        monkeypatch.setenv(name, value)
    from app.settings import get_settings
    get_settings.cache_clear()
    try:
        from app.main import create_app
        client = TestClient(create_app(), raise_server_exceptions=False)       # lifespan never started
        assert client.get("/health/live").status_code == 200
        for _ in range(3):
            client.get("/api/v1/owner/inventory/00000000-0000-4000-8000-000000000001")   # signed out: 401
        client.get("/api/v1/no-such-route")
    finally:
        get_settings.cache_clear()
    rows = {(row["method"], row["path"]): row for row in route_health.window()}
    assert rows[("GET", "/health/live")]["calls"] == 1
    assert not any("00000000-0000-4000-8000-000000000001" in path for _, path in rows)
    assert ("GET", "/api/v1/no-such-route") not in rows


class _Connection:
    def __init__(self, open_keys):
        self.open_keys, self.upserts, self.resolved = set(open_keys), [], []

    async def fetchval(self, sql, *args):
        return OWNER

    async def fetch(self, sql, *args):
        assert args == (OWNER, route_health.ALERT_CODE)
        return [{"dedupe_key": key} for key in self.open_keys]


def _watch(monkeypatch, open_keys=()):
    connection = _Connection(open_keys)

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
    done = asyncio.run(route_health.watch_once(None, ACTOR, NOW))
    return done, connection


def test_a_failing_route_opens_one_high_founder_item(monkeypatch):
    _calls(STATUS, [422] * 20)
    done, connection = _watch(monkeypatch)
    [item] = connection.upserts
    assert done["opened"] == ["route_errors:GET /api/v1/recognition/status"]
    assert item["owner_id"] == OWNER and item["category"] == "AUTOMATION" and item["severity"] == "HIGH"
    assert item["code"] == "ROUTE_ERROR_RATE" and "100% of calls" in item["title"] and "422 × 20" in item["detail"]


def test_a_route_that_recovered_is_resolved_and_a_still_failing_one_stays_open(monkeypatch):
    _calls(STATUS, [200] * 25)
    other = SimpleNamespace(path="/api/v1/owner/overview")
    _calls(other, [500] * 25)
    done, connection = _watch(monkeypatch, open_keys={"route_errors:GET /api/v1/recognition/status",
                                                      "route_errors:GET /api/v1/owner/overview"})
    assert connection.resolved == ["route_errors:GET /api/v1/recognition/status"]
    assert [item["dedupe_key"] for item in connection.upserts] == ["route_errors:GET /api/v1/owner/overview"]
    assert done["opened"] == []                                      # it was already open


def test_counting_never_breaks_a_response():
    route_health.record("GET", SimpleNamespace(path="/x"), "not a status")      # swallowed
    route_health.record("GET", object(), 200)                                    # no path: ignored
