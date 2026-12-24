"""Marvel/DC crossovers under both publishers (comic_crossover) on real PostgreSQL.

Synthetic data only. --pglite uses the existing in-memory test transport; a native DSN must be the
disposable localhost/comic_crossover_test database. The PGlite transport returns uuids and numbers
as text, so ids are compared through as_uuid and no sum is compared.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg

from app import catalogue_browser as browser, catalogue_r2_live as live, comic_crossover, comic_scope, inventory_intake
from app.catalogue_r2_navigation import owned_navigation
from app.db import _init_connection
from app.import_catalogue_search import CATALOGUE_SEARCH_SQL, MARVEL_DC_SEARCH_SQL
from catalogue_r2_cache_postgres import ACTOR_A, ACTOR_B, OWNER_A, OWNER_B, PGliteConnection, authorized, seed

M, D, O, G = "MARVEL_COMICS", "DC_COMICS", "OTHER_COMICS", "MANGA"
# name, system, publisher fact, series (set), identity status, days until release (negative: out)
ROWS = [
    ("Deadpool Batman 1", M, "Marvel; DC", "Deadpool Batman", "NEEDS_REVIEW", -10),
    ("Deadpool 1", M, "Marvel", "Deadpool Batman", "STRUCTURED", -10),        # same set, not a crossover
    ("Spider-Man Batman 1", M, "Marvel Comics / DC Comics", "Batman", "STRUCTURED", -9),  # set name also used by DC
    ("Wolverine Batman 1", M, "marvel  AND dc", "Wolverine Batman", "STRUCTURED", -8),
    ("Batman 1", D, "DC Comics", "Batman", "STRUCTURED", -10),
    ("Batman Punisher 1", D, "DC & Marvel", "Batman", "STRUCTURED", -9),
    ("Superman Spider-Man 1", D, "DC, Marvel Comics", "Superman Spider-Man", "STRUCTURED", -7),
    ("Beano 1", D, "DC Thomson; Marvelous", "Beano", "STRUCTURED", -10),       # look-alikes only
    ("Marvelous 1", M, "Marvelous; DC Thomson", "Marvelous", "STRUCTURED", -10),
    ("Accent 1", M, "Marvel; D\u0106", "Accent", "STRUCTURED", -10),            # not ASCII: unknown
    ("Array 1", M, ["Marvel", "DC"], "Array", "STRUCTURED", -10),               # not text: unknown
    ("Trailing 1", M, "Marvel and", "Trailing", "STRUCTURED", -10),
    ("Hidden crossover 1", M, "Marvel; DC", "Hidden", "HIDDEN_OUT_OF_SCOPE", -10),
    ("Future crossover 1", M, "Marvel; DC", "Future", "STRUCTURED", 30),
    ("Other both 1", O, "Marvel; DC", "Other both", "STRUCTURED", -10),
    ("Other image 1", O, "Image Comics", "Other image", "STRUCTURED", -10),
    ("Manga both 1", G, "Marvel; DC", "Manga both", "STRUCTURED", -10),
] + [(f"Marvel plain {n}", M, "Marvel", "Marvel plain", "STRUCTURED", -20 - n) for n in range(4)] \
  + [(f"DC plain {n}", D, "DC", "DC plain", "STRUCTURED", -20 - n) for n in range(4)]
IDS = {name: UUID(int=730000 + n) for n, (name, *_rest) in enumerate(ROWS)}
SYSTEM = {name: system for name, system, *_rest in ROWS}
PUBLISHER = {name: publisher for name, _system, publisher, *_rest in ROWS}
NAME = {item: name for name, item in IDS.items()}
HELD = ("Deadpool Batman 1", "Other both 1")   # owner A has both in stock (DRAFT)
ROUTES = {"SQL": {}, "SNAPSHOT": {}, "INDEX": {
    "TCG_R2_LIVE_CATALOGUE_NAVIGATION_ENABLED": "true", "TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED": "true"}}
CROSSOVERS_UNDER_DC = {"Deadpool Batman 1", "Spider-Man Batman 1", "Wolverine Batman 1"}
CROSSOVERS_UNDER_MARVEL = {"Batman Punisher 1", "Superman Spider-Man 1"}


def as_uuid(value):
    """asyncpg returns UUID objects; the PGlite JSON transport returns the same ids as text."""
    return None if value is None else UUID(str(value))


async def typed_owned_navigation(connection, owner_id):
    return {key: (quantity, None if value is None else Decimal(str(value)), unknown)
            for key, (quantity, value, unknown) in (await owned_navigation(connection, owner_id)).items()}


async def checks(db):
    await seed(db)
    await db.execute("""create table tcg.comic_printing_details(catalogue_id uuid primary key,
        system_code text,series_title text,attributes jsonb default '{}');
      grant select on tcg.comic_printing_details to tcg_api;
      delete from tcg.provider_catalogue_mappings;""")
    for name, system, publisher, series, status, days in ROWS:
        await db.execute("""insert into tcg.catalogue_products
          (id,product_type,game,name,set_name,card_number,variant,rarity,language,created_by_user_id)
          values($1,'COMIC','Books',$2,$3,'1','Base','','English',$4)""", IDS[name], name, series, ACTOR_A)
        await db.execute("""insert into tcg.catalogue_product_profiles
          (catalogue_id,system_code,collectible_type,identity_status,release_date)
          values($1,$2,'COMIC',$3,current_date+$4::int)""", IDS[name], system, status, days)
        await db.execute("insert into tcg.comic_printing_details values($1,$2,$3,$4::jsonb)",
                         IDS[name], system, series, json.dumps({"publisher": publisher}))
    for n, name in enumerate(HELD):
        await db.execute("insert into tcg.inventory_items values($1,$2,$3,'DRAFT',500,10,20,'')",
                         UUID(int=830000 + n), OWNER_A, IDS[name])
    state_sql = """select jsonb_build_array(
        (select jsonb_agg(to_jsonb(p) order by id) from tcg.catalogue_products p),
        (select jsonb_agg(to_jsonb(p) order by catalogue_id) from tcg.catalogue_product_profiles p),
        (select jsonb_agg(to_jsonb(b) order by catalogue_id) from tcg.comic_printing_details b),
        (select jsonb_agg(to_jsonb(i) order by id) from tcg.inventory_items i))::text"""
    before = await db.fetchval(state_sql)
    rows = {relation: json.loads(await db.fetchval(live.chunk_sql(relation), 5000, 0)) for relation in live.RELATIONS}
    snapshot = live.LiveCatalogue(1, "0" * 64, rows, live.SharedReferenceIndex.build(rows))

    async def products(owner, route, **options):
        # As catalogue_browser.products: a grouped list (after browse_scope) is always current SQL.
        _system, group = comic_crossover.browse_scope(options.get("system_code", ""), options.get("browse_group", ""),
                                                      options.get("set_id", ""))
        query, params = browser.product_query(owner_id=owner, **options)
        source = None if route == "SQL" or group else snapshot
        return [dict(r) for r in await live.fetch(db, query, params, source)]

    def names(found):
        listed = [NAME.get(as_uuid(r["catalogue_id"])) for r in found]
        listed = [name for name in listed if name]
        assert len(listed) == len(set(listed)), listed        # never twice
        return set(listed)

    done, served = 0, {route: [] for route in ROUTES}
    for actor, owner in ((ACTOR_A, OWNER_A), (ACTOR_B, OWNER_B)):
        for route, flags in ROUTES.items():
            async with authorized(db, actor):
                with patch.dict(os.environ, flags), patch("app.catalogue_r2_market.read", AsyncMock(return_value=None)), \
                        patch.object(live, "owned_navigation", typed_owned_navigation), \
                        patch.object(live.log, "info", side_effect=lambda text, *_: served[route].append(text.split()[0])), \
                        patch.object(live.log, "warning", side_effect=lambda text, *_: served[route].append(text.split()[0])):
                    for scope in (False, True):
                        os.environ.pop(comic_crossover.FLAG, None)
                        if scope:
                            os.environ[comic_scope.FLAG] = "true"
                        else:
                            os.environ.pop(comic_scope.FLAG, None)
                        # Switch off: today's lists, from whichever route answers them today.
                        own = {s: names(await products(owner, route, system_code=s, limit=80)) for s in (M, D, O, G)}
                        everything = names(await products(owner, route, category="COMICS", limit=80))
                        assert everything == own[M] | own[D] | own[O], (route, scope)
                        for group, system in (("DC", D), ("MARVEL", M)):
                            assert names(await products(owner, route, category="COMICS", browse_group=group,
                                                        limit=80)) == own[system], (route, scope, group)
                        assert not {"Hidden crossover 1", "Future crossover 1"} & own[M]
                        assert ("Other both 1" in own[O]) == (not scope or owner == OWNER_A)
                        tiles_off = await live.fetch(db, *browser.sets_query(owner_id=owner, system_code=D),
                                                     None if route == "SQL" else snapshot)
                        assert {r["set_name"] for r in tiles_off} == {"Batman", "Superman Spider-Man", "Beano", "DC plain"}
                        # Switch on.
                        os.environ[comic_crossover.FLAG] = "true"
                        # The Python rule is the oracle for the SQL one.
                        cross_dc = {n for n in own[M] if comic_crossover.also_listed_under(M, {"publisher": PUBLISHER[n]}) == "DC"}
                        cross_marvel = {n for n in own[D] if comic_crossover.also_listed_under(D, {"publisher": PUBLISHER[n]}) == "MARVEL"}
                        assert cross_dc == CROSSOVERS_UNDER_DC and cross_marvel == CROSSOVERS_UNDER_MARVEL
                        wanted = {"DC": own[D] | cross_dc, "MARVEL": own[M] | cross_marvel}
                        for group, system in (("DC", D), ("MARVEL", M)):
                            for options in (dict(system_code=system), dict(system_code=system, browse_group=group),
                                            dict(system_code="COMICS", browse_group=group),
                                            dict(category="COMICS", browse_group=group),
                                            dict(category="COMICS", browse_group=group, sort="name"),
                                            dict(category="COMICS", browse_group=group, sort="value_desc"),
                                            dict(category="COMICS", browse_group=group, product_type="COMIC")):
                                assert names(await products(owner, route, limit=80, **options)) == wanted[group], (route, options)
                                done += 1
                            # Paging across the boundary: no gap, no repeat.
                            paged, offset = [], 0
                            while True:
                                page = await products(owner, route, system_code=system, limit=3, offset=offset)
                                paged += [NAME[as_uuid(r["catalogue_id"])] for r in page[:3]]
                                if len(page) <= 3:
                                    break
                                offset += 3
                            assert len(paged) == len(set(paged)) and set(paged) == wanted[group], (route, group, paged)
                            # Set tiles: counts equal each tile's own list, and the tiles add up to the list.
                            for system_code, browse_group in ((system, ""), ("COMICS", group)):
                                query, params = browser.sets_query(owner_id=owner, system_code=system_code,
                                                                   browse_group=browse_group)
                                tiles = [dict(r) for r in await live.fetch(db, query, params, None)]
                                assert all(r["total_count"] == len(tiles) for r in tiles)
                                listed = set()
                                for tile in tiles:
                                    shown = names(await products(owner, route, system_code=tile["system_code"],
                                        set_id=tile["set_id"], provider=tile["provider"], language=tile["language"],
                                        browse_group=group, limit=80))
                                    assert tile["indexed_count"] == tile["card_count"] == len(shown), (tile, shown)
                                    assert tile["owned_count"] == len(shown & {n for n in HELD if owner == OWNER_A})
                                    assert not shown & listed
                                    listed |= shown
                                assert listed == wanted[group], (route, group, listed)
                        # The mixed set: under DC only its crossover, under Marvel both issues.
                        query, params = browser.sets_query(owner_id=owner, system_code=D)
                        by_set = {(r["system_code"], r["set_name"]): r["card_count"] for r in await live.fetch(db, query, params, None)}
                        assert by_set[(M, "Deadpool Batman")] == 1 and by_set[(M, "Batman")] == 1 and by_set[(D, "Batman")] == 2
                        query, params = browser.sets_query(owner_id=owner, system_code=M)
                        by_set = {(r["system_code"], r["set_name"]): r["card_count"] for r in await live.fetch(db, query, params, None)}
                        assert by_set[(M, "Deadpool Batman")] == 2 and (D, "Beano") not in by_set
                        # A DC tile opened without a group is today's list (its own system only).
                        assert names(await products(owner, route, system_code=D, set_id="Batman", provider="",
                                                    language="English", limit=80)) == {"Batman 1", "Batman Punisher 1"}
                        # Unchanged lists: all comics once each, manga, and the hidden other comics.
                        assert names(await products(owner, route, category="COMICS", limit=80)) == everything
                        assert names(await products(owner, route, system_code="COMICS", limit=80)) == everything
                        assert names(await products(owner, route, category="MANGA", limit=80)) == own[G] == {"Manga both 1"}
                        assert names(await products(owner, route, system_code=O, limit=80)) == own[O]
                        for group in ("DC", "MARVEL"):
                            assert not {"Other both 1", "Manga both 1", "Hidden crossover 1", "Future crossover 1",
                                        "Marvelous 1", "Beano 1", "Accent 1", "Array 1", "Trailing 1"} & (wanted[group] - own[D if group == "DC" else M])
                        paged, offset = [], 0
                        while True:
                            page = await products(owner, route, category="COMICS", limit=4, offset=offset)
                            paged += [NAME[as_uuid(r["catalogue_id"])] for r in page[:4] if as_uuid(r["catalogue_id"]) in NAME]
                            if len(page) <= 4:
                                break
                            offset += 4
                        assert len(paged) == len(set(paged)) and set(paged) == everything, route
                        # Game tile counts: each comic counted once.
                        games = {r["system_code"]: r["products"] for r in await live.fetch(
                            db, browser.GAMES_SQL, [owner], None if route == "SQL" else snapshot)}
                        assert sum(games.get(s, 0) for s in (M, D, O)) == len(everything), (route, games)
                        # Owned stock: the crossover once.
                        owned = names(await products(owner, route, owned="owned", category="COMICS", limit=80))
                        assert owned == (set(HELD) if owner == OWNER_A else set()), (route, owned)
                os.environ.pop(comic_crossover.FLAG, None)
                os.environ.pop(comic_scope.FLAG, None)
        # The two plain searches do not filter by publisher: each crossover found once, either way.
        async with authorized(db, actor):
            tokens = ["batman"]
            for flags in ({}, {comic_crossover.FLAG: "true"}, {comic_crossover.FLAG: "true", comic_scope.FLAG: "true"}):
                with patch.dict(os.environ, flags):
                    for sql, args in ((CATALOGUE_SEARCH_SQL, ("batman", "", tokens)),
                                      (MARVEL_DC_SEARCH_SQL, ("batman", "", tokens, owner))):
                        found = [NAME[as_uuid(r["id"])] for r in await db.fetch(sql.replace("limit 16", "limit 80"), *args)]
                        assert len(found) == len(set(found)) and set(found) == {
                            "Deadpool Batman 1", "Spider-Man Batman 1", "Wolverine Batman 1", "Batman 1",
                            "Batman Punisher 1", "Deadpool 1"}, found   # Deadpool 1 by its series name

                    @asynccontextmanager
                    async def same_connection(*_args):
                        yield db
                    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                                              state=SimpleNamespace(request_id="t"))
                    with patch.object(inventory_intake, "user_connection", same_connection), \
                            patch.object(inventory_intake, "_owner", AsyncMock(return_value={"id": owner})), \
                            patch.object(inventory_intake, "current_access_context",
                                         AsyncMock(return_value={"owner_id": owner, "access_role": "OWNER"})):
                        result = await inventory_intake.search_catalogue(request, SimpleNamespace(user_id=actor),
                                                                         q="Deadpool Batman", limit=50)
                    found = [NAME[as_uuid(r["id"])] for r in result["items"]]
                    assert found.count("Deadpool Batman 1") == 1, found
    assert "CATALOGUE_R2_LIVE_HIT" in served["SNAPSHOT"] and "CATALOGUE_R2_INDEXED_BROWSE_HIT" in served["INDEX"]
    for route in ROUTES:
        assert not {"CATALOGUE_R2_LIVE_QUERY_FALLBACK", "CATALOGUE_R2_NAVIGATION_QUERY_FALLBACK"} & set(served[route]), served[route]
    assert await db.fetchval(state_sql) == before
    print(f"PASS: {done} crossover lists over {', '.join(ROUTES)}, with and without Marvel/DC only; "
          "switch off unchanged, paging, set tiles and counts, look-alikes, hidden and manga unchanged, "
          "searches once; no row changed")


async def main(pglite=False):
    if pglite:
        db = await PGliteConnection.open()
    else:
        parsed = urlsplit(dsn := os.environ["COMIC_CROSSOVER_TEST_DSN"])
        assert parsed.hostname in ("localhost", "127.0.0.1") and parsed.path == "/comic_crossover_test", \
            "Refusing a non-disposable database"
        db = await asyncpg.connect(dsn, server_settings={"statement_timeout": "15000", "TimeZone": "UTC"})
        await _init_connection(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"), "Refusing a nonempty database"
        await checks(db)
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pglite", action="store_true")
    asyncio.run(main(parser.parse_args().pglite))
