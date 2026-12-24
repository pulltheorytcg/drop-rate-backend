"""Comics in the catalogue: Marvel and DC only (owner decision, 24 Dec 2026).

The database, snapshot and file-index routes run together in tests/comic_scope_postgres.py.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import book_asking, catalogue_browser as browser, catalogue_r2_live as live, comic_scope
from app import inventory_intake, owner_imports
from app.catalogue_r2_browse import build_browse_index
from app.catalogue_r2_navigation import build_navigation
from app.import_catalogue_search import CATALOGUE_SEARCH_SQL, MARVEL_DC_SEARCH_SQL
from test_book_ebay_context_matching import canonical_row
from test_catalogue_r2_browse import fixture

OWNER = UUID("10000000-0000-0000-0000-0000000000aa")
OTHER = [f"20000000-0000-0000-0000-00000000000{n}" for n in range(3)]
MARVEL = "20000000-0000-0000-0000-000000000009"
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
TODAY = date(2026, 12, 24)


class Connection:
    def __init__(self, held=()):
        self.held, self.calls = held, []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return [{"catalogue_id": key} for key in self.held] if sql == comic_scope.HELD_COMICS_SQL else []


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(comic_scope.FLAG, "true")


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.delenv(comic_scope.FLAG, raising=False)
    monkeypatch.delenv("TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED", raising=False)


def catalogue():
    data = fixture()
    for row in data["reference_sets"]:
        row.setdefault("declared_card_count", None)
    for key, system in [(key, "OTHER_COMICS") for key in OTHER] + [(MARVEL, "MARVEL_COMICS")]:
        data["catalogue_products"].append(dict(id=key, product_type="COMIC", game="Comics", name=f"Issue {key[-1]}",
            set_name="Shared series", card_number="1", variant="First", rarity="Standard", language="English"))
        data["catalogue_product_profiles"].append(dict(catalogue_id=key, collectible_type="COMIC", system_code=system,
            set_code="shared", release_date="2026-02-01", identity_status="STRUCTURED"))
    return data


QUERIES = [browser.product_query(owner_id=OWNER, **options) for options in (
    {}, {"q": "spawn"}, {"category": "COMICS"}, {"category": "COMICS", "browse_group": "INDIE"},
    {"category": "COMICS", "sort": "value_desc"}, {"q": "spawn", "bound_reference_text": True})]
QUERIES += [(browser.GAMES_SQL, [OWNER]), browser.sets_query(owner_id=OWNER, system_code="COMICS"),
            browser.sets_query(owner_id=OWNER, system_code="COMICS", browse_group="OTHER")]


@pytest.mark.parametrize("query,params", QUERIES)
def test_switch_off_sends_every_query_exactly_as_built(query, params):
    db = Connection()
    asyncio.run(live.fetch(db, query, params, None))
    assert db.calls == [(query, tuple(params))]


@pytest.mark.parametrize("query,params", QUERIES)
def test_switch_on_scopes_every_query_before_paging(on, query, params):
    db = Connection()
    asyncio.run(live.fetch(db, query, params, None))
    ((sent, args),) = db.calls
    assert args == tuple(params) and sent.replace(comic_scope.MARVEL_DC_ONLY, "") == query
    assert sent.count(comic_scope.MARVEL_DC_ONLY) == 1
    # Inside the source, ahead of every sort, count and limit.
    assert sent.index(comic_scope.MARVEL_DC_ONLY) < sent.index("), entries as (")


def test_the_bounded_text_search_is_scoped_too_and_exact_keys_are_not(on):
    query, params = browser.product_query(owner_id=OWNER, q="spawn")
    bounded = browser.product_query(owner_id=OWNER, q="spawn", bound_reference_text=True)
    db = Connection()
    asyncio.run(live.fetch(db, query, params, None, bounded=bounded))
    assert db.calls[0][0] == comic_scope.scoped_query(bounded[0])
    query, params = browser.product_query(owner_id=OWNER, keys=[f"c:{OTHER[0]}"])
    db = Connection()
    asyncio.run(live.fetch(db, query, params, None, exact_keys=True))
    assert db.calls[0][0] == query


def test_a_query_without_the_scope_line_is_refused_not_answered(on):
    db = Connection()
    with pytest.raises(ValueError):
        asyncio.run(live.fetch(db, "select 1", [OWNER], None))
    assert db.calls == []


def test_the_published_index_keeps_every_row_and_is_filtered_per_owner():
    index = build_browse_index(catalogue(), today=TODAY)
    assert set(OTHER) <= {row["catalogue_id"] for row in index.entries}
    for held in (frozenset(), frozenset(OTHER[:1])):
        scoped = comic_scope.scoped_browse_index(index, held)
        assert scoped.entries == tuple(r for r in index.entries if r["catalogue_id"] not in set(OTHER) - held)
        assert MARVEL in {row["catalogue_id"] for row in scoped.entries}


def test_the_set_directory_counts_only_the_owners_own_hidden_comics():
    navigation = build_navigation(catalogue(), today=TODAY)
    def tiles(held):
        scoped = comic_scope.scoped_navigation(navigation, frozenset(held))
        assert [g for g in scoped.games() if g["system_code"] != "OTHER_COMICS"] == [
            g for g in navigation.games() if g["system_code"] != "OTHER_COMICS"]
        return {r["system_code"]: r["card_count"] for r in scoped.sets(systems=["MARVEL_COMICS", "OTHER_COMICS"])}
    assert tiles([]) == {"MARVEL_COMICS": 1}
    assert tiles(OTHER[:2]) == {"MARVEL_COMICS": 1, "OTHER_COMICS": 2}


def games(monkeypatch):
    @asynccontextmanager
    async def connect(*_args, **_options):
        yield Connection()

    async def none(*_args, **_options):
        return None
    monkeypatch.setattr(browser, "user_connection", connect)
    monkeypatch.setattr(browser.catalogue_r2_live, "read", none)
    monkeypatch.setattr(browser.r2_first_service, "enabled", lambda: False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="t"))
    return {i["system_code"]: i for i in asyncio.run(browser.games(
        request, SimpleNamespace(user_id=OWNER), {"owner_id": OWNER}))["items"]}


def test_the_indie_and_other_tiles_are_withdrawn_only_when_on(monkeypatch):
    assert all("hidden_browse_groups" not in item for item in games(monkeypatch).values())
    monkeypatch.setenv(comic_scope.FLAG, "true")
    items = games(monkeypatch)
    assert items["COMICS"]["hidden_browse_groups"] == ["INDIE", "OTHER"]
    assert "hidden_browse_groups" not in items["MANGA"]


def test_the_asking_pass_spends_calls_on_marvel_dc_and_manga_only(monkeypatch):
    ids = [f"607ab7c5-4e33-5bd0-8725-640ccb506c9{n}" for n in range(4)]
    rows = []
    for key, system in zip(ids, ("OTHER_COMICS", "MARVEL_COMICS", "DC_COMICS", "MANGA")):
        rows.append({**canonical_row(catalogue_id=key), "system_code": system, "in_stock": system == "OTHER_COMICS",
                     "asking_expires_at": None})
        if system != "MANGA":
            rows[-1]["attributes"] = {**rows[-1]["attributes"], "book_format": "TRADE_PAPERBACK"}
    def queue():
        return [e["target"].catalogue_id for e in book_asking.plan(rows, now=NOW)["queue"]]
    assert queue() == ids
    monkeypatch.setenv(comic_scope.FLAG, "true")
    assert queue() == ids[1:]


def search(monkeypatch, module, call, role):
    db = Connection()

    @asynccontextmanager
    async def connect(*_args, **_options):
        yield db

    async def access(_connection):
        return {"owner_id": OWNER, "access_role": role}
    monkeypatch.setattr(module, "user_connection", connect)
    monkeypatch.setattr(module, "current_access_context", access)
    if module is inventory_intake:
        async def owner(_connection):
            return {"id": OWNER}
        monkeypatch.setattr(module, "_owner", owner)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="t"))
    asyncio.run(call(request, SimpleNamespace(user_id=OWNER)))
    return next((sql, args) for sql, args in db.calls if "tcg.catalogue_products p" in sql)


def test_the_two_plain_searches_follow_the_rule_and_founders_still_find_everything(monkeypatch):
    imports = lambda r, u: owner_imports.search_existing_catalogue_for_import(r, u, q="spawn one", product_type=None)  # noqa: E731
    intake = lambda r, u: inventory_intake.search_catalogue(r, u, q="spawn one", limit=20)  # noqa: E731
    assert search(monkeypatch, owner_imports, imports, "OWNER")[0] == CATALOGUE_SEARCH_SQL
    before = search(monkeypatch, inventory_intake, intake, "OWNER")
    assert "comic_scope" not in before[0] and len(before[1]) == 6
    monkeypatch.setenv(comic_scope.FLAG, "true")
    sql, args = search(monkeypatch, owner_imports, imports, "OWNER")
    assert sql == MARVEL_DC_SEARCH_SQL and args[3] == OWNER and comic_scope.search_clause(4) in sql
    sql, args = search(monkeypatch, inventory_intake, intake, "OWNER")
    assert args[6] == OWNER and sql.replace(" and " + comic_scope.search_clause(7), "") == before[0]
    assert search(monkeypatch, inventory_intake, intake, "PLATFORM_ADMIN") == before


def test_the_rule_names_only_comics_and_changes_no_data():
    source = Path(comic_scope.__file__).read_text(encoding="utf-8").lower()
    assert set(comic_scope.HIDDEN_SYSTEMS) == {"OTHER_COMICS", "COMICS"}
    for verb in ("insert into", "update tcg", "delete from"):
        assert verb not in source
