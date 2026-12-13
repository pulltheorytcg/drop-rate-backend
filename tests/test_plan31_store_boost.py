"""Plan 31: "Want this card" from the store's card pages (store_boost.py, boost.js, migration)."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import asyncpg
import httpx
import pytest

from app.store_boost import visitor_key

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "backend" / "app" / "static" / "store" / "boost.js"
MIGRATION = ROOT / "database" / "migrations" / "20261213190000_store_card_wants.sql"
STORE = "https://droprate.co.uk"


class FakeConnection:
    def __init__(self, *, value=3, failure: Exception | None = None):
        self.value = value
        self.failure = failure
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        if self.failure:
            raise self.failure
        return self.value


class FakePool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return self.connection


def make_app(monkeypatch, *, secret: str | None = "test-shopify-secret", connection=None):
    monkeypatch.setenv("TCG_DATABASE_URL", "postgres://example:example@localhost/example")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://project.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-public-value")
    monkeypatch.setenv("TCG_SHOPIFY_SHOP_DOMAIN", "drop-rate-test.myshopify.com")
    if secret:
        monkeypatch.setenv("TCG_SHOPIFY_CLIENT_SECRET", secret)
    else:
        monkeypatch.delenv("TCG_SHOPIFY_CLIENT_SECRET", raising=False)
        monkeypatch.delenv("TCG_AUTOMATION_COMMAND_SECRET", raising=False)
    from app.main import create_app
    from app.settings import get_settings

    get_settings.cache_clear()
    app = create_app()
    connection = connection or FakeConnection()
    app.state.db_pool = FakePool(connection)
    return app, connection


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.droprate.co.uk")


@pytest.fixture(autouse=True)
def _clear_settings():
    yield
    from app.settings import get_settings
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_want_records_through_the_private_function_with_a_hashed_visitor(monkeypatch):
    app, connection = make_app(monkeypatch)
    async with client(app) as c:
        r = await c.post("/api/v1/public/store/want", json={"card": " Shanks-ST16-004-Japanese "},
                         headers={"Origin": STORE, "X-Forwarded-For": "203.0.113.9, 10.0.0.1",
                                  "User-Agent": "test-browser"})
    assert r.status_code == 200
    assert r.json() == {"status": "recorded", "wants": 3}
    assert r.headers["access-control-allow-origin"] == STORE
    query, args = connection.calls[0]
    assert "tcg_private.record_store_card_want" in query
    assert args[0] == "shanks-st16-004-japanese"
    assert args[1] == visitor_key("test-shopify-secret", "203.0.113.9", "test-browser", date.today())
    assert "203.0.113.9" not in args[1]
    assert len(args[1]) == 64


def test_visitor_key_changes_by_day_and_connection_and_needs_the_secret():
    day = date(2026, 12, 13)
    base = visitor_key("s", "203.0.113.9", "ua", day)
    assert base == visitor_key("s", "203.0.113.9", "ua", day)
    assert base != visitor_key("s", "203.0.113.9", "ua", date(2026, 12, 14))
    assert base != visitor_key("s", "203.0.113.10", "ua", day)
    assert base != visitor_key("other", "203.0.113.9", "ua", day)


@pytest.mark.asyncio
async def test_honeypot_answers_the_same_and_writes_nothing(monkeypatch):
    app, connection = make_app(monkeypatch)
    async with client(app) as c:
        r = await c.post("/api/v1/public/store/want", json={"card": "shanks-st16-004-japanese", "website": "x"},
                         headers={"Origin": STORE})
    assert r.status_code == 200
    assert connection.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("card", ["../etc", "Shanks ST16", "-bad-", "a", "x" * 201, "shanks_st16"])
async def test_bad_handles_are_refused_before_the_database(monkeypatch, card):
    app, connection = make_app(monkeypatch)
    async with client(app) as c:
        r = await c.post("/api/v1/public/store/want", json={"card": card}, headers={"Origin": STORE})
    assert r.status_code == 422
    assert connection.calls == []


@pytest.mark.asyncio
async def test_database_failure_is_a_503_with_cors_and_no_detail_leak(monkeypatch):
    app, _ = make_app(monkeypatch, connection=FakeConnection(failure=asyncpg.PostgresError("row value leak")))
    async with client(app) as c:
        r = await c.post("/api/v1/public/store/want", json={"card": "shanks-st16-004-japanese"},
                         headers={"Origin": STORE})
        g = await c.get("/api/v1/public/store/card/shanks-st16-004-japanese", headers={"Origin": STORE})
    assert r.status_code == 503 and g.status_code == 503
    assert "leak" not in r.text and "leak" not in g.text
    assert r.headers["access-control-allow-origin"] == STORE


@pytest.mark.asyncio
async def test_no_secret_fails_closed(monkeypatch):
    app, connection = make_app(monkeypatch, secret=None)
    async with client(app) as c:
        r = await c.post("/api/v1/public/store/want", json={"card": "shanks-st16-004-japanese"},
                         headers={"Origin": STORE})
    assert r.status_code == 503
    assert connection.calls == []


@pytest.mark.asyncio
async def test_card_count_and_preflight_only_share_with_the_store(monkeypatch):
    app, connection = make_app(monkeypatch, connection=FakeConnection(value=None))
    async with client(app) as c:
        g = await c.get("/api/v1/public/store/card/shanks-st16-004-japanese", headers={"Origin": STORE})
        pre = await c.options("/api/v1/public/store/want", headers={
            "Origin": "https://drop-rate-test.myshopify.com", "Access-Control-Request-Method": "POST"})
        foreign = await c.options("/api/v1/public/store/want", headers={
            "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert g.status_code == 200 and g.json() == {"card": "shanks-st16-004-japanese", "wants": 0}
    assert "tcg_private.store_card_want_count" in connection.calls[0][0]
    assert pre.status_code == 204
    assert pre.headers["access-control-allow-origin"] == "https://drop-rate-test.myshopify.com"
    assert "access-control-allow-origin" not in foreign.headers


def test_script_sets_no_cookies_or_storage_and_fails_quietly():
    js = SCRIPT.read_text(encoding="utf-8")
    assert "https://app.droprate.co.uk/api/v1/public/store" in js
    assert "credentials: 'omit'" in js
    for forbidden in ("document.cookie", "localStorage", "sessionStorage", "eval(", "innerHTML"):
        assert forbidden not in js
    assert "data-dr-slot=\"want\"" in js


def test_migration_keeps_wants_private_and_capped():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "force row level security" in sql
    assert "revoke all on tcg.store_card_wants from public, anon, authenticated, service_role, tcg_api" in sql
    assert "grant execute on function tcg_private.record_store_card_want(text, text) to tcg_api" in sql
    assert "v_today_count < 60" in sql
    assert "on conflict (card_handle, visitor_key, wanted_on) do nothing" in sql
    for personal in ("email", " ip ", "ip_address", "cookie text"):
        assert personal not in sql.split("begin;", 1)[1]


def test_script_links_products_to_their_card_page_and_states_the_free_postage_rule():
    js = SCRIPT.read_text(encoding="utf-8")
    assert "var FREE_POSTAGE_PENCE = 5000;" in js  # Royal Mail Tracked 48 is free from £50 (13 Dec)
    # Links Google must read are server-rendered, never injected by the script (owner limit, 13 Dec).
    code = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    assert "/pages/card/" not in code and "createElement('a')" not in code and "el('a'" not in code
    assert "get('/cart.js'" in js


def test_script_has_a_hard_timeout_and_waits_for_the_switch():
    js = SCRIPT.read_text(encoding="utf-8")
    assert "var TIMEOUT_MS = 3000;" in js and "controller.abort()" in js
    assert js.count("fetch(") == 1  # every request goes through the timed helper
    assert "config.enabled === true" in js
    code = re.sub(r"/\*.*?\*/", "", js, flags=re.S).replace("total_price", "")
    for forbidden in ("/cart/add", "/cart/change", "/cart/update", "checkout", "price"):
        assert forbidden not in code


def test_switch_reads_off_only_when_set_off(monkeypatch):
    from app import store_boost as sb
    monkeypatch.delenv("TCG_STORE_BOOST_ENABLED", raising=False)
    assert sb.boost_enabled() is True
    for off in ("false", "0", "off", "No"):
        monkeypatch.setenv("TCG_STORE_BOOST_ENABLED", off)
        assert sb.boost_enabled() is False


@pytest.mark.asyncio
async def test_switched_off_the_script_shows_nothing_and_wants_are_refused(monkeypatch):
    monkeypatch.setenv("TCG_STORE_BOOST_ENABLED", "false")
    app, connection = make_app(monkeypatch)
    async with client(app) as c:
        cfg = await c.get("/api/v1/public/store/config", headers={"Origin": STORE})
        want = await c.post("/api/v1/public/store/want", json={"card": "shanks-st16-004-japanese"},
                            headers={"Origin": STORE})
    assert cfg.json() == {"enabled": False, "features": {"want": False, "postage": False, "badge": False}}
    assert want.status_code == 404 and connection.calls == []
