"""Marvel and DC only (comic_scope) on real PostgreSQL: SQL, snapshot and file-index routes.

Synthetic data only. --pglite uses the existing in-memory test transport; a native DSN must be
the disposable localhost/comic_scope_test database.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg

from app import catalogue_browser as browser, catalogue_r2_live as live, comic_scope, inventory_intake
from app.catalogue_r2_navigation import owned_navigation
from app.db import _init_connection
from app.import_catalogue_search import CATALOGUE_SEARCH_SQL, MARVEL_DC_SEARCH_SQL
from catalogue_r2_cache_postgres import ACTOR_A, ACTOR_B, OWNER_A, OWNER_B, PGliteConnection, authorized, seed

SYSTEMS = ("MARVEL_COMICS", "DC_COMICS", "OTHER_COMICS", "MANGA")
BOOKS = {UUID(int=710000 + n): SYSTEMS[n % 4] for n in range(24)}
OTHERS = [i for i, system in BOOKS.items() if system == "OTHER_COMICS"]
HELD, SOLD = OTHERS[1], OTHERS[2]      # owner A has HELD in stock and sold SOLD
ROUTES = {"SQL": {}, "SNAPSHOT": {}, "INDEX": {
    "TCG_R2_LIVE_CATALOGUE_NAVIGATION_ENABLED": "true", "TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED": "true"}}


def as_uuid(value):
    """asyncpg returns UUID objects; the PGlite JSON transport returns the same ids as text."""
    return None if value is None else UUID(str(value))


async def typed_owned_navigation(connection, owner_id):
    """The real owner read, with sum(bigint) as asyncpg gives it (Decimal; PGlite sends text)."""
    return {key: (quantity, None if value is None else Decimal(str(value)), unknown)
            for key, (quantity, value, unknown) in (await owned_navigation(connection, owner_id)).items()}


def expected(owner, wanted=lambda system: True):
    return {i for i, system in BOOKS.items() if wanted(system)
            and (system != "OTHER_COMICS" or (owner == OWNER_A and i == HELD))}


async def checks(db):
    await seed(db)
    await db.execute("""create table tcg.comic_printing_details(catalogue_id uuid primary key,
        system_code text,series_title text,attributes jsonb default '{}');
      grant select on tcg.comic_printing_details to tcg_api;
      delete from tcg.provider_catalogue_mappings;""")
    for n, (item, system) in enumerate(BOOKS.items()):
        await db.execute("""insert into tcg.catalogue_products
          (id,product_type,game,name,set_name,card_number,variant,rarity,language,created_by_user_id)
          values($1,'COMIC','Books',$2,$3,'1','Base','','English',$4)""",
          item, f"Scope book {n:02d}", f"Series {system}", ACTOR_A)
        await db.execute("""insert into tcg.catalogue_product_profiles
          (catalogue_id,system_code,collectible_type,identity_status,release_date)
          values($1,$2,'COMIC','STRUCTURED',current_date-10)""", item, system)
        await db.execute("insert into tcg.comic_printing_details values($1,$2,'Series','{\"publisher\":\"Image Comics\"}')",
                         item, system)
    for n, (item, status) in enumerate(((HELD, "DRAFT"), (SOLD, "SOLD"))):
        await db.execute("insert into tcg.inventory_items values($1,$2,$3,$4,500,10,20,'')",
                         UUID(int=810000 + n), OWNER_A, item, status)
    before = await db.fetchval("select jsonb_agg(to_jsonb(p) order by catalogue_id)::text from tcg.catalogue_product_profiles p")
    rows = {}
    for relation in live.RELATIONS:
        rows[relation] = live.json.loads(await db.fetchval(live.chunk_sql(relation), 5000, 0))
    snapshot = live.LiveCatalogue(1, "0" * 64, rows, live.SharedReferenceIndex.build(rows))

    async def products(owner, route, *, exact_keys=False, **options):
        query, params = browser.product_query(owner_id=owner, **options)
        # A grouped page is always current SQL, as in catalogue_browser.products.
        source = None if route == "SQL" or options.get("browse_group") else snapshot
        return [dict(r) for r in await live.fetch(db, query, params, source,
                                                  **({"exact_keys": True} if exact_keys else {}))]

    def books(found):
        ids = [as_uuid(r["catalogue_id"]) for r in found]
        return [i for i in ids if i in BOOKS]

    done, served = 0, {route: [] for route in ROUTES}
    for actor, owner in ((ACTOR_A, OWNER_A), (ACTOR_B, OWNER_B)):
        for route, flags in ROUTES.items():
            async with authorized(db, actor):
                with patch.dict(os.environ, flags), patch("app.catalogue_r2_market.read", AsyncMock(return_value=None)), \
                        patch.object(live, "owned_navigation", typed_owned_navigation), \
                        patch.object(live.log, "info", side_effect=lambda text, *_: served[route].append(text.split()[0])), \
                        patch.object(live.log, "warning", side_effect=lambda text, *_: served[route].append(text.split()[0])):
                    os.environ.pop(comic_scope.FLAG, None)
                    assert set(books(await products(owner, route, category="COMICS", limit=80))) == {
                        i for i, s in BOOKS.items() if s != "MANGA"}, route
                    os.environ[comic_scope.FLAG] = "true"
                    for options, wanted in (
                            (dict(), lambda s: True), (dict(product_type="COMIC"), lambda s: True),
                            (dict(q="Scope book"), lambda s: True),
                            (dict(q="Scope", category="COMICS"), lambda s: s != "MANGA"),
                            (dict(category="COMICS"), lambda s: s != "MANGA"),
                            (dict(category="COMICS", sort="value_desc"), lambda s: s != "MANGA"),
                            (dict(category="COMICS", sort="name"), lambda s: s != "MANGA"),
                            (dict(system_code="OTHER_COMICS"), lambda s: s == "OTHER_COMICS"),
                            (dict(category="COMICS", browse_group="INDIE"), lambda s: s == "OTHER_COMICS"),
                            (dict(category="COMICS", browse_group="OTHER"), lambda s: False),
                            (dict(category="COMICS", browse_group="MARVEL"), lambda s: s == "MARVEL_COMICS"),
                            (dict(system_code="COMICS", browse_group="DC"), lambda s: s == "DC_COMICS"),
                            (dict(category="MANGA"), lambda s: s == "MANGA"),
                            (dict(set_id="Series OTHER_COMICS"), lambda s: s == "OTHER_COMICS")):
                        found = books(await products(owner, route, limit=80, **options))
                        assert len(found) == len(set(found)) and set(found) == expected(owner, wanted), (route, options)
                        done += 1
                    owned = books(await products(owner, route, owned="owned", limit=80))
                    assert owned == ([HELD] if owner == OWNER_A else []), route
                    # Paging: no gap, no repeat, and has_more's extra row is never a hidden one.
                    paged, offset = [], 0
                    while True:
                        page = await products(owner, route, category="COMICS", limit=3, offset=offset)
                        paged += books(page[:3])
                        if len(page) <= 3:
                            break
                        offset += 3
                    assert len(paged) == len(set(paged)) and set(paged) == expected(owner, lambda s: s != "MANGA"), route
                    # Saved items and direct links are exact keys: still answered.
                    assert books(await products(owner, route, keys=[f"c:{SOLD}"], exact_keys=True)) == [SOLD]
                    # Counts and set tiles.
                    source = None if route == "SQL" else snapshot
                    games = {r["system_code"]: r["products"] for r in await live.fetch(db, browser.GAMES_SQL, [owner], source)}
                    assert games.get("OTHER_COMICS", 0) == (1 if owner == OWNER_A else 0), (route, games)
                    assert [games[s] for s in ("MARVEL_COMICS", "DC_COMICS", "MANGA")] == [6, 6, 6]
                    for group in ("", "INDIE"):
                        query, params = browser.sets_query(owner_id=owner, system_code="COMICS", browse_group=group)
                        tiles = {r["system_code"]: (r["indexed_count"], r["owned_count"], r["total_count"])
                                 for r in await live.fetch(db, query, params, None if group else source)}
                        assert tiles.get("OTHER_COMICS") == (
                            (1, 1, 1 if group else 3) if owner == OWNER_A else None), (route, group, tiles)
                    del os.environ[comic_scope.FLAG]
        async with authorized(db, actor):
            tokens = ["scope", "book"]
            shown = {as_uuid(r["id"]) for r in await db.fetch(MARVEL_DC_SEARCH_SQL.replace("limit 16", "limit 80"), "scope book", "", tokens, owner)}
            assert shown == expected(owner)
            assert len(await db.fetch(CATALOGUE_SEARCH_SQL.replace("limit 16", "limit 80"), "scope book", "", tokens)) == len(BOOKS)
            # The other catalogue search (/api/v1/catalogue/search), as a seller and as a founder.
            @asynccontextmanager
            async def same_connection(*_args):
                yield db
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="t"))
            for role, wanted in (("OWNER", expected(owner)), ("PLATFORM_ADMIN", set(BOOKS))):
                with patch.dict(os.environ, {comic_scope.FLAG: "true"}), \
                        patch.object(inventory_intake, "user_connection", same_connection), \
                        patch.object(inventory_intake, "_owner", AsyncMock(return_value={"id": owner})), \
                        patch.object(inventory_intake, "current_access_context",
                                     AsyncMock(return_value={"owner_id": owner, "access_role": role})):
                    found = await inventory_intake.search_catalogue(request, SimpleNamespace(user_id=actor), q="Scope book", limit=50)
                assert {as_uuid(r["id"]) for r in found["items"]} == wanted, role
    # Each route really answered; the snapshot and the directory never fell back to SQL.
    assert "CATALOGUE_R2_LIVE_HIT" in served["SNAPSHOT"] and "CATALOGUE_R2_INDEXED_BROWSE_HIT" in served["INDEX"]
    for route in ROUTES:
        assert not {"CATALOGUE_R2_LIVE_QUERY_FALLBACK", "CATALOGUE_R2_NAVIGATION_QUERY_FALLBACK"} & set(served[route]), served[route]
    assert served["INDEX"].count("CATALOGUE_R2_INDEXED_BROWSE_HIT") >= 16
    assert await db.fetchval("select jsonb_agg(to_jsonb(p) order by catalogue_id)::text from tcg.catalogue_product_profiles p") == before
    print(f"PASS: {done} scoped pages over {', '.join(ROUTES)}; paging, counts, set tiles, owner stock, saved keys, searches; no row changed")


async def main(pglite=False):
    if pglite:
        db = await PGliteConnection.open()
    else:
        parsed = urlsplit(dsn := os.environ["COMIC_SCOPE_TEST_DSN"])
        assert parsed.hostname in ("localhost", "127.0.0.1") and parsed.path == "/comic_scope_test", "Refusing a non-disposable database"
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
