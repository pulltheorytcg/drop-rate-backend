"""eBay UK asking prices kept for exact comic and manga editions (6 Dec 2026)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import book_asking as asking
from test_book_ebay_context_matching import canonical_row

NOW = datetime(2026, 12, 6, 18, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def row(cid, *, stock=False, expires=None, **updates):
    return {**canonical_row(catalogue_id=cid, **updates), "in_stock": stock, "asking_expires_at": expires}


A, B, C, D = (f"607ab7c5-4e33-5bd0-8725-640ccb506c9{i}" for i in range(4))


def test_the_plan_puts_stock_first_and_skips_fresh_and_unready_editions():
    rows = [row(A, stock=True), row(B, expires=NOW + timedelta(days=2)), row(C, expires=NOW - timedelta(days=1)),
            row(D, barcode_gtin=None)]
    planned = asking.plan(rows, now=NOW)
    assert planned["editions"] == 3 and planned["not_lookup_ready"] == 1
    assert [e["target"].catalogue_id for e in planned["queue"]] == [A, C]
    assert planned["due_in_stock"] == 1 and planned["in_stock"] == 1


def test_a_found_price_is_the_middle_of_the_exact_listings_and_kept_a_week():
    target = asking.plan([row(A)], now=NOW)["queue"][0]["target"]
    result = {"status": "AVAILABLE", "items": [{"price_minor": 900, "url": "https://ebay.co.uk/itm/1", "title": "x"},
                                               {"price_minor": 500}, {"price_minor": 700}]}
    saved = asking.stored(result, target, now=NOW)
    assert saved[:7] == (A, target.isbn, "AVAILABLE", 3, 500, 700, 900)
    assert saved[8:] == (NOW, NOW + timedelta(days=asking.FOUND_DAYS))
    none = asking.stored({"status": "UNAVAILABLE", "reason": "NO_EXACT_ACTIVE_LISTINGS"}, target, now=NOW)
    assert none[2:7] == ("NO_EXACT_LISTINGS", 0, None, None, None)
    assert none[9] == NOW + timedelta(days=asking.NOT_FOUND_DAYS)
    # Budget or provider trouble concludes nothing and saves nothing.
    assert asking.stored({"status": "UNAVAILABLE", "reason": "DAILY_CALL_LIMIT"}, target, now=NOW) is None
    assert "DAILY_CALL_LIMIT" in asking.STOP_REASONS


def test_the_run_needs_the_confirm_word_and_a_bounded_limit():
    with pytest.raises(ValidationError):
        asking.RunRequest(confirm="YES")
    with pytest.raises(ValidationError):
        asking.RunRequest(confirm="RUN_BOOK_ASKING", limit=51)
    assert asking.RunRequest(confirm="RUN_BOOK_ASKING").limit == 10
    assert any("require_platform_admin_request" in str(d.dependency) for d in asking.router.dependencies)


def test_the_table_keeps_asking_apart_from_sold_and_checks_its_own_numbers():
    sql = (ROOT / "database/migrations/20261206120000_book_asking_prices.sql").read_text(encoding="utf-8")
    assert sql.split("\n\n")[-1].strip().endswith("commit;") and "\nbegin;\n" in sql
    for rule in ("asking_low_minor <= asking_median_minor", "status in ('AVAILABLE','NO_EXACT_LISTINGS')",
                 "enable row level security", "tcg.is_platform_admin()"):
        assert rule in sql
    # Asking prices are never written to the sold snapshots.
    source = (ROOT / "backend/app/book_asking.py").read_text(encoding="utf-8")
    assert "catalogue_market_snapshots" not in source and "market_observations" not in source


# --- the automatic pass (19 Dec 2026) ---------------------------------------------------------------
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

ACTOR = "00000000-0000-4000-8000-000000000003"
SETTINGS = SimpleNamespace(ebay_client_id="id", ebay_client_secret="secret", ebay_marketplace_id="EBAY_GB")
FOUND = {"status": "AVAILABLE", "items": [{"price_minor": 900}, {"price_minor": 500}, {"price_minor": 700}]}
MISSING = {"status": "UNAVAILABLE", "reason": "NO_EXACT_ACTIVE_LISTINGS"}


class Db:
    """Stand-in database: the editions, today's calls, and every saved row (a save makes it not due)."""

    def __init__(self, rows, used=0, fail_save_for=()):
        self.rows, self.used, self.saved, self.fail = rows, used, [], set(fail_save_for)

    @asynccontextmanager
    async def connection(self, _pool, _actor, _request_id, **_kw):
        yield self

    async def fetch(self, _sql, *_a):
        return self.rows

    async def fetchval(self, _sql, *_a):
        return self.used

    async def execute(self, sql, *row):
        assert sql == asking.SAVE_SQL
        if row[0] in self.fail:
            raise RuntimeError("database refused")
        self.saved.append(row)
        for r in self.rows:
            if r["catalogue_id"] == row[0]:
                r["asking_expires_at"] = row[9]


class Service:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    async def get(self, target):
        self.asked.append(target.catalogue_id)
        answer = self.answers[target.catalogue_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def fake_quota(_settings, now):
    """eBay's allowance, plenty left (20 Dec 2026: every pass reads it before any call). Synthetic."""
    from app.ebay_window import next_fallback_reset
    return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
        {"name": "buy.browse", "rates": [{"limit": 5000, "remaining": 5000, "count": 0, "timeWindow": 86400,
                                          "reset": next_fallback_reset(now).isoformat()}]}]}]}


@pytest.fixture
def auto(monkeypatch):
    def start(rows, **kw):
        db = Db(rows, **kw)
        monkeypatch.setattr(asking, "user_connection", db.connection)
        monkeypatch.setattr(asking, "require_platform_admin", AsyncMock())
        monkeypatch.setattr(asking, "operator_bulk_hold_requested", lambda: False)
        monkeypatch.setattr(asking, "read_quota", fake_quota)
        monkeypatch.setenv(asking.AUTO_FLAG, "true")
        asking._auto_unconcluded.clear(); asking._backoff.update(until=None, reason=None)
        return db
    yield start
    asking._auto_unconcluded.clear()


def run_auto(service, settings=SETTINGS):
    return asyncio.run(asking.auto_pass(object(), settings, ACTOR, service=service, clock=lambda: NOW))


def test_the_automatic_pass_does_nothing_with_the_switch_off(auto, monkeypatch):
    db = auto([row(A)])
    monkeypatch.delenv(asking.AUTO_FLAG)
    service = Service({})
    assert run_auto(service) is None and service.asked == [] and db.saved == []


def test_the_automatic_pass_saves_found_and_not_found_in_the_queue_order(auto):
    # EDITIONS_SQL orders stock first; the pass keeps that order and skips the row with no ISBN.
    db = auto([row(B, stock=True), row(D, barcode_gtin=None), row(A)])
    service = Service({A: MISSING, B: FOUND})
    report = run_auto(service)
    assert service.asked == [B, A]
    assert (report["looked_up"], report["found"], report["not_found"], report["stopped"]) == (2, 1, 1, None)
    assert [(r[0], r[2], r[5]) for r in db.saved] == [(B, "AVAILABLE", 700), (A, "NO_EXACT_LISTINGS", None)]


def test_a_second_pass_asks_nothing_again(auto):
    db = auto([row(A), row(B)])
    service = Service({A: FOUND, B: MISSING})
    run_auto(service)
    again = run_auto(service)
    assert again["reason"] == "NOTHING_DUE" and len(service.asked) == 2 and len(db.saved) == 2


def test_the_day_running_out_stops_the_pass_and_keeps_what_was_saved(auto):
    db = auto([row(A), row(B), row(C)])
    service = Service({A: FOUND, B: {"status": "UNAVAILABLE", "reason": "DAILY_CALL_LIMIT"}, C: FOUND})
    report = run_auto(service)
    assert report["stopped"] == "DAILY_CALL_LIMIT" and service.asked == [A, B] and len(db.saved) == 1


def test_no_calls_left_today_asks_nothing(auto):
    db = auto([row(A)], used=asking.NEW_LINE_DAILY_CAP)
    service = Service({A: FOUND})
    assert run_auto(service)["reason"] == "DAILY_CALL_LIMIT" and service.asked == [] and db.saved == []


def test_an_answer_that_concludes_nothing_is_not_saved_and_not_asked_again_today(auto):
    db = auto([row(A), row(B)])
    service = Service({A: {"status": "UNAVAILABLE", "reason": "BUSY"}, B: {"status": "AVAILABLE", "items": []}})
    report = run_auto(service)
    assert report["not_saved"] == 2 and db.saved == []
    assert run_auto(service)["reason"] == "NOTHING_DUE" and len(service.asked) == 2


def test_a_provider_or_database_failure_never_raises_and_keeps_earlier_results(auto):
    db = auto([row(A), row(B)])
    report = run_auto(Service({A: FOUND, B: RuntimeError("eBay is down")}))
    assert report == {"reason": "RuntimeError", "looked_up": 0} and [r[0] for r in db.saved] == [A]
    db = auto([row(A), row(B)], fail_save_for={A})
    assert run_auto(Service({A: FOUND, B: FOUND}))["reason"] == "RuntimeError" and db.saved == []


def test_the_bulk_hold_and_missing_credentials_ask_nothing(auto, monkeypatch):
    auto([row(A)])
    monkeypatch.setattr(asking, "_service", lambda *a: (_ for _ in ()).throw(AssertionError("must not build")))
    report = asyncio.run(asking.auto_pass(object(), SimpleNamespace(), ACTOR, clock=lambda: NOW))
    assert report["reason"] == "CREDENTIALS_REQUIRED"
    monkeypatch.setattr(asking, "operator_bulk_hold_requested", lambda: True)
    service = Service({A: FOUND})
    assert run_auto(service)["reason"] == "OPERATOR_BULK_HOLD" and service.asked == []


def test_one_pass_is_bounded_and_the_maintenance_pass_calls_it():
    assert asking.AUTO_MAX_EDITIONS <= 100 and asking.AUTO_TIMEOUT_SECONDS <= 600
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "await book_asking_auto_pass(pool,settings,actor)" in source
