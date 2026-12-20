"""Products with a picture first in the default value order (browse_pictures.py, 20 Dec 2026).

Owner: nothing is hidden; the default order leads with products we can show a picture for.
File catalogues run on real catalogue files (the value-sort test world); the stored value page's
SQL runs on PostgreSQL when CATALOGUE_SHOWN_PRICES_TEST_DSN is set.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import browse_pictures as pictures
from app import catalogue_browser as browser
from app import catalogue_shown_prices as shown
from app import r2_first_service as service
from app import r2_first_value_sort as value_sort

from test_r2_first_value_sort import (  # noqa: F401  (fixtures)
    Connection, OWNER, SET, PRICES, card, guide, key_of, runtime, world)
from test_r2_collectible_browse_review import route_environment, catalogue_row  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ON = pictures.SETTING
DSN = os.getenv("CATALOGUE_SHOWN_PRICES_TEST_DSN", "")


# ---- the switch ----------------------------------------------------------------------------------

def test_off_by_default_and_only_for_the_default_value_order(monkeypatch):
    monkeypatch.delenv(ON, raising=False)
    assert not pictures.applies(requested_sort="", sort="value_desc")
    monkeypatch.setenv(ON, "true")
    assert pictures.applies(requested_sort="", sort="value_desc")
    assert pictures.applies(requested_sort="", sort="value_asc")
    assert not pictures.applies(requested_sort="value_desc", sort="value_desc")   # chosen by the person
    assert not pictures.applies(requested_sort="", sort="newest")                 # default not by value
    assert not pictures.applies(requested_sort="", sort="value_desc", q="pikachu")  # a search


# ---- picture state ---------------------------------------------------------------------------------

def test_row_rank():
    base = {"key": "r:" + "1" * 32, "system_code": "POKEMON_TCG", "product_type": "CARD"}
    assert pictures.row_rank(base) == pictures.NONE
    assert pictures.row_rank({**base, "display_image_url": "https://x/y.webp"}) == pictures.SHOWN
    assert pictures.row_rank({**base, "image_url": "   "}) == pictures.NONE
    assert pictures.row_rank({**base, "r2_image_url": "https://signed/x"}) == pictures.SHOWN
    assert pictures.row_rank({**base, "reference_image_path": "/api/v1/catalogue-browser/reference-image?x=1"}) == 0
    assert pictures.row_rank({**base, "product_type": "COMIC"}) == pictures.UNKNOWN
    football = {"system_code": "SPORTS_CARDS", "provider": "sportscardchecklist",
                "reference_image_path": "/api/v1/catalogue-browser/reference-image?x=1"}
    assert pictures.row_rank(football) == pictures.UNKNOWN          # a source address is not a picture
    assert pictures.row_rank({**football, "picture_copy_held": True}) == pictures.SHOWN
    assert pictures.row_rank(None) == pictures.UNKNOWN


def test_stable_rank_sort_keeps_each_groups_order():
    rows = [{"key": str(i), "image_url": "https://x" if i % 2 else None, "product_type": "CARD"} for i in range(6)]
    assert [r["key"] for r in pictures.stable_rank_sort(rows)] == ["1", "3", "5", "0", "2", "4"]


class CopyConnection:
    def __init__(self, held=(), fail=False):
        self.held, self.fail, self.calls = set(held), fail, []

    def transaction(self):
        class Tx:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False
        return Tx()

    async def fetch(self, sql, ids):
        self.calls.append((sql, ids))
        if self.fail:
            raise RuntimeError("database unavailable")
        assert "BROWSE_PICTURE_FIRST_FOOTBALL_COPIES" in sql and "status='VERIFIED'" in sql
        return [{"provider_id": i} for i in ids if i in self.held]


@pytest.mark.asyncio
async def test_file_ranks(monkeypatch):
    async def pictured():
        return frozenset({"ygo-1"})
    monkeypatch.setattr("app.yugioh_pictures.pictured_printings", pictured)
    magic = {"system_code": "MAGIC_THE_GATHERING", "provider": "mtgjson",
             "details": {"scryfall_id": "0000579f-7b35-4ed3-b44c-db2a538066fe"}}
    records = {
        "magic": magic, "magic-none": {**magic, "details": {}},
        "ygo-yes": {"system_code": "YUGIOH", "provider": "ygoprodeck", "provider_id": "ygo-1"},
        "ygo-no": {"system_code": "YUGIOH", "provider": "ygoprodeck", "provider_id": "ygo-2"},
        "figure": {"system_code": "FIGURES", "provider": "reviewed_figures"},
        "football-copy": {"system_code": "SPORTS_CARDS", "provider": "sportscardchecklist",
                          "provider_id": "sportscardchecklist:11"},
        "football": {"system_code": "SPORTS_CARDS", "provider": "sportscardchecklist",
                     "provider_id": "sportscardchecklist:12"},
        "gone": None}
    connection = CopyConnection(held={"sportscardchecklist:11"})
    ranks = await pictures.file_ranks(connection, records)
    assert ranks == {"magic": 0, "magic-none": 2, "ygo-yes": 0, "ygo-no": 2, "figure": 2,
                     "football-copy": 0, "football": 1, "gone": 1}
    assert len(connection.calls) == 1                               # one bounded read for the page
    # Unknown sources stay unknown, never "no picture".
    async def unreadable():
        return None
    monkeypatch.setattr("app.yugioh_pictures.pictured_printings", unreadable)
    failing = CopyConnection(fail=True)
    ranks = await pictures.file_ranks(failing, records)
    assert ranks["ygo-yes"] == ranks["ygo-no"] == 1 and ranks["football-copy"] == 1


# ---- file catalogues: the R2 value order ------------------------------------------------------------

class RankedConnection(Connection):
    """The value-sort stand-in, also answering the picture-ranked keyed read."""

    async def fetch(self, sql, *args):
        if "R2_FIRST_VALUE_ORDER_KEYED" in sql and len(args) == 5:
            self.calls.append((sql, args))
            keys, manifests, limit, offset, ranks = args
            assert "k.picture_rank," in sql
            price = {g["reference_key"]: g["market_value_minor"] for g in self.guides
                     if g["source_manifest_sha256"] in manifests and g["expires_at"] > datetime.now(timezone.utc)}
            sign = -1 if "g.market_value_minor desc" in sql else 1
            rows = sorted(range(len(keys)), key=lambda i: (ranks[i], keys[i] not in price,
                                                            sign * price.get(keys[i], 0), i))
            return [{"key": keys[i], "market_value_minor": price.get(keys[i])} for i in rows[offset:offset + limit]]
        return await super().fetch(sql, *args)


async def picture_set(world, monkeypatch, pictured=frozenset({"a", "c", "e", "g"})):
    async def held():
        return pictured
    monkeypatch.setattr("app.yugioh_pictures.pictured_printings", held)
    snapshot = await world.make(SET)
    connection = await world.connect([guide(snapshot, key_of(snapshot, pid), value) for pid, value in PRICES.items()])
    if isinstance(connection, Connection):
        ranked = RankedConnection(connection.publications, connection.guides)
        return snapshot, ranked
    return snapshot, connection


async def listed(connection, **options):
    page = await service.browse(connection, owner_id=OWNER, **{"system_code": "YUGIOH", "limit": 40, **options})
    return [row["name"] for row in page["items"]], page


# Pictured: a (300), c (9000), e (unpriced), g (70000). No picture: b (unpriced), d (300), f (45).
PICTURED_FIRST = ["Grape", "Cherry", "Apple", "Elder", "Damson", "Fig", "Banana"]
VALUE_ORDER = ["Grape", "Cherry", "Apple", "Damson", "Fig", "Banana", "Elder"]


@pytest.mark.asyncio
async def test_set_page_pictured_first_then_value(world, monkeypatch):
    _, connection = await picture_set(world, monkeypatch)
    names, page = await listed(connection, sort="value_desc", picture_first=True)
    assert names == PICTURED_FIRST and page["total_count"] == 7      # nothing removed
    # Off, or a chosen order: exactly today's order.
    assert (await listed(connection, sort="value_desc"))[0] == VALUE_ORDER
    # value_asc keeps its own direction inside each group.
    assert (await listed(connection, sort="value_asc", picture_first=True))[0] == [
        "Apple", "Cherry", "Grape", "Elder", "Fig", "Damson", "Banana"]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 2, 3, 5])
async def test_pictured_first_pages_have_no_gaps_or_repeats(world, monkeypatch, size):
    _, connection = await picture_set(world, monkeypatch)
    seen, offset = [], 0
    while True:
        page = await service.browse(connection, owner_id=OWNER, system_code="YUGIOH", sort="value_desc",
                                    picture_first=True, limit=size, offset=offset)
        seen += [row["name"] for row in page["items"]]
        if not page["has_more"]:
            break
        assert len(page["items"]) == size
        offset += size
    assert seen == PICTURED_FIRST


@pytest.mark.asyncio
async def test_unknown_picture_state_keeps_the_value_order(world, monkeypatch):
    _, connection = await picture_set(world, monkeypatch, pictured=None)
    assert (await listed(connection, sort="value_desc", picture_first=True))[0] == VALUE_ORDER


@pytest.mark.asyncio
async def test_whole_game_walk_orders_priced_rows_pictured_first(world, monkeypatch):
    monkeypatch.setattr(value_sort, "KEY_LIMIT", 3)
    monkeypatch.setattr(value_sort, "CHUNK_MIN", 2)
    _, connection = await picture_set(world, monkeypatch)
    names, _ = await listed(connection, sort="value_desc", picture_first=True)
    # Priced: pictured first; the unpriced tail stays in name order after them (documented).
    assert names == ["Grape", "Cherry", "Apple", "Damson", "Fig", "Banana", "Elder"]
    seen = []
    for offset in range(0, 7, 2):
        page = await service.browse(connection, owner_id=OWNER, system_code="YUGIOH", sort="value_desc",
                                    picture_first=True, limit=2, offset=offset)
        seen += [row["name"] for row in page["items"]]
    assert seen == names


@pytest.mark.asyncio
async def test_whole_game_walk_reads_only_until_the_page_is_filled(world, monkeypatch):
    monkeypatch.setattr(value_sort, "KEY_LIMIT", 3)
    monkeypatch.setattr(value_sort, "CHUNK_MIN", 2)
    monkeypatch.setattr(value_sort, "CHUNK_MAX", 2)
    _, connection = await picture_set(world, monkeypatch)
    names, _ = await listed(connection, sort="value_desc", picture_first=True, limit=1)
    assert names == ["Grape"]
    assert len(connection.value_reads) == 1                         # the first chunk held a pictured row


@pytest.mark.asyncio
async def test_walk_limit_falls_back_to_todays_order(world, monkeypatch):
    monkeypatch.setattr(value_sort, "KEY_LIMIT", 3)
    monkeypatch.setattr(value_sort, "CHUNK_MIN", 2)
    monkeypatch.setattr(value_sort, "PICTURE_WALK_LIMIT", 1)
    _, connection = await picture_set(world, monkeypatch, pictured=frozenset())
    today = (await listed(connection, sort="value_desc"))[0]
    assert (await listed(connection, sort="value_desc", picture_first=True))[0] == today


# ---- the stored value page (database library) ---------------------------------------------------------

class StoredConnection:
    def __init__(self, report):
        self.report, self.queries = report, []

    def transaction(self):
        class Tx:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False
        return Tx()

    async def fetchrow(self, sql, *args):
        return {"finished_at": datetime.now(timezone.utc), "sweep_id": None, "report": dict(self.report)}

    async def fetch(self, sql, *args):
        self.queries.append(sql)
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,asked,expected", [
    (True, True, "CATALOGUE_SHOWN_VALUE_ORDER_PICTURES"),
    (True, False, "CATALOGUE_SHOWN_VALUE_ORDER:"),
    (False, True, "CATALOGUE_SHOWN_VALUE_ORDER:"),      # picture state not stored yet: today's order
    (None, True, "CATALOGUE_SHOWN_VALUE_ORDER:"),
])
async def test_stored_page_uses_picture_order_only_when_stored_and_asked(monkeypatch, stored, asked, expected):
    monkeypatch.delenv("TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED", raising=False)
    report = {"rows": 3, "estimates_display": False, "systems": ["POKEMON_TCG"]}
    if stored is not None:
        report["picture_rank"] = stored
    connection = StoredConnection(report)
    options = {"picture_first": True} if asked else {}
    await shown.page(connection, owner_id=OWNER, system_code="POKEMON_TCG", language="", set_id="", provider=None,
                     category="TCG", product_type="", descending=True, limit=40, offset=0, **options)
    assert expected in connection.queries[0]


def test_sweep_stores_the_row_picture_state_only_when_asked():
    identity = {"key": "r:" + "1" * 32, "system_code": "POKEMON_TCG", "language": "English", "set_id": "s",
                "product_type": "CARD", "provider": "TCGdex", "provider_id": "x", "source_kind": "REFERENCE",
                "sort_name": "x", "catalogue_id": None}
    now = datetime.now(timezone.utc)
    assert "picture_rank" not in shown._shown_row(identity, {"image_url": None}, now)
    assert shown._shown_row(identity, {"image_url": None}, now, pictures=True)["picture_rank"] == 2
    assert shown._shown_row(identity, {"display_image_url": "https://a/b.png"}, now, pictures=True)["picture_rank"] == 0
    assert shown._shown_row(identity, None, now, pictures=True)["picture_rank"] == 1


def test_switching_on_starts_one_sweep_that_stores_picture_state(monkeypatch):
    now = datetime.now(timezone.utc)
    latest = {"started_at": now - timedelta(minutes=10), "sweep_id": uuid4(),
              "report": json.dumps({"sweep_complete": True, "estimates_display": False,
                                    "sweep_started_at": (now - timedelta(minutes=10)).isoformat()})}
    monkeypatch.delenv("TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED", raising=False)
    monkeypatch.delenv(ON, raising=False)
    assert shown.plan(latest, now) is None
    monkeypatch.setenv(ON, "true")
    assert shown.plan(latest, now) is not None
    done = {**latest, "report": json.dumps({**json.loads(latest["report"]), "picture_rank": False})}
    assert shown.plan(done, now) is None         # recorded (even when the migration is missing): not again


def test_picture_upsert_and_page_sql_shapes():
    assert shown.UPSERT_PICTURES_SQL.count("picture_rank") == 5
    sql = shown.picture_page_sql(True, "")
    assert sql.count("picture_rank=r.rank") == 2 and "limit $3" in sql and "limit $4 offset $5" in sql
    assert shown.page_sql(True, "") == shown.PAGE_SQL.format(direction="desc", columns=shown._PAGE_COLUMNS, filters="")
    migration = (ROOT / "database/migrations/20261220200000_catalogue_shown_picture_rank.sql").read_text().lower()
    body = "\n".join(line for line in migration.splitlines() if not line.lstrip().startswith("--"))
    assert "delete from" not in body and "drop table" not in body and "row level security" not in body
    assert "default 1" in body and "check (picture_rank in (0, 1, 2))" in body


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="set CATALOGUE_SHOWN_PRICES_TEST_DSN to run the stored page SQL on PostgreSQL")
async def test_stored_picture_page_sql_on_postgres():
    import asyncpg
    connection = await asyncpg.connect(DSN)
    try:
        for role in ("anon", "authenticated", "service_role", "tcg_api"):
            if not await connection.fetchval("select 1 from pg_roles where rolname=$1", role):
                await connection.execute(f"create role {role}")
        await connection.execute("drop schema if exists tcg cascade; create schema tcg;"
                                 "create function tcg.current_user_id() returns uuid language sql as 'select null::uuid';"
                                 "create function tcg.is_platform_admin() returns boolean language sql as 'select true';")
        await connection.execute((ROOT / "database/migrations/20261219220000_catalogue_shown_prices.sql").read_text())
        # Rows written before the column exists read as "not measured".
        now, sweep = datetime.now(timezone.utc), str(uuid4())
        old = [{"key": "r:" + "f" * 32, "system_code": "POKEMON_TCG", "language": "English", "set_id": "s",
                "product_type": "CARD", "provider": "TCGdex", "provider_id": "old", "catalogue_id": None,
                "source_kind": "REFERENCE", "sort_name": "old", "shown_value_minor": 400, "shown_source": "VALUE"}]
        await connection.execute(shown.UPSERT_SQL, json.dumps(old), sweep, now, now + timedelta(days=1))
        await connection.execute((ROOT / "database/migrations/20261220200000_catalogue_shown_picture_rank.sql").read_text())
        assert await connection.fetchval("select picture_rank from tcg.catalogue_shown_prices") == 1
        rows = []
        for i in range(30):
            value = None if i % 4 == 0 else (i * 37) % 500 + 1
            rows.append({"key": f"r:{i:032x}", "system_code": "POKEMON_TCG" if i % 5 else "ONE_PIECE_CARD_GAME",
                         "language": "English", "set_id": "s" if i % 3 else "t", "product_type": "CARD",
                         "provider": "TCGdex", "provider_id": str(i), "catalogue_id": None,
                         "source_kind": "REFERENCE", "sort_name": f"name {i % 7}",
                         "shown_value_minor": value, "shown_source": "VALUE" if value else None,
                         "picture_rank": i % 3})
        await connection.execute(shown.UPSERT_PICTURES_SQL, json.dumps(rows), sweep, now, now + timedelta(days=1))
        rows.append({**old[0], "picture_rank": 1})
        systems = ["POKEMON_TCG", "ONE_PIECE_CARD_GAME"]

        def expected(descending, set_id=None):
            chosen = [r for r in rows if set_id is None or r["set_id"] == set_id]
            out = []
            for rank in (0, 1, 2):
                group = [r for r in chosen if r["picture_rank"] == rank]
                priced = sorted((r for r in group if r["shown_value_minor"] is not None),
                                key=lambda r: (r["shown_value_minor"], r["key"]), reverse=descending)
                unpriced = sorted((r for r in group if r["shown_value_minor"] is None),
                                  key=lambda r: (r["sort_name"], r["key"]))
                out += [r["key"] for r in priced + unpriced]
            return out

        for descending in (True, False):
            for set_id in (None, "t"):
                filters, args = ("", []) if set_id is None else (" and set_id=$6", [set_id])
                whole = expected(descending, set_id)
                for size in (1, 4, 7, 40):
                    seen = []
                    for offset in range(0, len(whole) + size, size):
                        got = await connection.fetch(shown.picture_page_sql(descending, filters), systems, now,
                                                     offset + size + 1, size + 1, offset, *args)
                        assert len(got) == min(size + 1, max(len(whole) - offset, 0))
                        seen += [r["key"] for r in got[:size]]
                    assert seen == whole, (descending, set_id, size)
        # One index range per picture group, not a scan of the table.
        await connection.execute("set enable_seqscan=off")
        plan = "\n".join(r[0] for r in await connection.fetch(
            "explain " + shown.picture_page_sql(True, ""), systems, now, 41, 41, 0))
        assert "catalogue_shown_prices_picture_value" in plan and "catalogue_shown_prices_picture_unpriced" in plan
    finally:
        await connection.execute("drop schema if exists tcg cascade")
        await connection.close()


# ---- routes: only the default order asks for it -------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("params,expected", [
    ({}, True),                                    # default order (value by default)
    ({"sort": "value_desc"}, False),               # the person chose it
    ({"owned": "owned"}, False),                   # their collection keeps today's order
    ({"keys": "c:33333333-3333-4333-8333-333333333333"}, False),   # saved items
])
async def test_products_route_asks_only_for_the_default_order(route_environment, monkeypatch, params, expected):
    import httpx
    from app import r2_collectible_browse
    monkeypatch.setenv(ON, "true")
    monkeypatch.setenv("TCG_BROWSE_DEFAULT_VALUE_ORDER", "all")
    monkeypatch.setenv("TCG_R2_VALUE_SORT_ENABLED", "true")
    calls = []

    async def collectibles(connection, **options):
        calls.append(options)
        return {"items": [], "has_more": False, "offset": 0, "total_count": 0}
    monkeypatch.setattr(r2_collectible_browse, "browse_collectibles", collectibles)
    state = route_environment
    state.canonical = [catalogue_row("FIGURES")]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=state.app), base_url="http://test") as client:
        response = await client.get("/api/v1/catalogue-browser/products",
                                    params={"system_code": "FIGURES", "category": "FIGURES", **params})
    assert response.status_code == 200
    asked = bool(calls and calls[-1].get("picture_first")) or any(o.get("picture_first") for o in state.r2_queries)
    assert asked is expected
    monkeypatch.delenv(ON)
    calls.clear()
    state.r2_queries.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=state.app), base_url="http://test") as client:
        await client.get("/api/v1/catalogue-browser/products",
                         params={"system_code": "FIGURES", "category": "FIGURES", **params})
    assert all("picture_first" not in o for o in calls + state.r2_queries)   # off: today's calls


@pytest.mark.asyncio
async def test_collectible_merge_puts_pictured_rows_first(monkeypatch):
    from app import catalogue_collectibles, catalogue_r2_live, r2_collectible_browse
    state = SimpleNamespace()
    plain = catalogue_row("FIGURES", key="c:44444444-4444-4444-8444-444444444444", name="A plain figure")
    pictured = {**catalogue_row("FIGURES", key="c:55555555-5555-4555-8555-555555555555", name="Z pictured"),
                "display_image_url": "https://cdn.example/z.webp"}
    state.canonical = [plain, pictured]
    state.references = [{"key": "x:" + "b" * 64, "name": "M reference", "system_code": "FIGURES",
                          "provider": "reviewed_figures", "product_type": "FIGURE", "image_url": None,
                          "market_value_minor": None, "release_date": None, "card_number": None}]
    async def fetch(connection, query, params, snapshot, **options):
        return [dict(row) for row in state.canonical]

    async def references(connection, **options):
        return {"items": [dict(row) for row in state.references], "has_more": False,
                "total_count": len(state.references), "offset": 0}

    async def unchanged(connection, rows):
        return [dict(row) for row in rows]
    monkeypatch.setattr(catalogue_r2_live, "fetch", fetch)
    monkeypatch.setattr(service, "browse", references)
    monkeypatch.setattr(catalogue_collectibles, "with_collectible_details", unchanged)
    monkeypatch.setattr(browser, "with_signed_mirror", lambda row: dict(row))
    page = await r2_collectible_browse.browse_collectibles(object(), owner_id=OWNER, system_code="FIGURES",
                                                           category="FIGURES", sort="name", picture_first=True)
    assert [row["name"] for row in page["items"]] == ["Z pictured", "A plain figure", "M reference"]
    page = await r2_collectible_browse.browse_collectibles(object(), owner_id=OWNER, system_code="FIGURES",
                                                           category="FIGURES", sort="name")
    assert [row["name"] for row in page["items"]] == ["A plain figure", "M reference", "Z pictured"]
