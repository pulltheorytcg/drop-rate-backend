"""Highest value first for the database card library, ordered by the figure each row shows.

catalogue_shown_prices.py stores the shown figure per browse row and reads a value page from
that table. The table here is a stand-in that answers the module's fixed queries by the rule
written in them; set CATALOGUE_SHOWN_PRICES_TEST_DSN (or R2_VALUE_SORT_TEST_DSN) to run the
same scenarios against a real PostgreSQL built from the migration file instead.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from app import access_control
from app import catalogue_browser as browser
from app import catalogue_shown_prices as shown
from app import drop_rate_estimates

ROOT = Path(__file__).resolve().parents[1]
OWNER = UUID("11111111-1111-4111-8111-111111111111")
ACTOR = UUID("22222222-2222-4222-8222-222222222222")
DSN = os.getenv("CATALOGUE_SHOWN_PRICES_TEST_DSN") or os.getenv("R2_VALUE_SORT_TEST_DSN", "")
CASES = json.loads((ROOT / "tests/fixtures/catalogue_shown_price_cases.json").read_text())["cases"]


def resolve(value, now):
    if isinstance(value, list):
        return [resolve(v, now) for v in value]
    if isinstance(value, dict):
        if "$hours_ago" in value:
            return (now - timedelta(hours=value["$hours_ago"])).isoformat()
        return {k: resolve(v, now) for k, v in value.items()}
    return value


# ---- the figure a row shows ----------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shown_figure_matches_the_screen(case):
    now = datetime.now(timezone.utc)
    row = resolve(case["row"], now)
    assert shown.shown_figure(row, now=now) == (case["expected"], case["code"])


def test_shown_figure_reads_server_datetimes_and_rejects_bad_amounts():
    now = datetime.now(timezone.utc)
    case = next(c for c in CASES if c["code"] == "ASKING_MEDIAN")
    row = resolve(case["row"], now)
    estimate = row["asking_price_estimate"]
    estimate.update(observed_at=now - timedelta(hours=5), expires_at=now + timedelta(hours=60))
    assert shown.shown_figure(row, now=now) == (900, "ASKING_MEDIAN")
    for bad in (True, -5, 0, "900", 2 ** 60, 9.5):
        assert shown.shown_figure({"product_type": "CARD", "market_value_minor": bad,
                                   "market_value_source": "STORED_SNAPSHOT"}, now=now) == (None, None)
    # An expired asking median is not shown.
    estimate.update(observed_at=now - timedelta(days=4), expires_at=now - timedelta(hours=1))
    assert shown.shown_figure(row, now=now) == (None, None)


# ---- when the stored order applies -----------------------------------------------------------


def test_applies_only_to_plain_library_value_listings(monkeypatch):
    base = dict(sort="value_desc", q="", keys=None, owned="all", browse_group="", category="TCG",
                system_code="POKEMON_TCG", product_type="")
    assert shown.applies(**base) is False                      # switch off
    monkeypatch.setenv(shown.SETTING, "true")
    assert shown.applies(**base) is True
    assert shown.applies(**{**base, "sort": "value_asc"}) is True
    assert shown.applies(**{**base, "system_code": "", "product_type": "CARD"}) is True
    assert shown.applies(**{**base, "system_code": "NARUTO"}) is True
    for change in ({"sort": "newest"}, {"q": "pikachu"}, {"keys": []}, {"keys": ["r:" + "a" * 32]},
                   {"owned": "owned"}, {"owned": "not_owned"}, {"browse_group": "MARVEL"},
                   {"category": "COMICS", "system_code": "COMICS"}, {"category": "SPORTS", "system_code": "SPORTS_CARDS"},
                   {"system_code": "SPORTS_CARDS"}, {"product_type": "COMIC"}, {"category": "", "product_type": ""}):
        assert shown.applies(**{**base, **change}) is False, change


# ---- a stand-in for the table and the library --------------------------------------------


def rkey(i):
    return "r:" + hashlib.md5(f"card{i}".encode()).hexdigest()


def stored(key, value, *, system="POKEMON_TCG", language="English", set_id="S1", product_type="CARD",
           provider="TCGdex", name=None, kind="REFERENCE", catalogue_id=None, expires=None, now=None):
    now = now or datetime.now(timezone.utc)
    return {"key": key, "system_code": system, "language": language, "set_id": set_id, "product_type": product_type,
            "provider": provider, "provider_id": key[2:12], "catalogue_id": catalogue_id, "source_kind": kind,
            "sort_name": (name or key).lower(), "shown_value_minor": value, "shown_source": "VALUE" if value else None,
            "sweep_id": None, "computed_at": (expires - timedelta(days=1)) if expires else now,
            "expires_at": expires or now + timedelta(days=1)}


class World:
    """The shown-price table, its receipts, the library rows the browser would read, and estimates."""

    def __init__(self):
        self.table, self.runs, self.library, self.estimates = {}, [], {}, []
        self.migrated, self.calls, self.fail_upserts = True, [], set()
        self.upserts, self.prices_at = 0, None
        self.feeds, self.broken_feeds, self.population_reads = {}, set(), 0

    def ready(self, *, now=None, estimates_display=False, rows=1, systems=("POKEMON_TCG",)):
        now = now or datetime.now(timezone.utc)
        self.runs.append({"id": uuid4(), "sweep_id": uuid4(), "started_at": now, "finished_at": now, "status": "COMPLETE",
                          "report": {"sweep_complete": True, "rows": rows, "estimates_display": estimates_display,
                                     "systems": list(systems)}})


class Connection:
    def __init__(self, world):
        self.world = world

    @asynccontextmanager
    async def transaction(self, **options):
        yield self

    async def fetchval(self, sql, *args):
        if sql == shown.TABLE_SQL:
            return self.world.migrated
        for name, feed_sql in shown.PRICES_DONE_SQLS:
            if sql == feed_sql:
                if name in self.world.broken_feeds:
                    raise RuntimeError("relation does not exist")
                return self.world.feeds.get(name, self.world.prices_at if name == "JOBS" else None)
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        self.world.calls.append(sql)
        if not self.world.migrated and "catalogue_shown_price" in sql:
            raise RuntimeError("relation does not exist")
        runs = sorted(self.world.runs, key=lambda r: r["started_at"], reverse=True)
        if sql == shown.READY_SQL:
            runs = [r for r in runs if r["status"] == "COMPLETE" and r["report"].get("sweep_complete") is True]
        elif sql != shown.LATEST_SQL:
            raise AssertionError(sql)
        return dict(runs[0], report=json.dumps(runs[0]["report"])) if runs else None

    async def execute(self, sql, *args):
        self.world.calls.append(sql)
        if sql.startswith("set local"):
            return "SET"
        if sql == shown.UPSERT_SQL:
            self.world.upserts += 1
            if self.world.upserts in self.world.fail_upserts:
                raise RuntimeError("write failed")
            for row in json.loads(args[0]):
                self.world.table[row["key"]] = {**row, "sweep_id": str(args[1]), "computed_at": args[2], "expires_at": args[3]}
            return "INSERT"
        if sql == shown.CLEAR_SQL:
            gone = [k for k, r in self.world.table.items() if r["sweep_id"] != args[0]]
            for key in gone:
                del self.world.table[key]
            return f"DELETE {len(gone)}"
        if sql == shown.RUN_SQL:
            self.world.runs.append({"id": args[0], "sweep_id": args[1], "started_at": args[3],
                                    "finished_at": datetime.now(timezone.utc), "status": args[4],
                                    "report": json.loads(args[5])})
            return "INSERT"
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        self.world.calls.append(sql)
        if "CATALOGUE_SHOWN_VALUE_ORDER" in sql:
            if not self.world.migrated:
                raise RuntimeError("relation does not exist")
            return page_stand_in(sql, args, self.world.table)
        if sql == shown.LINKED_PRINTINGS_SQL:
            return []
        if sql.endswith(shown.POPULATION_SQL_TAIL):
            self.world.population_reads += 1
            return [{k: r[k] for k in ("key", "catalogue_id", "product_type", "system_code", "language", "set_id",
                                       "provider", "provider_id", "source_kind", "sort_name")}
                    for _, r in sorted(self.world.library.items())]
        if browser.PAGE_IDENTITY_FILTER in sql:
            keys = args[int(re.search(r"e\.key=any\(\$(\d+)", sql).group(1)) - 1]
            return [dict(self.world.library[k]) for k in sorted(keys, key=lambda k: self.world.library.get(k, {}).get("name", ""))
                    if k in self.world.library]
        if sql == drop_rate_estimates.READ_SQL:
            wanted = {tuple(x.values()) for x in json.loads(args[0])}
            return [e for e in self.world.estimates
                    if (e["provider"], e["system_code"], e["language"], e["provider_id"]) in wanted]
        raise AssertionError(sql[:200])


def page_stand_in(sql, args, table):
    systems, now, n, limit, offset = args[:5]
    filters = dict.fromkeys(re.findall(r" and (\w+)=\$(\d+)", sql))
    descending = "shown_value_minor desc" in sql
    rows = [r for r in table.values() if r["system_code"] in systems and r["expires_at"] > now
            and all(r[column] == args[int(index) - 1] for column, index in filters)]
    priced = sorted((r for r in rows if r["shown_value_minor"] is not None),
                    key=lambda r: (r["shown_value_minor"], r["key"]), reverse=descending)[:n]
    unpriced = sorted((r for r in rows if r["shown_value_minor"] is None), key=lambda r: (r["sort_name"], r["key"]))[:n]
    return [dict(r) for r in (priced + unpriced)[offset:offset + limit]]


class PostgresConnection(Connection):
    """The table's own SQL on a real database; library reads stay on the stand-in."""

    def __init__(self, world, real):
        super().__init__(world)
        self.real = real

    @asynccontextmanager
    async def transaction(self, **options):
        async with self.real.transaction():
            yield self

    async def fetchrow(self, sql, *args):
        if sql in (shown.READY_SQL, shown.LATEST_SQL):
            return await self.real.fetchrow(sql, *args)
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        return await self.real.fetchval(sql, *args) if sql == shown.TABLE_SQL else await super().fetchval(sql, *args)

    async def execute(self, sql, *args):
        if sql in (shown.UPSERT_SQL, shown.CLEAR_SQL, shown.RUN_SQL):
            if sql == shown.UPSERT_SQL:
                self.world.upserts += 1
                if self.world.upserts in self.world.fail_upserts:
                    raise RuntimeError("write failed")
            return await self.real.execute(sql, *args)
        return await super().execute(sql, *args)

    async def fetch(self, sql, *args):
        if "CATALOGUE_SHOWN_VALUE_ORDER" in sql:
            return [dict(r) for r in await self.real.fetch(sql, *args)]
        return await super().fetch(sql, *args)


@pytest_asyncio.fixture
async def world(monkeypatch):
    """world.connect() -> connection; rows put in world.table are in the real table too when a DSN is set."""
    monkeypatch.setenv(shown.SETTING, "true")
    monkeypatch.delenv(drop_rate_estimates.DISPLAY_SETTING, raising=False)
    state, real = World(), []

    async def connect():
        if not DSN:
            return Connection(state)
        if real:
            if not state.migrated:
                await real[0].execute("drop table if exists tcg.catalogue_shown_prices, tcg.catalogue_shown_price_runs")
            return PostgresConnection(state, real[0])
        import asyncpg
        connection = await asyncpg.connect(DSN)
        real.append(connection)
        for role in ("anon", "authenticated", "service_role", "tcg_api", "postgres"):
            if not await connection.fetchval("select 1 from pg_roles where rolname=$1", role):
                await connection.execute(f"create role {role}")
        await connection.execute("drop schema if exists tcg cascade; create schema tcg;"
                                 "create function tcg.current_user_id() returns uuid language sql as 'select null::uuid';"
                                 "create function tcg.is_platform_admin() returns boolean language sql as 'select true';")
        if state.migrated:
            await connection.execute((ROOT / "database/migrations/20261219220000_catalogue_shown_prices.sql").read_text())
            sweep = uuid4()
            for row in state.table.values():
                await connection.execute(
                    "insert into tcg.catalogue_shown_prices(key,system_code,language,set_id,product_type,provider,"
                    "provider_id,catalogue_id,source_kind,sort_name,shown_value_minor,shown_source,sweep_id,computed_at,"
                    "expires_at) values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)",
                    *(row[k] for k in ("key", "system_code", "language", "set_id", "product_type", "provider",
                                       "provider_id", "catalogue_id", "source_kind", "sort_name", "shown_value_minor",
                                       "shown_source")), sweep, row["computed_at"], row["expires_at"])
            for run in state.runs:
                await connection.execute(shown.RUN_SQL, run["id"], run["sweep_id"], ACTOR, run["started_at"],
                                         run["status"], json.dumps(run["report"]))
                await connection.execute("update tcg.catalogue_shown_price_runs set finished_at=$2 where id=$1",
                                         run["id"], run["finished_at"])
        return PostgresConnection(state, connection)

    state.connect = connect
    yield state
    for connection in real:
        await connection.close()


async def read_page(connection, **changes):
    options = dict(owner_id=OWNER, system_code="POKEMON_TCG", language="", set_id="", provider=None,
                   category="TCG", product_type="", descending=True, limit=40, offset=0)
    options.update(changes)
    return await shown.page(connection, **options)


def library_row(key, name, **changes):
    return {"key": key, "name": name, "catalogue_id": None, "product_type": "CARD", "system_code": "POKEMON_TCG",
            "language": "English", "set_id": "S1", "provider": "TCGdex", "provider_id": key[2:12],
            "source_kind": "REFERENCE", "sort_name": name.lower(), "market_value_minor": None, **changes}


def fill(state, values, **changes):
    """One stored row and one library row per value (None: unpriced)."""
    for i, value in enumerate(values):
        key = rkey(i)
        state.table[key] = stored(key, value, name=f"card {i:03d}", **changes)
        state.library[key] = library_row(key, f"card {i:03d}", market_value_minor=value,
                                         market_value_source="STORED_SNAPSHOT" if value else None)


# ---- reading a value page ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_value_page_is_priced_high_to_low_then_unpriced_by_name(world):
    fill(world, [500, None, 9000, 120, None, 9000, 30])
    world.ready()
    rows, figures = await read_page(await world.connect())
    values = [r["market_value_minor"] for r in rows]
    assert values == [9000, 9000, 500, 120, 30, None, None]
    # Equal values: by key (in the order's direction); unpriced rows by name.
    tied = [r["key"] for r in rows[:2]]
    assert tied == sorted(tied, reverse=True)
    assert [r["name"] for r in rows[-2:]] == ["card 001", "card 004"]
    assert [r["ordinal"] for r in rows] == list(range(1, 8))
    assert figures == {r["key"]: r["market_value_minor"] for r in rows}
    rows, _ = await read_page(await world.connect(), descending=False)
    assert [r["market_value_minor"] for r in rows] == [30, 120, 500, 9000, 9000, None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 40])
async def test_paging_crosses_the_priced_unpriced_boundary_without_gaps_or_repeats(world, size):
    values = [None if i % 3 == 0 else (i * 37) % 11 * 100 + 1 for i in range(23)]
    fill(world, values)
    world.ready()
    seen, offset = [], 0
    while True:
        rows, _ = await read_page(await world.connect(), limit=size, offset=offset)
        page = rows[:size]
        seen.extend(r["key"] for r in page)
        if len(rows) <= size:
            break
        offset += size
    assert len(seen) == len(set(seen)) == 23
    whole, _ = await read_page(await world.connect(), limit=80)
    assert seen == [r["key"] for r in whole[:80]]


@pytest.mark.asyncio
async def test_every_browser_filter_is_applied(world):
    world.table.update({k: v for k, v in {
        rkey(1): stored(rkey(1), 900, language="Japanese"),
        rkey(2): stored(rkey(2), 800, set_id="S2"),
        rkey(3): stored(rkey(3), 700, product_type="SEALED", kind="SEALED_REFERENCE", provider="TCGdex"),
        rkey(4): stored(rkey(4), 600, provider="Other"),
        rkey(5): stored(rkey(5), 500),
        rkey(6): stored(rkey(6), 400, system="ONE_PIECE_CARD_GAME"),
        rkey(7): stored(rkey(7), 300, system="NARUTO_KAYOU"),
        rkey(8): stored(rkey(8), 200, system="NARUTO_BANDAI_LEGACY"),
        rkey(9): stored(rkey(9), 100, expires=datetime.now(timezone.utc) - timedelta(minutes=1)),
    }.items()})
    for key, row in world.table.items():
        world.library[key] = library_row(key, key, system_code=row["system_code"], market_value_minor=row["shown_value_minor"])
    world.ready(systems=("POKEMON_TCG", "ONE_PIECE_CARD_GAME", "NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY"))
    connection = await world.connect()

    async def keys(**changes):
        rows, _ = await read_page(connection, **changes)
        return [r["key"] for r in rows]
    assert await keys() == [rkey(1), rkey(2), rkey(3), rkey(4), rkey(5)]   # an expired figure is not used
    assert await keys(language="Japanese") == [rkey(1)]
    assert await keys(set_id="S2") == [rkey(2)]
    assert await keys(product_type="SEALED") == [rkey(3)]
    assert await keys(product_type="CARD", language="English") == [rkey(2), rkey(4), rkey(5)]
    assert await keys(provider="Other") == [rkey(4)]
    assert await keys(system_code="NARUTO") == [rkey(7), rkey(8)]
    assert await keys(system_code="", product_type="CARD") == [rkey(1), rkey(2), rkey(4), rkey(5), rkey(6), rkey(7), rkey(8)]


@pytest.mark.asyncio
async def test_rows_are_read_and_bounded_by_their_own_printings(world):
    fill(world, [300, 200])
    world.ready()
    connection = await world.connect()
    rows, _ = await read_page(connection)
    bounded = [sql for sql in world.calls if browser.PAGE_IDENTITY_FILTER in sql]
    assert len(bounded) == 1 and "order by lower(e.name),e.key" in bounded[0]
    assert browser.REFERENCE_VALUES_CTE not in bounded[0]                  # no whole-library pricing
    # A row the browser no longer lists leaves a shorter page, never another row.
    del world.library[rkey(0)]
    rows, figures = await read_page(connection)
    assert [r["key"] for r in rows] == [rkey(1)] and set(figures) == {rkey(0), rkey(1)}


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["missing", "no_receipt", "old", "estimate_switch", "empty"])
async def test_not_ready_keeps_the_previous_order(world, monkeypatch, problem):
    fill(world, [100])
    if problem == "missing":
        world.migrated = False
    elif problem == "old":
        world.ready(now=datetime.now(timezone.utc) - shown.LIFE - timedelta(minutes=1))
    elif problem == "estimate_switch":
        world.ready(estimates_display=True)
    elif problem == "empty":
        world.ready(rows=0)
    assert await read_page(await world.connect()) is None
    if problem == "estimate_switch":
        monkeypatch.setenv(drop_rate_estimates.DISPLAY_SETTING, "true")
        assert await read_page(await world.connect()) is not None


def test_bounded_query_keeps_the_unbounded_text_otherwise():
    printings = [{"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English", "provider_id": "sv1-1"}]
    plain, _ = browser.product_query(owner_id=OWNER, system_code="POKEMON_TCG", category="TCG", sort="name",
                                     keys=["r:" + "a" * 32], limit=1)
    bounded, params = browser.product_query(owner_id=OWNER, system_code="POKEMON_TCG", category="TCG", sort="name",
                                            keys=["r:" + "a" * 32], limit=1, page_identities=printings)
    # The only change: the bound inside the reference CTE (and the page's limit and offset numbers after it).
    cut = bounded.replace(bounded[bounded.index(browser.PAGE_IDENTITY_FILTER):bounded.index("\n), links as")], "")
    assert re.sub(r"\$1([12])\b", lambda m: "$" + str(int(m.group(1)) + 5), cut) == plain
    assert params[5:9] == [["TCGdex"], ["POKEMON_TCG"], ["English"], ["sv1-1"]]
    assert params[9] == ["TCGdex\x1fPOKEMON_TCG\x1fEnglish\x1fsv1-1"]


# ---- the products route ----------------------------------------------------------------------


@pytest.fixture
def route(monkeypatch, world):
    seen = SimpleNamespace(library_sort=None, page_calls=0, drift=None)

    @asynccontextmanager
    async def user_connection(*args, **options):
        yield seen.connection

    async def nothing(*args, **kwargs):
        return None

    async def no_sources(connection):
        return []

    async def library_fetch(connection, query, params, live, **options):
        seen.library_sort = "value" if browser.REFERENCE_VALUES_CTE in query else "other"
        return [dict(world.library[k]) for k in sorted(world.library)]

    async def empty(*args, **kwargs):
        return {}

    async def unchanged(connection, rows, *args, **kwargs):
        return rows

    real_page, real_drift = shown.page, shown.note_drift

    async def counted_page(*args, **kwargs):
        seen.page_calls += 1
        return await real_page(*args, **kwargs)

    def drift(stored_figures, rows, **kwargs):
        seen.drift = real_drift(stored_figures, rows, **kwargs)
        return seen.drift

    monkeypatch.setattr(browser, "user_connection", user_connection)
    monkeypatch.setattr(browser, "delivery_enabled", lambda: False)
    monkeypatch.setattr(browser, "_r2_first_publications", no_sources)
    monkeypatch.setattr(browser.catalogue_r2_live, "enabled", lambda *args: False)
    monkeypatch.setattr(browser.catalogue_r2_live, "read", nothing)
    monkeypatch.setattr(browser.catalogue_r2_live, "fetch", library_fetch)
    monkeypatch.setattr(browser, "read_shared_prices", empty)
    monkeypatch.setattr(shown, "page", counted_page)
    monkeypatch.setattr(shown, "note_drift", drift)
    for name in ("add_reference_history", "add_asking_estimates", "add_uk_eu_estimates", "with_book_details",
                 "with_collectible_details", "attach_persisted_cardmarket_prices"):
        monkeypatch.setattr(browser, name, unchanged)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="shown-value-test"))

    async def ask(**changes):
        seen.connection = await world.connect()
        options = dict(q="", system_code="POKEMON_TCG", language="", set_id="", provider=None, product_type="",
                       owned="all", category="TCG", sort="value_desc", keys=None, slab_number="", slab_name="",
                       slab_set="", limit=40, offset=0)
        options.update(changes)
        seen.library_sort = None
        result = await browser.products(request, SimpleNamespace(user_id=OWNER), {"owner_id": OWNER}, **options)
        return result, seen
    return ask


@pytest.mark.asyncio
async def test_route_switch_off_is_exactly_the_previous_value_order(route, world, monkeypatch):
    fill(world, [100, None, 300])
    world.ready()
    monkeypatch.setenv(shown.SETTING, "false")
    before, seen = await route()
    assert seen.library_sort == "value" and seen.page_calls == 0
    monkeypatch.setenv(shown.SETTING, "true")
    world.migrated = False                       # on, but the table is missing: the same answer
    after, seen = await route()
    assert seen.library_sort == "value" and after == before


@pytest.mark.asyncio
async def test_route_reads_the_stored_order_and_shows_each_rows_fresh_figure(route, world):
    fill(world, [100, None, 300, 200])
    world.ready()
    world.library[rkey(3)]["market_value_minor"] = 250      # priced 200 when the table was filled
    result, seen = await route()
    assert seen.library_sort is None and result["sort"] == "value_desc"
    assert [r["key"] for r in result["items"]] == [rkey(2), rkey(3), rkey(0), rkey(1)]
    assert [r["market_value_minor"] for r in result["items"]] == [300, 250, 100, None]
    assert seen.drift == {"rows": 4, "differ": 1}
    assert result["has_more"] is False
    result, _ = await route(limit=2, offset=0)
    assert [r["key"] for r in result["items"]] == [rkey(2), rkey(3)] and result["has_more"] is True
    # The default order (no order chosen) takes the same path under TCG_BROWSE_DEFAULT_VALUE_ORDER=all.
    os.environ["TCG_BROWSE_DEFAULT_VALUE_ORDER"] = "all"
    try:
        result, seen = await route(sort="")
    finally:
        del os.environ["TCG_BROWSE_DEFAULT_VALUE_ORDER"]
    assert result["sort"] == "value_desc" and result["items"][0]["key"] == rkey(2) and seen.library_sort is None


@pytest.mark.asyncio
async def test_route_keeps_search_saved_keys_owned_and_mixed_pages_on_the_previous_path(route, world):
    fill(world, [100, 300])
    world.ready()
    for changes in ({"q": "card 001"}, {"owned": "owned"}, {"keys": rkey(0) + "," + rkey(1)},
                    {"keys": rkey(0) + ",x:" + "a" * 64}, {"sort": "newest"}):
        _, seen = await route(**changes)
        assert seen.page_calls == 0, changes


# ---- filling the table ---------------------------------------------------------------------


@pytest.fixture
def job(monkeypatch, world):
    # The job's control flow runs on the stand-in; test_job_sql_runs_on_postgres runs its SQL for real.
    @asynccontextmanager
    async def user_connection(pool, actor, request, **options):
        yield Connection(world)

    async def admin(connection):
        return {"access_role": "PLATFORM_ADMIN"}

    async def unchanged(connection, rows, *args, **kwargs):
        return rows

    monkeypatch.setattr("app.db.user_connection", user_connection)
    monkeypatch.setattr(access_control, "require_platform_admin", admin)
    monkeypatch.setattr(browser, "read_shared_prices", lambda *a, **k: asyncio.sleep(0, {}))
    for name in ("add_reference_history", "add_asking_estimates", "add_uk_eu_estimates", "with_book_details",
                 "with_collectible_details", "attach_persisted_cardmarket_prices"):
        monkeypatch.setattr(browser, name, unchanged)
    monkeypatch.setattr("app.job_database.lock_session", advisory_locks(world))
    monkeypatch.setenv(shown.PAUSE_SETTING, "0")
    shown._last_skip_log.clear()

    async def run(**options):
        return await shown.sweep_pass(object(), ACTOR, **options)
    return run


def advisory_locks(world):
    """pg_try_advisory_lock / pg_advisory_unlock shared by every 'process' of one database."""
    world.locks = getattr(world, "locks", set())

    class Handle:
        async def fetchval(self, sql, key):
            assert sql == "select pg_try_advisory_lock($1)"
            if key in world.locks:
                return False
            world.locks.add(key)
            return True

        async def execute(self, sql, key):
            assert sql == "select pg_advisory_unlock($1)"
            world.locks.discard(key)

    @asynccontextmanager
    async def lock_session(pool, **options):
        yield Handle()
    return lock_session


def library(world, values):
    for i, value in enumerate(values):
        key = rkey(i)
        world.library[key] = library_row(key, f"card {i:03d}", market_value_minor=value,
                                         market_value_source="STORED_SNAPSHOT" if value else None)


def table_state(world):
    return {k: (r["shown_value_minor"], r["shown_source"]) for k, r in world.table.items()}


@pytest.mark.asyncio
async def test_job_stores_the_shown_figure_once_and_is_idempotent(job, world, monkeypatch):
    library(world, [500, None, 120])
    first = await job(batch=2)
    assert first["status"] == "COMPLETE" and first["report"]["sweep_complete"] is True
    assert first["report"]["rows"] == 3 and first["report"]["priced"] == 2
    assert table_state(world) == {rkey(0): (500, "VALUE"), rkey(1): (None, None), rkey(2): (120, "VALUE")}
    assert await job(batch=2) is None                         # not due again for 3 hours...
    world.prices_at = datetime.now(timezone.utc) + timedelta(seconds=1)
    assert await job(batch=2) is None                         # ...nor within an hour of the last sweep...
    world.runs[-1]["started_at"] -= shown.MIN_GAP
    world.runs[-1]["report"]["sweep_started_at"] = world.runs[-1]["started_at"].isoformat()
    after_prices = await job(batch=2)                         # ...unless a price feed has finished since
    assert after_prices["status"] == "COMPLETE" and after_prices["report"]["sweep_complete"] is True
    world.prices_at = None
    again = await job(batch=2, force=True)
    assert again["status"] == "COMPLETE" and table_state(world) == {rkey(0): (500, "VALUE"), rkey(1): (None, None),
                                                                    rkey(2): (120, "VALUE")}
    # A printing that leaves the library is removed when the next sweep completes.
    del world.library[rkey(2)]
    await job(force=True)
    assert set(world.table) == {rkey(0), rkey(1)}
    page, _ = await read_page(Connection(world))
    assert [r["key"] for r in page] == [rkey(0), rkey(1)]


@pytest.mark.asyncio
async def test_job_partial_failure_keeps_earlier_batches_and_resumes(job, world):
    library(world, [10, 20, 30, 40, 50])
    world.fail_upserts = {2}
    result = await job(batch=2)
    assert result["status"] == "PARTIAL" and result["report"]["sweep_complete"] is False
    assert set(world.table) == {rkey(i) for i in range(5)} & set(sorted(world.library)[:2])
    assert result["report"]["cursor"] == sorted(world.library)[1]
    assert await read_page(Connection(world)) is None         # no complete sweep yet: previous order
    assert await job(batch=2) is None                         # a failed pass waits before retrying
    world.runs[-1]["started_at"] -= shown.RETRY_AFTER + timedelta(minutes=1)
    resumed = await job(batch=2)
    assert resumed["status"] == "COMPLETE" and resumed["report"]["sweep_complete"] is True
    assert resumed["report"]["rows_done"] == 5 and len(world.table) == 5


@pytest.mark.asyncio
async def test_job_bounded_pass_resumes_on_the_next_pass(job, world):
    library(world, [1, 2, 3, 4, 5])
    first = await job(batch=2, pass_rows=3)
    assert first["status"] == "COMPLETE" and first["report"]["sweep_complete"] is False
    second = await job(batch=2, pass_rows=3)
    assert second["report"]["sweep_complete"] is True and second["report"]["rows_done"] == 5


@pytest.mark.asyncio
async def test_job_includes_the_estimate_only_when_its_display_switch_is_on(job, world, monkeypatch):
    library(world, [None])
    row = world.library[rkey(0)]
    world.estimates.append({"provider": row["provider"], "system_code": row["system_code"], "language": row["language"],
                            "provider_id": row["provider_id"], "estimate_minor": 300, "low_minor": 250,
                            "high_minor": 360, "method": "OWN_GUIDE", "evidence_class": "EXACT_ID_CATALOGUE",
                            "confidence": "MEDIUM", "sample_size": 1, "evidence_at": datetime.now(timezone.utc),
                            "computed_at": datetime.now(timezone.utc), "model_version": "drop-rate-estimate-v1"})
    off = await job()
    assert table_state(world) == {rkey(0): (None, None)} and off["report"]["estimates_display"] is False
    monkeypatch.setenv(drop_rate_estimates.DISPLAY_SETTING, "true")
    on = await job(force=True)
    assert table_state(world) == {rkey(0): (300, "ESTIMATE")} and on["report"]["estimates_display"] is True


@pytest.mark.asyncio
async def test_job_does_nothing_when_off_or_not_migrated(job, world, monkeypatch):
    library(world, [1])
    monkeypatch.setenv(shown.SETTING, "false")
    assert await job() is None and not world.calls
    monkeypatch.setenv(shown.SETTING, "true")
    world.migrated = False
    assert await job() is None and not world.table


def test_receipts_and_table_writes_are_granted():
    grants = json.loads((ROOT / "tests/fixtures/tcg_api_production_grants.json").read_text())
    migration = (ROOT / "database/migrations/20261219220000_catalogue_shown_prices.sql").read_text()
    assert grants["tcg.catalogue_shown_prices"] == "s i u d ucol"
    assert grants["tcg.catalogue_shown_price_runs"] == "s i"
    assert "grant select,insert,update,delete on tcg.catalogue_shown_prices to tcg_api;" in migration
    assert "grant select,insert on tcg.catalogue_shown_price_runs to tcg_api;" in migration
    assert migration.count("force row level security") == 2


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="set CATALOGUE_SHOWN_PRICES_TEST_DSN to run the job's SQL on PostgreSQL")
async def test_job_sql_runs_on_postgres(world, monkeypatch):
    """Upsert, clear, receipt and readiness on the real table, through two sweeps."""
    connection = await world.connect()
    real = connection.real
    library(world, [700, None, 90])

    @asynccontextmanager
    async def user_connection(pool, actor, request, **options):
        async with real.transaction():
            yield PostgresConnection(world, real)

    async def admin(connection):
        return {}

    async def unchanged(connection, rows, *args, **kwargs):
        return rows
    monkeypatch.setattr("app.db.user_connection", user_connection)
    monkeypatch.setattr(access_control, "require_platform_admin", admin)
    monkeypatch.setattr(browser, "read_shared_prices", lambda *a, **k: asyncio.sleep(0, {}))
    for name in ("add_reference_history", "add_asking_estimates", "add_uk_eu_estimates", "with_book_details",
                 "with_collectible_details", "attach_persisted_cardmarket_prices"):
        monkeypatch.setattr(browser, name, unchanged)
    monkeypatch.setattr("app.job_database.lock_session", advisory_locks(world))
    first = await shown.sweep_pass(object(), ACTOR, batch=2)
    assert first["status"] == "COMPLETE"
    rows = {r["key"]: r["shown_value_minor"] for r in await real.fetch("select key,shown_value_minor from tcg.catalogue_shown_prices")}
    assert rows == {rkey(0): 700, rkey(1): None, rkey(2): 90}
    del world.library[rkey(2)]
    world.library[rkey(0)]["market_value_minor"] = 650
    again = await shown.sweep_pass(object(), ACTOR, batch=2, force=True)
    assert again["status"] == "COMPLETE"
    rows = {r["key"]: r["shown_value_minor"] for r in await real.fetch("select key,shown_value_minor from tcg.catalogue_shown_prices")}
    assert rows == {rkey(0): 650, rkey(1): None}
    page, _ = await read_page(PostgresConnection(world, real))
    assert [r["key"] for r in page] == [rkey(0), rkey(1)]


@pytest.mark.asyncio
async def test_a_failed_row_read_keeps_the_previous_order(world, monkeypatch):
    fill(world, [300, 200])
    world.ready()
    connection = await world.connect()
    original = Connection.fetch

    async def broken(self, sql, *args):
        if browser.PAGE_IDENTITY_FILTER in sql:
            raise RuntimeError("statement failed")
        return await original(self, sql, *args)
    monkeypatch.setattr(Connection, "fetch", broken)
    assert await read_page(connection) is None


# ---- when the sweep runs (20 Dec 2026: one sweep in production, none after it) ----------------


def backdate(world, by):
    """Move the latest receipt (and its sweep start) back in time."""
    run = world.runs[-1]
    run["started_at"] -= by
    run["finished_at"] -= by
    run["report"]["sweep_started_at"] = run["started_at"].isoformat()


@pytest.mark.asyncio
async def test_a_restart_reruns_a_sweep_older_than_the_refresh_age_and_otherwise_reads_nothing(job, world):
    library(world, [500, 120])
    assert (await job())["report"]["sweep_complete"] is True
    reads = world.population_reads
    # A fresh process (receipts are the only memory) with a recent sweep and no new prices: nothing
    # is due and the library is not read (the 5-minute check stays cheap).
    shown._last_skip_log.clear()
    assert await job() is None and world.population_reads == reads
    # The process restarts more than the refresh age after the last sweep began: it sweeps at once.
    backdate(world, shown.REFRESH_EVERY + timedelta(minutes=1))
    shown._last_skip_log.clear()
    again = await job()
    assert again["status"] == "COMPLETE" and again["report"]["sweep_complete"] is True
    assert world.population_reads == reads + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("feed", ["JOBS", "ESTIMATES", "ASKING"])
async def test_any_price_feed_finishing_after_the_last_sweep_makes_one_due(job, world, feed):
    library(world, [500])
    await job()
    backdate(world, shown.MIN_GAP + timedelta(minutes=1))
    assert await job() is None                                 # nothing new since: not due
    world.feeds[feed] = world.runs[-1]["started_at"] - timedelta(minutes=5)
    assert await job() is None                                 # finished before the sweep began
    world.feeds[feed] = datetime.now(timezone.utc) - timedelta(minutes=2)
    world.library[rkey(0)]["market_value_minor"] = 900
    rerun = await job()
    assert rerun["report"]["sweep_complete"] is True and table_state(world) == {rkey(0): (900, "VALUE")}


@pytest.mark.asyncio
async def test_an_unreadable_feed_is_skipped_and_the_others_still_count(job, world):
    library(world, [500])
    await job()
    backdate(world, shown.MIN_GAP + timedelta(minutes=1))
    world.broken_feeds = {"JOBS", "ESTIMATES"}
    world.feeds["ASKING"] = datetime.now(timezone.utc)
    assert (await job())["report"]["sweep_complete"] is True


def test_plan_schedule_and_its_settings(monkeypatch):
    now = datetime(2026, 12, 20, 3, 0, tzinfo=timezone.utc)

    def receipt(age, **report):
        return {"sweep_id": uuid4(), "started_at": now - age,
                "report": {"sweep_complete": True, "cursor": rkey(9), "estimates_display": False, **report}}
    assert shown.plan(None, now) is not None
    assert shown.plan(receipt(timedelta(hours=2, minutes=59)), now) is None
    assert shown.plan(receipt(timedelta(hours=3)), now) is not None
    assert shown.plan(receipt(timedelta(minutes=30)), now, now - timedelta(minutes=1)) is None      # min gap
    assert shown.plan(receipt(timedelta(minutes=61)), now, now - timedelta(minutes=1)) is not None
    assert shown.plan(receipt(timedelta(minutes=61)), now, now - timedelta(minutes=70)) is None     # older prices
    # The display switch changed since the last sweep: the stored order no longer applies; sweep.
    assert shown.plan(receipt(timedelta(minutes=5), estimates_display=True), now) is not None
    # An unfinished sweep resumes from its cursor; a failed one waits RETRY_AFTER first.
    unfinished = receipt(timedelta(minutes=5), sweep_complete=False)
    assert shown.plan(unfinished, now)["cursor"] == rkey(9)
    assert shown.plan(receipt(timedelta(minutes=5), sweep_complete=False, failure="X"), now) is None
    # The 12-hour receipt from production (19 Dec 19:17) is due at 22:17 now, not 07:17.
    production = {"sweep_id": uuid4(), "started_at": datetime(2026, 12, 19, 19, 17, tzinfo=timezone.utc),
                  "report": {"sweep_complete": True, "cursor": rkey(9), "estimates_display": False}}
    assert shown.plan(production, datetime(2026, 12, 19, 22, 18, tzinfo=timezone.utc)) is not None
    # Tunable in minutes, clamped to 1-12 hours (refresh) and 15 minutes to the refresh age (gap).
    monkeypatch.setenv(shown.REFRESH_SETTING, "5")
    assert shown.refresh_every() == timedelta(hours=1)
    monkeypatch.setenv(shown.REFRESH_SETTING, "100000")
    assert shown.refresh_every() == timedelta(hours=12)
    monkeypatch.setenv(shown.REFRESH_SETTING, "not a number")
    assert shown.refresh_every() == shown.REFRESH_EVERY
    monkeypatch.setenv(shown.MIN_GAP_SETTING, "1")
    assert shown.min_gap() == timedelta(minutes=15)
    monkeypatch.setenv(shown.MIN_GAP_SETTING, "600")
    assert shown.min_gap() == shown.REFRESH_EVERY


@pytest.mark.asyncio
async def test_concurrent_triggers_run_one_sweep(job, world, monkeypatch):
    library(world, [500, 400, 300, 200])
    original = shown.compute_batch
    entered = asyncio.Event()

    async def slow(connection, identities, *, now):
        entered.set()
        await asyncio.sleep(0.01)
        return await original(connection, identities, now=now)
    monkeypatch.setattr(shown, "compute_batch", slow)
    first, second = await asyncio.gather(job(batch=1), job(batch=1))
    assert sorted([first is None, second is None]) == [False, True]
    assert len(world.runs) == 1 and world.population_reads == 1 and not world.locks


@pytest.mark.asyncio
async def test_another_process_holding_the_sweep_lock_means_this_one_does_nothing(job, world):
    library(world, [500])
    world.locks.add(shown.LOCK_ID)                              # an overlapping deployment is sweeping
    assert await job() is None
    assert not world.runs and not world.table and world.population_reads == 0
    world.locks.clear()
    assert (await job())["status"] == "COMPLETE" and not world.locks   # released after the pass


@pytest.mark.asyncio
async def test_a_failed_pass_keeps_every_previous_row_and_the_previous_order(job, world):
    library(world, [10, 20, 30, 40, 50])
    await job(batch=2)
    before = dict(world.table)
    backdate(world, shown.REFRESH_EVERY + timedelta(minutes=1))
    for key in world.library:
        world.library[key]["market_value_minor"] += 1
    world.fail_upserts = {world.upserts + 2}                    # the second batch of the new sweep fails
    seen = len(world.calls)
    result = await job(batch=2)
    assert result["status"] == "PARTIAL" and result["report"]["sweep_complete"] is False
    assert shown.CLEAR_SQL not in world.calls[seen:]
    assert set(world.table) == set(before)                      # nothing deleted on a partial pass
    done = sorted(world.library)[:2]
    assert {k: r["shown_value_minor"] for k, r in world.table.items()} == {
        k: before[k]["shown_value_minor"] + (1 if k in done else 0) for k in before}
    page, _ = await read_page(Connection(world))                # still served from the last complete sweep
    assert len(page) == 5


@pytest.mark.asyncio
async def test_a_pass_killed_mid_sweep_restarts_cleanly_without_losing_rows(job, world, monkeypatch):
    library(world, [10, 20, 30])
    await job(batch=1)
    backdate(world, shown.REFRESH_EVERY + timedelta(minutes=1))
    original, calls = shown.compute_batch, []

    async def killed(connection, identities, *, now):
        calls.append(1)
        if len(calls) == 2:
            raise asyncio.CancelledError                         # the deploy stops the process
        return await original(connection, identities, now=now)
    monkeypatch.setattr(shown, "compute_batch", killed)
    with pytest.raises(asyncio.CancelledError):
        await job(batch=1)
    assert len(world.table) == 3 and not world.locks and not shown._LOCAL.locked()
    monkeypatch.setattr(shown, "compute_batch", original)
    after = await job(batch=1)                                   # no receipt was written: due again
    assert after["report"]["sweep_complete"] is True and len(world.table) == 3


@pytest.mark.asyncio
async def test_a_stale_stored_order_is_reported_and_swept(job, world, caplog):
    library(world, [500])
    world.ready(now=datetime.now(timezone.utc) - shown.LIFE - timedelta(hours=1))
    world.runs[-1]["report"]["sweep_started_at"] = world.runs[-1]["started_at"].isoformat()
    assert await read_page(Connection(world)) is None            # past its life: previous order
    with caplog.at_level("ERROR"):
        result = await job()
    assert "CATALOGUE_SHOWN_PRICES_STALE" in caplog.text
    assert result["report"]["sweep_complete"] is True
    assert await read_page(Connection(world)) is not None


@pytest.mark.asyncio
async def test_switch_off_takes_no_lock_and_reads_nothing(job, world, monkeypatch):
    library(world, [1])
    monkeypatch.setenv(shown.SETTING, "false")
    assert await job() is None
    assert not world.calls and not world.locks and world.population_reads == 0
    from app import catalogue_maintenance as maintenance
    settings = SimpleNamespace(catalogue_maintenance_actor_user_id=str(ACTOR))
    assert await maintenance.shown_prices_pass(object(), settings) is None
    assert not world.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("daily", ["ok", "fails"])
async def test_the_worker_sweeps_after_boot_and_after_every_daily_pass(monkeypatch, daily):
    from app import catalogue_maintenance as maintenance
    calls, sleeps = [], 0

    async def daily_pass(*args):
        calls.append("daily")
        if daily == "fails":
            raise RuntimeError("a long job failed")

    async def sweep(pool, actor, **options):
        calls.append("sweep")

    async def sleep(delay):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(maintenance, "daily_pass", daily_pass)
    monkeypatch.setattr(maintenance, "archive_check_window", lambda now: None)
    monkeypatch.setattr(shown, "sweep_pass", sweep)
    monkeypatch.setattr(maintenance.asyncio, "sleep", sleep)
    settings = SimpleNamespace(catalogue_maintenance_actor_user_id=str(ACTOR))
    with pytest.raises(asyncio.CancelledError):
        await maintenance.run_loop(object(), settings)
    assert calls == ["sweep", "daily", "sweep", "daily", "sweep"]
    # The Shopify loop never sweeps.
    calls.clear()
    sleeps = 0
    monkeypatch.setattr(maintenance, "shopify_pass", daily_pass)
    with pytest.raises(asyncio.CancelledError):
        await maintenance.run_loop(object(), settings, shopify=True)
    assert "sweep" not in calls
