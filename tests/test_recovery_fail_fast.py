"""Plan 17 WP-B: a slow or restarted database gives quick, clear answers.

On 29 Nov 2026 the production database restarted mid-test. Requests then
queued for a connection with no limit and long endpoints had no deadline, so
scans, "Add to collection" and sign-in hung for minutes.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from app import db, recognition
from app.request_deadlines import DEADLINES, REQUEST_TOO_SLOW, request_deadline_seconds

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"


class Connection:
    def __init__(self):
        self.executed = []

    @asynccontextmanager
    async def transaction(self, **options):
        self.executed.append(("begin", options))
        yield

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


class Acquire:
    """Stand-in for asyncpg's acquire context: waits ``delay`` before handing over."""

    def __init__(self, pool, delay):
        self.pool, self.delay = pool, delay

    async def __aenter__(self):
        await asyncio.sleep(self.delay)
        self.pool.out += 1
        return self.pool.connection

    async def __aexit__(self, *exc):
        self.pool.out -= 1
        self.pool.released += 1
        return False


class Pool:
    def __init__(self, delay=0.0):
        self.delay, self.out, self.released, self.connection = delay, 0, 0, Connection()

    def acquire(self):
        return Acquire(self, self.delay)


@pytest.mark.asyncio
async def test_no_free_connection_is_answered_busy_within_the_limit(monkeypatch):
    monkeypatch.setenv("TCG_DB_ACQUIRE_TIMEOUT_SECONDS", "0.05")
    pool = Pool(delay=5)
    started = asyncio.get_running_loop().time()
    with pytest.raises(db.DatabaseBusy) as caught:
        async with db.user_connection(pool, uuid4(), "req"):
            raise AssertionError("no connection should have been handed over")
    assert asyncio.get_running_loop().time() - started < 1
    assert str(caught.value) == db.DATABASE_BUSY
    assert pool.out == 0


@pytest.mark.asyncio
async def test_connection_is_released_on_success_error_and_cancellation():
    pool = Pool()
    user = uuid4()
    async with db.user_connection(pool, user, "req-1") as connection:
        assert connection is pool.connection
    assert (pool.out, pool.released) == (0, 1)
    assert ("select set_config('tcg.user_id', $1, true)", (str(user),)) in connection.executed

    with pytest.raises(RuntimeError):
        async with db.user_connection(pool, user, "req-2"):
            raise RuntimeError("handler failed")
    assert (pool.out, pool.released) == (0, 2)

    async def hang():
        async with db.user_connection(pool, user, "req-3"):
            await asyncio.sleep(30)

    task = asyncio.create_task(hang())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (pool.out, pool.released) == (0, 3)


@pytest.mark.parametrize("value,expected", [(None, 10.0), ("3", 3.0), ("nonsense", 10.0), ("0", 10.0),
                                            ("-1", 10.0), ("600", 10.0)])
def test_acquire_timeout_setting_is_bounded(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("TCG_DB_ACQUIRE_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("TCG_DB_ACQUIRE_TIMEOUT_SECONDS", value)
    assert db.acquire_timeout_seconds() == expected


def test_deadlines_cover_what_a_person_waits_on_and_nothing_else():
    assert request_deadline_seconds("POST", "/api/v1/recognition/resolve") == 55
    assert request_deadline_seconds("post", "/api/v1/public/owner-session") == 15
    assert request_deadline_seconds("POST", "/api/v1/owner/recognition-intake/") == 20
    assert request_deadline_seconds("GET", "/api/v1/catalogue-browser/products") == 12
    # Webhooks, uploads, admin jobs and everything else keep running to completion.
    for method, path in [("POST", "/api/v1/shopify/webhooks/orders/paid"), ("POST", "/api/v1/stripe/webhooks"),
                         ("GET", "/api/v1/recognition/resolve"), ("POST", "/api/v1/owner/inventory/x/photo/upload"),
                         ("GET", "/health/ready"), ("POST", "/api/v1/stripe/payouts/x/execute")]:
        assert request_deadline_seconds(method, path) is None
    # Each server deadline is below the phone's own timeout for that call.
    assert DEADLINES[("POST", "/api/v1/recognition/resolve")] < 70
    assert DEADLINES[("POST", "/api/v1/owner/books/recognize")] < 100
    assert all(0 < seconds <= 90 for seconds in DEADLINES.values())


def test_every_deadline_path_is_a_real_route():
    declared = {
        ("POST", "/api/v1/recognition/resolve"): ("recognition.py", 'prefix="/api/v1/recognition"', '@router.post("/resolve")'),
        ("POST", "/api/v1/grading-certificates/scan"): ("grading_certificates.py", 'prefix="/api/v1/grading-certificates"', '@router.post("/scan")'),
        ("POST", "/api/v1/owner/books/recognize"): ("book_recognition.py", 'prefix="/api/v1/owner/books"', '@router.post("/recognize")'),
        ("POST", "/api/v1/owner/recognition-intake"): ("owner_portal_api.py", 'prefix="/api/v1/owner"', '@router.post("/recognition-intake"'),
        ("POST", "/api/v1/public/owner-session"): ("owner_login.py", '@router.post("/api/v1/public/owner-session")', "owner-session"),
        ("GET", "/api/v1/catalogue-browser/products"): ("catalogue_browser.py", 'prefix="/api/v1/catalogue-browser"', '@router.get("/products")'),
        ("GET", "/api/v1/access/me"): ("access_control.py", 'prefix="/api/v1/access"', '@router.get("/me")'),
    }
    assert set(declared) == set(DEADLINES)
    for (file_name, prefix, route) in declared.values():
        source = (APP / file_name).read_text(encoding="utf-8")
        assert prefix in source and route in source, (file_name, route)


def test_middleware_answers_busy_and_too_slow_in_plain_words():
    source = (APP / "main.py").read_text(encoding="utf-8")
    block = source[source.index("async def request_context("):]
    assert "async with asyncio.timeout(deadline):" in block
    busy = block.index("except DatabaseBusy as exc:")
    slow = block.index("except TimeoutError:")
    generic = block.index("except Exception as exc:")
    assert busy < generic and slow < generic
    assert "status_code=503" in block[busy:slow] and "status_code=504" in block[slow:generic]
    assert REQUEST_TOO_SLOW == "That took too long. Please try again."


@pytest.mark.asyncio
async def test_abandoned_scans_are_closed_for_this_owner_only():
    connection = Connection()
    owner = uuid4()
    await recognition.close_abandoned_runs(connection, owner)
    sql, args = connection.executed[-1]
    assert "where owner_id=$1 and status in ('OBSERVING','CANDIDATES_READY')" in sql
    assert "created_at < now() - make_interval(mins => $4)" in sql
    assert "status='FAILED',decision='FAILED',error_code='ABANDONED'" in sql
    assert "completed_at=clock_timestamp()" in sql  # the table's CHECK needs it for FAILED
    assert args == (owner, recognition.ABANDONED_DETAIL, json.dumps([recognition.ABANDONED_DETAIL]), 2)


@pytest.mark.asyncio
async def test_a_failed_cleanup_never_blocks_a_new_scan():
    class Broken(Connection):
        async def execute(self, sql, *args):
            raise asyncpg.PostgresError("cleanup failed")

    await recognition.close_abandoned_runs(Broken(), uuid4())  # must not raise


def test_cleanup_runs_before_the_duplicate_scan_check():
    source = (APP / "recognition.py").read_text(encoding="utf-8")
    body = source[source.index("async def recognize_card("):]
    assert body.index("await close_abandoned_runs(connection, owner_id)") < body.index(
        "An identical recognition run is already in progress")


def test_sign_in_page_has_its_own_timeout():
    js = (APP / "static" / "app.js").read_text(encoding="utf-8")
    subprocess.run(["node", "--check", str(APP / "static" / "app.js")], check=True)
    assert "signal:AbortSignal.timeout(20000)" in js
    assert "Sign-in is taking too long. Please try again in a moment." in js
