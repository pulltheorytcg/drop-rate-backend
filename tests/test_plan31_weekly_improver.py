"""Plan 31: weekly improver plumbing: Search Console read, change log on card pages, price badge."""

from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import card_pages as cp
from app import price_badge as pb
from app import search_console as sc

ROOT = Path(__file__).parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261213235000_plan31_weekly_improver.sql"
NOW = datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc)


def _key() -> tuple[dict[str, str], object]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    return ({"client_email": "reader@example-project.iam.gserviceaccount.com", "private_key": pem,
             "private_key_id": "kid-1", "token_uri": "https://oauth2.googleapis.com/token"},
            private.public_key())


# --- Search Console -------------------------------------------------------------------------

def test_not_connected_without_a_key(monkeypatch):
    monkeypatch.delenv(sc.KEY_SETTING, raising=False)
    assert sc.service_account() is None and sc.connected() is False


def test_key_is_read_as_json_or_base64_and_bad_keys_are_ignored(monkeypatch):
    key, _ = _key()
    monkeypatch.setenv(sc.KEY_SETTING, json.dumps(key))
    assert sc.service_account()["client_email"] == key["client_email"]
    monkeypatch.setenv(sc.KEY_SETTING, base64.b64encode(json.dumps(key).encode()).decode())
    assert sc.service_account()["client_email"] == key["client_email"]
    for bad in ("not-a-key", "{}", json.dumps({"client_email": "x"})):
        monkeypatch.setenv(sc.KEY_SETTING, bad)
        assert sc.service_account() is None


def test_assertion_is_signed_for_read_only_search_console():
    key, public = _key()
    claims = jwt.decode(sc.signed_assertion(key, now=1_800_000_000), public, algorithms=["RS256"], options={"verify_iat": False, "verify_exp": False},
                        audience=key["token_uri"])
    assert claims["iss"] == key["client_email"]
    assert claims["scope"] == "https://www.googleapis.com/auth/webmasters.readonly"
    assert claims["exp"] - claims["iat"] == 3600


def test_window_skips_the_days_google_has_not_finished():
    start, end = sc.read_window(date(2026, 12, 13))
    assert end == date(2026, 12, 11) and start == date(2026, 12, 2)


def test_rows_are_mapped_with_page_totals_under_an_empty_query():
    api = [{"keys": ["2026-12-10", "https://droprate.co.uk/pages/card/x-op01-001-english"],
            "clicks": 2, "impressions": 40, "position": 7.123}, {"keys": ["2026-12-10"]}]
    assert sc.rows_from(api, with_query=False) == [{
        "day": "2026-12-10", "page": "https://droprate.co.uk/pages/card/x-op01-001-english", "query": "",
        "clicks": 2, "impressions": 40, "position": 7.12}]
    q = sc.rows_from([{"keys": ["2026-12-10", "https://droprate.co.uk/", "luffy op01 price uk"],
                       "clicks": 0, "impressions": 3, "position": 11}], with_query=True)
    assert q[0]["query"] == "luffy op01 price uk"


@pytest.mark.asyncio
async def test_read_and_store_without_a_key_touches_nothing(monkeypatch):
    monkeypatch.delenv(sc.KEY_SETTING, raising=False)
    assert await sc.read_and_store(object(), uuid4()) == {"status": "NOT_CONNECTED"}


@pytest.mark.asyncio
async def test_read_and_store_reads_both_levels_and_writes_through_the_private_function(monkeypatch):
    key, _ = _key()
    monkeypatch.setenv(sc.KEY_SETTING, json.dumps(key))
    monkeypatch.delenv(sc.SITE_SETTING, raising=False)
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            assert b"jwt-bearer" in request.content
            return httpx.Response(200, json={"access_token": "t0k"})
        assert request.headers["authorization"] == "Bearer t0k"
        assert "/sites/https%3A%2F%2Fdroprate.co.uk%2F/searchAnalytics/query" in str(request.url)
        body = json.loads(request.content)
        seen.append(body)
        keys = ["2026-12-10", "https://droprate.co.uk/pages/set/x"] + (["q"] if len(body["dimensions"]) == 3 else [])
        return httpx.Response(200, json={"rows": [{"keys": keys, "clicks": 1, "impressions": 9, "position": 5}]})

    calls = []

    class Conn:
        async def fetchval(self, query, *args):
            calls.append((query, args))
            return len(json.loads(args[0]))

    @asynccontextmanager
    async def fake_connection(pool, user_id, request_id, **kw):
        assert not kw.get("readonly_snapshot")
        yield Conn()

    monkeypatch.setattr(sc, "user_connection", fake_connection)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await sc.read_and_store(object(), uuid4(), today=date(2026, 12, 13), http=http)
    assert result["status"] == "OK" and result["rows"] == 2 and result["written"] == 2
    assert [b["dimensions"] for b in seen] == [["date", "page"], ["date", "page", "query"]]
    assert all(b["dataState"] == "final" and b["endDate"] == "2026-12-11" for b in seen)
    assert "tcg_private.record_search_console_rows" in calls[0][0]


@pytest.mark.asyncio
async def test_a_service_account_not_added_to_the_property_is_reported_plainly(monkeypatch):
    key, _ = _key()
    monkeypatch.setenv(sc.KEY_SETTING, json.dumps(key))

    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(403, json={"error": {"message": "User does not have sufficient permission"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(sc.NotConnected, match="not a user"):
            await sc.read_and_store(object(), uuid4(), http=http)


# --- Change log applied by the nightly card-page job -------------------------------------------

BUILT = {"seo_title": "Monkey D. Luffy OP01-024 English UK Price £3.20 | Drop Rate",
         "seo_description": "Monkey D. Luffy OP01-024 is a Super Rare card. UK price: £3.20.",
         "intro": "Monkey D. Luffy OP01-024 is a Super Rare card. UK price: £3.20.",
         "price_gbp": "3.20", "noindex": "false"}


def test_title_change_gets_the_suffix_and_keeps_to_70_characters():
    assert cp.checked_override("seo_title", "Luffy OP01-024 Price UK £3.20", BUILT) == \
        "Luffy OP01-024 Price UK £3.20 | Drop Rate"
    assert cp.checked_override("seo_title", "x" * 70, BUILT) is None
    assert cp.checked_override("seo_title", "Luffy", BUILT) is None


def test_a_change_may_never_show_a_price_the_page_does_not():
    assert cp.checked_override("seo_title", "Luffy OP01-024 now only £1.00", BUILT) is None
    assert cp.checked_override("seo_description", "Buy Monkey D. Luffy OP01-024 in the UK for £ 3.20, "
                                                  "tracked Royal Mail and 14-day returns.", BUILT) is not None


def test_description_limits_and_unknown_fields():
    assert cp.checked_override("seo_description", "too short", BUILT) is None
    assert cp.checked_override("seo_description", "y" * 321, BUILT) is None
    assert cp.checked_override("price_gbp", "1.00", BUILT) is None


def test_related_row_takes_known_card_pages_only():
    gids = {"a-op01-001-english": "gid://shopify/Metaobject/1", "b-op01-002-english": "gid://shopify/Metaobject/2"}
    value = json.dumps(["b-op01-002-english", "missing-card", "a-op01-001-english", "b-op01-002-english"])
    assert json.loads(cp.checked_override("related", value, BUILT, gids.get)) == [
        "gid://shopify/Metaobject/2", "gid://shopify/Metaobject/1"]
    assert cp.checked_override("related", json.dumps(["missing-card"]), BUILT, gids.get) is None
    assert cp.checked_override("related", "not json", BUILT, gids.get) is None


def test_overrides_change_the_digest_so_the_page_is_rewritten_and_bad_ones_are_counted():
    built = cp._with_digest(dict(BUILT), NOW)
    counts: dict = {}
    out = cp.with_overrides(built, {"seo_title": "Luffy OP01-024 UK Price £3.20",
                                    "seo_description": "short"}, now=NOW, counts=counts)
    assert out["seo_title"] == "Luffy OP01-024 UK Price £3.20 | Drop Rate"
    assert out["seo_description"] == BUILT["seo_description"]
    assert out["data_digest"] != built["data_digest"]
    assert counts == {"overrides_applied": 1, "overrides_rejected": 1}
    assert cp.with_overrides(built, None, now=NOW) == built


def test_override_map_keeps_only_allowed_fields_per_page_type():
    raw = json.dumps([{"kind": "card", "handle": "h", "field": "seo_title", "value": "T"},
                      {"kind": "card_set", "handle": "s", "field": "related", "value": "[]"},
                      {"kind": "card", "handle": "h", "field": "price_gbp", "value": "1"}])
    assert cp.override_map(raw) == {("card", "h"): {"seo_title": "T"}}


@pytest.mark.asyncio
async def test_unreadable_change_log_never_stops_the_nightly_pass(monkeypatch):
    @asynccontextmanager
    async def broken(*args, **kwargs):
        raise RuntimeError("function does not exist yet")
        yield  # pragma: no cover

    monkeypatch.setattr(cp, "user_connection", broken)
    assert await cp.load_overrides(object(), uuid4()) == {}


# --- Price badge ------------------------------------------------------------------------------

def _node(price="12.5", noindex="false"):
    return {"metaobjectByHandle": {"handle": "shanks-op09-004-english",
                                   "title": {"value": "Shanks OP09-004 English"},
                                   "price": {"value": price}, "checked": {"value": "2026-12-13"},
                                   "noindex": {"value": noindex}}}


def test_badge_shows_the_card_page_price_or_none_at_all():
    assert pb.card_from(_node())["price"] == "£12.50"
    assert pb.card_from(_node(price=""))["price"] == ""
    assert pb.card_from(_node(noindex="true"))["price"] == ""
    assert pb.card_from({"metaobjectByHandle": None}) is None
    svg = pb.badge_svg(pb.card_from(_node(price="")))
    assert "see UK price" in svg and "£" not in svg


def test_badge_escapes_titles_and_links_to_the_card_page():
    card = {"handle": "x-op01-001-english", "title": 'Bad "<script>" & co', "price": "£1.00", "checked": ""}
    svg = pb.badge_svg(card)
    assert "<script>" not in svg and "&lt;script&gt;" in svg
    code = pb.snippet(card)
    assert 'href="https://droprate.co.uk/pages/card/x-op01-001-english"' in code
    assert 'src="https://app.droprate.co.uk/api/v1/public/badge/x-op01-001-english.svg"' in code


def _app(monkeypatch):
    monkeypatch.setenv("TCG_DATABASE_URL", "postgres://example:example@localhost/example")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://project.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-public-value")
    from app.main import create_app
    from app.settings import get_settings
    get_settings.cache_clear()
    return create_app()


@pytest.fixture(autouse=True)
def _clear():
    pb._cache.clear()
    yield
    pb._cache.clear()
    from app.settings import get_settings
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_badge_routes_answer_with_a_public_cache_and_404_for_unknown_cards(monkeypatch):
    app = _app(monkeypatch)

    async def fake_lookup(handle, settings):
        return pb.card_from(_node()) if handle == "shanks-op09-004-english" else None

    monkeypatch.setattr(pb, "lookup", fake_lookup)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.droprate.co.uk") as c:
        svg = await c.get("/api/v1/public/badge/shanks-op09-004-english.svg")
        page = await c.get("/api/v1/public/badge/shanks-op09-004-english")
        missing = await c.get("/api/v1/public/badge/no-such-card.svg")
        bad = await c.get("/api/v1/public/badge/..%2Fetc.svg")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
    assert svg.headers["cache-control"] == "public, max-age=21600"
    assert "£12.50" in svg.text
    assert page.status_code == 200 and "noindex" in page.text and "&lt;a href=" in page.text
    assert missing.status_code == 404 and bad.status_code == 404


@pytest.mark.asyncio
async def test_badge_switch_off_answers_404(monkeypatch):
    app = _app(monkeypatch)
    monkeypatch.setenv(pb.SWITCH, "false")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.droprate.co.uk") as c:
        r = await c.get("/api/v1/public/badge/shanks-op09-004-english.svg")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_search_console_panel_is_founders_only(monkeypatch):
    app = _app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.droprate.co.uk") as c:
        r = await c.get("/api/v1/founder/search-console")
        p = await c.post("/api/v1/founder/search-console/refresh")
    assert r.status_code == 401 and p.status_code == 401


# --- Migration --------------------------------------------------------------------------------

def test_migration_keeps_both_tables_private_and_the_improver_functions_ungranted():
    sql = MIGRATION.read_text(encoding="utf-8")
    for table in ("tcg.search_console_rows", "tcg.seo_page_changes"):
        assert f"alter table {table} force row level security" in sql
        assert f"revoke all on {table} from public, anon, authenticated, service_role, tcg_api" in sql
    granted = {line.split("function ")[1].split("(")[0] for line in sql.splitlines() if line.startswith("grant execute")}
    assert granted == {"tcg_private.record_search_console_rows", "tcg_private.seo_page_overrides",
                       "tcg_private.search_console_report"}
    assert "Founders only" in sql
    # The improver may only touch titles, descriptions and the related row: never prices or pictures.
    assert "field in ('seo_title', 'seo_description', 'related')" in sql
    assert "delete from" not in sql.lower()
