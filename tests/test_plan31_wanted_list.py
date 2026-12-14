"""Plan 31 engine 2: the wanted list (card_demand.py, the card-view count, the app and store pieces, migration)."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from app import card_demand as cd

ROOT = Path(__file__).parents[1]
MIGRATIONS = ROOT / "database" / "migrations"
MIGRATION = MIGRATIONS / "20261214020000_card_demand_wanted_list.sql"
STATIC = ROOT / "backend" / "app" / "static"
STORE = "https://droprate.co.uk"
NOW = datetime(2026, 12, 13, 23, 0, tzinfo=timezone.utc)
CAT_A, CAT_B = uuid4(), uuid4()


# --- scoring --------------------------------------------------------------------

def test_score_weights_and_plain_reasons():
    total, reasons = cd.score(wants=2, views=3, searches=0.5, sold_out=1, change_pct=25.0)
    assert total == 2 * 5 + 3 + 1.5 + 4 + 2.5
    assert reasons == ["2 buyers pressed “Want this card”", "3 visits to its page with none in stock",
                       "Searched for in our store", "Sold out in our store (1 sold)", "UK price up 25%"]


def test_no_signal_no_score_and_small_or_falling_moves_do_not_count():
    assert cd.score() == (0.0, [])
    assert cd.score(change_pct=9.9) == (0.0, [])
    assert cd.score(change_pct=-40.0) == (0.0, [])
    assert cd.score(change_pct=500.0)[0] == cd.RISE_MAX


def test_rank_prefers_dearer_cards_but_softly_and_never_ranks_zero_demand():
    assert cd.rank(0, 50000) == 0
    assert cd.rank(5, 5000) > cd.rank(5, 200) > 0
    assert cd.rank(5, 5000) < 25 * cd.rank(5, 200)


def test_price_change_needs_both_prices():
    assert cd.price_change_pct(1200, 1000) == 20.0
    assert cd.price_change_pct(None, 1000) is None and cd.price_change_pct(1000, 0) is None


def _card(key, name, number, price=None, stock=(), language="English", set_name="Romance Dawn [OP-01]"):
    return {"key": key, "provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": language,
            "provider_id": number, "name": name, "name_en": name, "number": number, "set_name_en": set_name,
            "price": {"market_value_minor": price, "label": "eBay asking · 4 sellers"} if price else {},
            "stock": list(stock)}


def test_searches_without_a_click_are_shared_over_matching_cards_we_do_not_hold():
    cards = [_card("a", "Monkey.D.Luffy", "OP01-024", 900), _card("b", "Monkey.D.Luffy", "OP05-119", 4000),
             _card("c", "Monkey.D.Luffy", "ST01-001", 100, stock=["gid://shopify/Product/1"]),
             _card("d", "Roronoa Zoro", "OP01-025", 500), _card("e", "Monkey.D.Luffy", "OP09-001")]
    shares, unmatched = cd.search_shares([{"term": "Luffy", "searches": 3, "clicks": 1},
                                          {"term": "charizard", "searches": 1, "clicks": 0},
                                          {"term": "zoro", "searches": 2, "clicks": 2},
                                          {"term": "op05-119", "searches": 1, "clicks": 0}], cards)
    assert shares == {"a": 1.0, "b": 2.0}           # 2 missed over 2 Luffys; op05-119 adds 1 to b; c in stock, e unpriced
    assert unmatched == [{"term": "charizard", "missed": 1.0}]


def test_a_broad_term_goes_to_the_dearest_matches_only():
    cards = [_card(str(i), "Luffy", f"OP01-{i:03d}", 100 + i) for i in range(40)]
    shares, _ = cd.search_shares([{"term": "luffy", "searches": 30, "clicks": 0}], cards)
    assert len(shares) == cd.MAX_SEARCH_MATCHES and "39" in shares and "0" not in shares


# --- building rows from our data (fake database) --------------------------------

class Conn:
    def __init__(self, *, wants=None, views=None, past=None, sold=None, asking=None):
        self.wants, self.views, self.past = wants or {}, views or {}, past or {}
        self.sold, self.asking = sold or [], asking or []
        self.writes = []

    async def fetch(self, sql, *args):
        if sql is cd.CATALOGUE_IDS_SQL:
            return [{"system_code": "ONE_PIECE_CARD_GAME", "language": "English", "provider_id": "OP01-024",
                     "ids": [CAT_A]},
                    {"system_code": "ONE_PIECE_CARD_GAME", "language": "Japanese", "provider_id": "OP01-024",
                     "ids": [CAT_B]}]
        if sql is cd.SOLD_SQL:
            return self.sold
        if sql is cd.ASKING_MOVE_SQL:
            return self.asking
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if "store_card_signal_counts" in sql:
            return json.dumps({"wants": self.wants, "views": self.views})
        if "card_demand_past_prices" in sql:
            return self.past
        if "store_card_demand" in sql:
            self.writes.append(json.loads(args[0]))
            return len(self.writes[-1])
        raise AssertionError(sql)


def _batch(monkeypatch, cards):
    async def load_batch(connection, *, now, scope=None):
        return {"sets": [], "cards": cards}
    monkeypatch.setattr(cd.card_pages, "load_batch", load_batch)


def test_rows_join_every_signal_to_the_right_printing(monkeypatch):
    en = _card("Punk Records|ONE_PIECE_CARD_GAME|English|OP01-024", "Monkey.D.Luffy", "OP01-024", 2500)
    en["provider_id"] = "OP01-024"
    en["handle_legacy"] = "old-luffy-handle"
    jp = _card("Punk Records|ONE_PIECE_CARD_GAME|Japanese|OP01-024", "Monkey.D.Luffy", "OP01-024", 900,
               stock=["gid://shopify/Product/9"], language="Japanese")
    _batch(monkeypatch, [en, jp])
    handle = cd.card_pages.card_handle(en)
    jp_handle = cd.card_pages.card_handle(jp)
    conn = Conn(wants={handle: 1, "old-luffy-handle": 1, jp_handle: 4}, views={handle: 2, jp_handle: 9},
                sold=[{"system_code": "ONE_PIECE_CARD_GAME", "language": "English", "provider_id": "OP01-024", "sold": 2},
                      {"system_code": "ONE_PIECE_CARD_GAME", "language": "Japanese", "provider_id": "OP01-024", "sold": 1}],
                asking=[{"system_code": "ONE_PIECE_CARD_GAME", "language": "English", "provider_id": "OP01-024",
                         "then_minor": 2000, "now_minor": 2500}])
    shop = {"terms": [{"term": "luffy", "searches": 2, "clicks": 0}], "landings": {handle: 5}, "pages": {jp_handle}}
    rows = {r["language"]: r for r in asyncio.run(cd.build_rows(conn, shop, now=NOW))["rows"]}
    a, b = rows["English"], rows["Japanese"]
    assert a["catalogue_ids"] == [str(CAT_A)] and b["catalogue_ids"] == [str(CAT_B)]
    assert a["wants"] == 2                      # the page's current and earlier address both count
    assert a["views"] == 5                      # Shopify's landings when higher than our own count
    assert a["sold_out"] == 2 and a["searches"] == 2.0 and a["price_change_pct"] == 25.0
    assert a["demand_score"] == 2 * 5 + 5 + 6 + 8 + 2.5 and a["rank_score"] > a["demand_score"]
    assert b["in_stock"] and b["views"] == 0 and b["sold_out"] == 0 and b["searches"] == 0
    assert b["wants"] == 4                      # wants still recorded on a stocked card (wants more copies)
    assert a["card_handle"] is None and b["card_handle"] == jp_handle   # links only to pages that exist


def test_links_only_to_existing_pages_current_address_first():
    assert cd.page_handle(["new", "old"], {"old", "new"}) == "new"
    assert cd.page_handle(["new", "old"], {"old"}) == "old"
    assert cd.page_handle(["new"], set()) is None and cd.page_handle(["new"], None) is None


def test_own_price_points_give_movement_when_ebay_history_has_none(monkeypatch):
    card = _card("k1", "Nami", "OP01-016", 1300)
    _batch(monkeypatch, [card])
    rows = asyncio.run(cd.build_rows(Conn(past={"k1": 1000}), {}, now=NOW))["rows"]
    assert rows[0]["price_change_pct"] == 30.0 and rows[0]["demand_score"] == 3.0


@asynccontextmanager
async def _fake_user_connection(conn):
    yield conn


def test_dry_run_writes_nothing_and_apply_writes_once(monkeypatch):
    card = _card("k1", "Nami", "OP01-016", 1300)
    _batch(monkeypatch, [card])
    conn = Conn(wants={cd.card_pages.card_handle(card): 1})
    monkeypatch.setattr(cd, "user_connection", lambda *a, **k: _fake_user_connection(conn))
    dry = asyncio.run(cd.run_pass(None, None, uuid4(), apply=False, now=NOW))
    assert dry["mode"] == "DRY_RUN" and dry["wanted"] == 1 and conn.writes == []
    assert dry["shopify_analytics"] == "UNAVAILABLE"
    done = asyncio.run(cd.run_pass(None, None, uuid4(), apply=True, now=NOW))
    assert done["written"] == 1 and len(conn.writes) == 1 and conn.writes[0][0]["card_key"] == "k1"
    assert done["store_list"] == "NO_SHOPIFY"


def test_summary_keeps_cheap_and_stocked_cards_off_the_list():
    rows = [{"card_key": "x", "in_stock": False, "demand_score": 5, "price_minor": 99, "rank_score": 5,
             "wants": 1, "views": 0, "searches": 0, "sold_out": 0, "price_change_pct": None, "name": "x",
             "card_number": "1", "language": "English", "reasons": []},
            {"card_key": "y", "in_stock": True, "demand_score": 5, "price_minor": 900, "rank_score": 5,
             "wants": 1, "views": 0, "searches": 0, "sold_out": 0, "price_change_pct": None, "name": "y",
             "card_number": "2", "language": "English", "reasons": []}]
    assert cd.summary(rows, {}, [])["wanted"] == 0


class Shop:
    def __init__(self, fail=False):
        self.fail = fail

    @asynccontextmanager
    async def session(self):
        yield self

    async def graphql(self, *, query, variables=None):
        if self.fail:
            raise RuntimeError("down")
        if "type" in variables:
            return {"metaobjects": {"nodes": [{"handle": "nami-op01-016-english", "id": "gid://1", "field": None}],
                                    "pageInfo": {"hasNextPage": False}}}
        q = variables["q"]
        if q.startswith("FROM search_queries"):
            rows = [{"search_query": "luffy", "search_queries": "3", "search_queries_with_clicks": "1"}]
        else:
            rows = [{"landing_page_path": "/pages/card/nami-op01-016-english", "sessions": "2"},
                    {"landing_page_path": "/", "sessions": "70"}]
        return {"shopifyqlQuery": {"tableData": {"rows": rows}, "parseErrors": []}}


def test_shop_signals_read_searches_and_card_landings_and_never_raise():
    out = asyncio.run(cd.shop_signals(Shop()))
    assert out["status"] == "OK" and out["terms"] == [{"term": "luffy", "searches": 3.0, "clicks": 1.0}]
    assert out["landings"] == {"nami-op01-016-english": 2}
    assert out["pages"] == {"nami-op01-016-english"}
    assert asyncio.run(cd.shop_signals(Shop(fail=True)))["status"] == "UNAVAILABLE"
    assert asyncio.run(cd.shop_signals(None))["status"] == "UNAVAILABLE"


# --- routes -----------------------------------------------------------------------

class ValConn:
    def __init__(self, value=None, failure=None):
        self.value, self.failure, self.calls = value, failure, []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if self.failure:
            raise self.failure
        return self.value

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        if self.failure:
            raise self.failure


def _req():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)))


def test_scan_check_answers_a_short_note_and_never_fails(monkeypatch):
    user = SimpleNamespace(user_id=uuid4())
    found = {"price_minor": 2500, "price_label": "eBay asking · 4 sellers", "reasons": ["Sold out in our store (1 sold)"]}
    monkeypatch.setattr(cd, "user_connection", lambda *a, **k: _fake_user_connection(ValConn(json.dumps(found))))
    answer = asyncio.run(cd.wanted_check(_req(), user, CAT_A))
    assert answer == {"wanted": True, "note": "Buyers are looking for this one", "price_minor": 2500,
                      "price_label": "eBay asking · 4 sellers", "reasons": ["Sold out in our store (1 sold)"]}
    monkeypatch.setattr(cd, "user_connection", lambda *a, **k: _fake_user_connection(ValConn(None)))
    assert asyncio.run(cd.wanted_check(_req(), user, CAT_A)) == {"wanted": False}
    monkeypatch.setattr(cd, "user_connection",
                        lambda *a, **k: _fake_user_connection(ValConn(failure=asyncpg.PostgresError("x"))))
    assert asyncio.run(cd.wanted_check(_req(), user, CAT_A)) == {"wanted": False}


class Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *a):
                return False
        return Ctx()


def make_app(monkeypatch, conn):
    monkeypatch.setenv("TCG_DATABASE_URL", "postgres://example:example@localhost/example")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://project.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-public-value")
    monkeypatch.setenv("TCG_SHOPIFY_SHOP_DOMAIN", "drop-rate-test.myshopify.com")
    monkeypatch.setenv("TCG_SHOPIFY_CLIENT_SECRET", "test-shopify-secret")
    from app.main import create_app
    from app.settings import get_settings
    get_settings.cache_clear()
    app = create_app()
    app.state.db_pool = Pool(conn)
    return app


@pytest.fixture(autouse=True)
def _clear_settings():
    yield
    from app.settings import get_settings
    get_settings.cache_clear()


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.droprate.co.uk")


@pytest.mark.asyncio
async def test_public_list_shares_only_names_sets_and_prices_with_the_store(monkeypatch):
    data = {"refreshed_at": "2026-12-13T23:00:00+00:00", "total": 1, "cards": [{
        "handle": "nami-op01-016-english", "name": "Nami", "number": "OP01-016", "set_name": "Romance Dawn",
        "language": "English", "price_minor": 1300, "wants": 3, "demand_score": 15, "catalogue_id": str(CAT_A),
        "reasons": ["3 buyers"]}]}
    conn = ValConn(json.dumps(data))
    app = make_app(monkeypatch, conn)
    async with _client(app) as c:
        r = await c.get("/api/v1/public/store/wanted", headers={"Origin": STORE})
        seller = await c.get("/api/v1/wanted")
        check = await c.get(f"/api/v1/wanted/check?catalogue_id={CAT_A}")
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == STORE
    assert r.json()["cards"] == [{"handle": "nami-op01-016-english", "name": "Nami", "number": "OP01-016",
                                  "set_name": "Romance Dawn", "language": "English", "price_minor": 1300}]
    assert seller.status_code == 401 and check.status_code == 401   # the seller routes need a signed-in account


@pytest.mark.asyncio
async def test_public_list_obeys_the_store_switch_and_hides_database_errors(monkeypatch):
    monkeypatch.setenv("TCG_STORE_BOOST_ENABLED", "false")
    app = make_app(monkeypatch, ValConn("{}"))
    async with _client(app) as c:
        off = await c.get("/api/v1/public/store/wanted", headers={"Origin": STORE})
    assert off.status_code == 404
    monkeypatch.delenv("TCG_STORE_BOOST_ENABLED")
    app = make_app(monkeypatch, ValConn(failure=asyncpg.PostgresError("secret row")))
    async with _client(app) as c:
        bad = await c.get("/api/v1/public/store/wanted", headers={"Origin": STORE})
    assert bad.status_code == 503 and "secret" not in bad.text


@pytest.mark.asyncio
async def test_card_page_loads_count_views_from_browsers_on_the_store_only(monkeypatch):
    conn = ValConn(2)
    app = make_app(monkeypatch, conn)
    browser = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/605.1"
    async with _client(app) as c:
        await c.get("/api/v1/public/store/card/nami-op01-016-english", headers={"Origin": STORE, "User-Agent": browser})
        await c.get("/api/v1/public/store/card/nami-op01-016-english",
                    headers={"Origin": STORE, "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"})
        await c.get("/api/v1/public/store/card/nami-op01-016-english",
                    headers={"Origin": "https://evil.example", "User-Agent": browser})
    views = [args for sql, args in conn.calls if "record_store_card_view" in sql]
    assert len(views) == 1 and views[0][0] == "nami-op01-016-english" and re.fullmatch(r"[0-9a-f]{64}", views[0][1])


@pytest.mark.asyncio
async def test_a_failed_view_never_breaks_the_card_answer(monkeypatch):
    class Half(ValConn):
        async def execute(self, sql, *args):
            raise asyncpg.PostgresError("no")
    app = make_app(monkeypatch, Half(4))
    async with _client(app) as c:
        r = await c.get("/api/v1/public/store/card/nami-op01-016-english",
                        headers={"Origin": STORE, "User-Agent": "Mozilla/5.0 Safari"})
    assert r.status_code == 200 and r.json()["wants"] == 4


# --- migration and front-end ------------------------------------------------------

def test_migration_is_private_never_deletes_and_has_a_unique_version():
    sql = MIGRATION.read_text(encoding="utf-8")
    for table in ("store_card_views", "card_demand_scores", "card_demand_price_points"):
        assert f"alter table tcg.{table} force row level security" in sql
        assert f"revoke all on tcg.{table} from public, anon, authenticated, service_role, tcg_api" in sql
    assert "delete from" not in sql.lower() and "truncate" not in sql.lower()
    assert sql.count("tcg.is_platform_admin()") == 3     # signal counts, past prices and the write are founders-only
    assert "v_today_count < 300" in sql
    versions = [p.name.split("_", 1)[0] for p in MIGRATIONS.glob("*.sql")]
    assert versions.count(MIGRATION.name.split("_", 1)[0]) == 1
    for personal in ("email", "ip_address", "cookie"):
        assert personal not in sql.lower().replace("no email, no ip, no cookie", "")


def test_scan_note_is_text_only_and_never_a_step():
    js = (STATIC / "scanner-flow.js").read_text(encoding="utf-8")
    start = js.index("    wantedNote(item, candidate) {")
    body = js[start:js.index("    scanSellOn() {", start)]
    assert "window.DropRateScanWanted" in body and '.catch(() => {})' in body and "reference_selection" in body
    for forbidden in ("button(", "confirm(", "innerHTML", "await "):
        assert forbidden not in body
    module = (STATIC / "scan-wanted.js").read_text(encoding="utf-8")
    assert '"/api/v1/wanted/check?" + key' in module and ".catch(() => null)" in module
    for name in ("catalogue_id", "system_code", "language", "provider_id"):
        assert f'params.set("{name}"' in module
    for forbidden in ("button", "confirm(", "innerHTML", "localStorage"):
        assert forbidden not in module.split("*/", 1)[1]
    assert '<script src="/assets/scan-wanted.js" defer></script>' in (STATIC / "owner.html").read_text(encoding="utf-8")


def test_seller_panel_writes_text_only_and_the_store_script_is_unchanged():
    js = (STATIC / "owner-wanted.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js and "document.cookie" not in js and "localStorage" not in js
    assert '<script src="/assets/owner-wanted.js" defer></script>' in (STATIC / "owner.html").read_text(encoding="utf-8")
    # Owner limit (13 Dec): links and prices Google reads are server-rendered, never injected by boost.js.
    assert "wanted" not in (STATIC / "store" / "boost.js").read_text(encoding="utf-8")


def test_public_page_is_server_rendered_escaped_and_links_card_pages():
    html = cd.wanted_page_html({"refreshed_at": "2026-12-13T23:00:00+00:00", "cards": [
        {"handle": "nami-op01-016-english", "name": "Nami <b>", "number": "OP01-016", "language": "English",
         "set_name": "Romance Dawn [OP-01]", "price_minor": 123456},
        {"handle": None, "name": "Zoro", "number": "OP01-025", "language": "Japanese", "set_name": "", "price_minor": 500}]})
    assert '<a href="https://droprate.co.uk/pages/card/nami-op01-016-english">Nami &lt;b&gt; · OP01-016 · English</a>' in html
    assert "£1,234.56" in html and "£5.00" in html and "Updated 13 December 2026." in html
    assert "<script" not in html and "style=" not in html and "<style" not in html
    assert "No cards on the list right now" in cd.wanted_page_html({})


@pytest.mark.asyncio
async def test_public_page_answers_through_the_app(monkeypatch):
    app = make_app(monkeypatch, ValConn(json.dumps({"cards": [{"name": "Nami", "price_minor": 1300}]})))
    async with _client(app) as c:
        r = await c.get("/wanted")
    assert r.status_code == 200 and "Cards we want" in r.text and "£13.00" in r.text


class SeqConn(ValConn):
    def __init__(self, answers):
        super().__init__()
        self.answers = list(answers)

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return self.answers.pop(0)


def test_scan_check_falls_back_to_the_exact_printing_and_needs_one_or_the_other(monkeypatch):
    user = SimpleNamespace(user_id=uuid4())
    found = json.dumps({"price_minor": 3720, "price_label": "eBay asking · 3 sellers", "reasons": ["UK price up 10%"]})
    conn = SeqConn([None, found])
    monkeypatch.setattr(cd, "user_connection", lambda *a, **k: _fake_user_connection(conn))
    answer = asyncio.run(cd.wanted_check(_req(), user, CAT_A, "POKEMON_TCG", "Japanese", "SV8a-206"))
    assert answer["wanted"] is True and answer["price_minor"] == 3720
    assert "wanted_for_catalogue" in conn.calls[0][0]
    assert "wanted_for_printing" in conn.calls[1][0] and conn.calls[1][1] == ("POKEMON_TCG", "Japanese", "SV8a-206")
    only_printing = SeqConn([found])
    monkeypatch.setattr(cd, "user_connection", lambda *a, **k: _fake_user_connection(only_printing))
    assert asyncio.run(cd.wanted_check(_req(), user, None, "POKEMON_TCG", "Japanese", "SV8a-206"))["wanted"] is True
    assert len(only_printing.calls) == 1
    none = SeqConn([])
    monkeypatch.setattr(cd, "user_connection", lambda *a, **k: _fake_user_connection(none))
    assert asyncio.run(cd.wanted_check(_req(), user, None, "POKEMON_TCG", None, "SV8a-206")) == {"wanted": False}
    assert none.calls == []


def test_printing_migration_is_read_only_and_granted_to_the_api_only():
    sql = (MIGRATIONS / "20261214030000_wanted_for_printing.sql").read_text(encoding="utf-8")
    assert "stable" in sql and "security definer" in sql
    for word in ("insert ", "update ", "delete ", "truncate"):
        assert word not in sql.lower()
    assert "grant execute on function tcg_private.wanted_for_printing(text, text, text) to tcg_api" in sql



def _row(key, price, demand=5.0, stock=False, handle=None, rank=None):
    return {"card_key": key, "name": f"Card {key}", "card_number": "OP01-001", "set_name": "Romance Dawn",
            "language": "English", "price_minor": price, "in_stock": stock, "demand_score": demand,
            "rank_score": rank if rank is not None else demand, "card_handle": handle, "wants": 3, "reasons": ["x"]}


def test_store_list_holds_public_fields_only_and_the_same_rule_as_the_app():
    rows = [_row("a", 1300, handle="card-a", rank=9), _row("b", 99), _row("c", 900, stock=True), _row("d", 500, demand=0),
            _row("e", 250000, rank=3)]
    fields = cd.store_list(rows, now=NOW)
    cards = json.loads(fields["cards"])
    assert cards == [{"name": "Card a", "number": "OP01-001", "set": "Romance Dawn", "language": "English",
                      "price": "£13.00", "url": "/pages/card/card-a"},
                     {"name": "Card e", "number": "OP01-001", "set": "Romance Dawn", "language": "English",
                      "price": "£2,500.00", "url": ""}]
    assert fields["updated_on"] == "13 December 2026" and len(fields["data_digest"]) == 32
    assert "wants" not in fields["cards"] and "score" not in fields["cards"]
    assert cd.store_list(rows, now=NOW) == fields
    assert cd.store_list(rows, now=datetime(2026, 12, 14, 1, tzinfo=timezone.utc))["data_digest"] != fields["data_digest"]


class StoreShop:
    def __init__(self, types=("card", "card_set", "wanted_list"), fail=False):
        self.types, self.fail, self.writes = types, fail, []

    @asynccontextmanager
    async def session(self):
        yield self

    async def graphql(self, *, query, variables=None):
        if self.fail:
            raise RuntimeError("down")
        if "metaobjectDefinitions" in query:
            return {"metaobjectDefinitions": {"nodes": [{"type": t} for t in self.types]}}
        if "metaobjectByHandle" in query:
            return {"metaobjectByHandle": None}
        self.writes.append(variables)
        return {"metaobjectUpsert": {"metaobject": {"id": "gid://wanted/1", "handle": "current",
                                                    "fields": variables["metaobject"]["fields"]}, "userErrors": []}}


def test_store_list_is_written_once_quiet_until_the_type_exists_and_never_raises():
    rows = [_row("a", 1300, handle="card-a")]
    shop = StoreShop()
    assert asyncio.run(cd.write_store_list(shop, rows, now=NOW)) == "WRITTEN"
    assert shop.writes[0]["handle"] == {"type": "wanted_list", "handle": "current"}
    keys = {f["key"] for f in shop.writes[0]["metaobject"]["fields"]}
    assert keys == {"cards", "updated_on", "data_digest"}
    missing = StoreShop(types=("card",))
    assert asyncio.run(cd.write_store_list(missing, rows, now=NOW)) == "TYPE_MISSING" and missing.writes == []
    assert asyncio.run(cd.write_store_list(StoreShop(fail=True), rows, now=NOW)) == "FAILED"


def test_public_page_says_add_then_sell_from_the_collection():
    html = cd.wanted_page_html({})
    assert "then choose it in your collection and press Sell" in html
    assert "Scan it in the Drop Rate app and press Sell" not in html



def test_first_run_comes_soon_after_a_start_because_deploys_are_frequent():
    assert cd.LOOP_FIRST_DELAY_SECONDS <= 5 * 60 and cd.LOOP_SECONDS == 24 * 60 * 60
