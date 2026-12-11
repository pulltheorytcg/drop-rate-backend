"""Plan 28 stage 0: whole-catalogue coverage receipt (read-only measures, one stored receipt)."""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import library_coverage as lc
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)
ACTOR = uuid4()


def run(coro):
    return asyncio.run(coro)


class FakeConnection:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls: list[tuple[str, tuple]] = []
        self.inserted: list[tuple] = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if self.fail:
            raise RuntimeError("statement timeout")
        if sql is lc.LIBRARY_SYSTEMS_SQL:
            return [{"system_code": "ONE_PIECE_CARD_GAME"}, {"system_code": "NARUTO_KAYOU"}]
        if sql is lc.CARDS_SQL:
            if args == ("ONE_PIECE_CARD_GAME",):
                return [{"language": "English", "printings": 10, "with_picture": 10, "ebay_3_sellers": 1,
                         "cardmarket": 6, "guide_not_accepted": 1, "no_price": 2,
                         "cardmarket_median_age_hours": 19.5, "ebay_newest_at": NOW},
                        {"language": "Japanese", "printings": 5, "with_picture": 5, "ebay_3_sellers": 0,
                         "cardmarket": 0, "guide_not_accepted": 4, "no_price": 1,
                         "cardmarket_median_age_hours": 19.5, "ebay_newest_at": None}]
            return [{"language": "Unknown", "printings": 3, "with_picture": 3, "ebay_3_sellers": 0,
                     "cardmarket": 0, "guide_not_accepted": 0, "no_price": 3,
                     "cardmarket_median_age_hours": None, "ebay_newest_at": None}]
        if sql is lc.GUIDES_SQL:
            return [{"system_code": "MAGIC_THE_GATHERING", "guides": 100, "in_date": 100, "worth_3_pounds": 20,
                     "newest_file_at": NOW, "last_checked_at": NOW}]
        if sql is lc.SEALED_SQL:
            return [{"system_code": "POKEMON_TCG", "language": "Unknown", "products": 4, "with_picture": 4,
                     "priced": 3, "median_age_hours": 20.0}]
        if sql is lc.CATALOGUE_SQL:
            return [{"product_type": "COMIC", "game": "Manga", "products": 805, "held": 0}]
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        return None

    async def fetchval(self, sql, *args):
        self.inserted.append(args)
        return uuid4()


def patch_connections(monkeypatch, connection, opened):
    @asynccontextmanager
    async def fake(pool, user, request_id, readonly_snapshot=False):
        opened.append({"user": user, "readonly": readonly_snapshot})
        yield connection

    async def admin(connection):
        return {}

    monkeypatch.setattr(lc, "user_connection", fake)
    monkeypatch.setattr(lc, "require_platform_admin", admin)


def test_routes_are_founder_only_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in lc.router.dependencies)
    paths = {(route.path, tuple(sorted(route.methods))) for route in lc.router.routes}
    assert paths == {("/api/v1/founder/library/coverage/whole-catalogue", ("GET",)),
                     ("/api/v1/founder/library/coverage/whole-catalogue/measure", ("POST",))}
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(library_coverage_router)" in main


def test_every_measure_is_a_select():
    for sql in (lc.LIBRARY_SYSTEMS_SQL, lc.CARDS_SQL, lc.SEALED_SQL, lc.GUIDES_SQL, lc.CATALOGUE_SQL, lc.LATEST_SQL):
        lowered = sql.lower()
        for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
            assert not re.search(rf"\b{word}\b", lowered), (word, sql[:40])
    # The price rule's own tests: 3+ distinct sellers, GBP, current; bridged quotes never count.
    assert "seller_count >= 3 and listing_count >= 3" in lc.CARDS_SQL
    assert "currency = 'GBP'" in lc.CARDS_SQL and "expires_at > now()" in lc.CARDS_SQL
    assert "physical_valuation_eligible', 'true') <> 'false'" in lc.CARDS_SQL
    # Every card measure is bounded to one line ($1), so none nears the 15 s limit.
    assert lc.CARDS_SQL.count("system_code = $1") == 3


def test_switch_defaults_off():
    from dataclasses import fields

    from app.settings import Settings
    assert {f.name: f.default for f in fields(Settings)}["library_coverage_enabled"] is False
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert '_failsafe_boolean("TCG_LIBRARY_COVERAGE_ENABLED", False)' in source
    assert lc.enabled(SimpleNamespace()) is False
    assert lc.enabled(SimpleNamespace(library_coverage_enabled=True)) is True


def test_measure_builds_rows_per_line_and_totals(monkeypatch):
    report = run(lc.measure(FakeConnection()))
    lines = [(r["line"], r["language"]) for r in report["cards"]]
    assert lines == [("ONE_PIECE_CARD_GAME", "English"), ("ONE_PIECE_CARD_GAME", "Japanese"),
                     ("NARUTO_KAYOU", "Unknown")]
    assert report["card_totals"] == {"printings": 18, "with_picture": 18, "ebay_3_sellers": 1, "cardmarket": 6,
                                     "guide_not_accepted": 5, "no_price": 6}
    naruto = report["cards"][2]
    assert naruto["sellable"] is False and naruto["searchable"] is True
    assert report["guide_only"][0]["searchable"] is False
    assert report["cards"][0]["ebay_newest_at"] == NOW.isoformat()
    json.dumps(report)  # storable as jsonb


def test_record_stores_complete_receipt_from_a_read_only_snapshot(monkeypatch):
    connection, opened = FakeConnection(), []
    patch_connections(monkeypatch, connection, opened)
    result = run(lc.record("pool", ACTOR, now=NOW))
    assert result["status"] == "COMPLETE"
    assert opened[0]["readonly"] is True and opened[1]["readonly"] is False
    job, actor, status, payload = connection.inserted[0]
    assert (job, actor, status) == ("LIBRARY_COVERAGE", ACTOR, "COMPLETE")
    assert json.loads(payload)["measured_at"] == NOW.isoformat()


def test_record_never_raises_and_stores_failed(monkeypatch):
    connection, opened = FakeConnection(fail=True), []
    patch_connections(monkeypatch, connection, opened)
    result = run(lc.record("pool", ACTOR, now=NOW))
    assert result["status"] == "FAILED"
    assert json.loads(connection.inserted[0][3])["reason"] == "RuntimeError"


@pytest.mark.parametrize("latest,expected", [
    (None, True),
    ({"status": "COMPLETE", "started_at": NOW - timedelta(hours=2)}, False),        # today already
    ({"status": "COMPLETE", "started_at": NOW - timedelta(hours=10)}, True),        # yesterday
    ({"status": "FAILED", "started_at": NOW - timedelta(minutes=20)}, False),       # retry waits an hour
    ({"status": "FAILED", "started_at": NOW - timedelta(hours=2)}, True),
])
def test_due_once_a_day_and_retry_after_an_hour(latest, expected):
    assert lc.due(latest, NOW) is expected


def test_scheduled_pass_off_touches_nothing(monkeypatch):
    opened = []
    patch_connections(monkeypatch, FakeConnection(), opened)
    assert run(lc.scheduled_pass("pool", ACTOR, SimpleNamespace(library_coverage_enabled=False), now=NOW)) is None
    assert opened == []


def test_scheduled_pass_on_records_once(monkeypatch):
    connection, opened = FakeConnection(), []
    patch_connections(monkeypatch, connection, opened)
    result = run(lc.scheduled_pass("pool", ACTOR, SimpleNamespace(library_coverage_enabled=True), now=NOW))
    assert result["status"] == "COMPLETE" and len(connection.inserted) == 1


def test_scheduled_pass_swallows_errors(monkeypatch):
    @asynccontextmanager
    async def broken(*args, **kwargs):
        raise ConnectionError("pool closed")
        yield  # pragma: no cover

    monkeypatch.setattr(lc, "user_connection", broken)
    assert run(lc.scheduled_pass("pool", ACTOR, SimpleNamespace(library_coverage_enabled=True), now=NOW)) is None


def test_measure_now_refused_while_off():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(), db_pool="pool")))
    with pytest.raises(HTTPException) as error:
        run(lc.measure_now(request, SimpleNamespace(user_id=ACTOR)))
    assert error.value.status_code == 409


def test_daily_pass_calls_the_coverage_pass():
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "await library_coverage_pass(pool,actor,settings,now=now)" in source
