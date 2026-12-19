"""Highest value first for the file-stored catalogues, and the default browse order.

The catalogue files are real (built, uploaded to a local store and loaded by the
codec). The guide table is a stand-in that answers the two value-order queries by
the rule written in them; set R2_VALUE_SORT_TEST_DSN to run the same scenarios
against a real PostgreSQL built from the migration files instead.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
import pytest
import pytest_asyncio

from app import browse_order
from app import catalogue_browser as browser
from app import r2_collectible_browse
from app import r2_first_cardmarket as cardmarket
from app import r2_first_catalogue as codec
from app import r2_first_service as service
from app import r2_first_value_sort as value_sort

ROOT = Path(__file__).resolve().parents[1]
OWNER = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime.now(timezone.utc)
DSN = os.getenv("R2_VALUE_SORT_TEST_DSN", "")


def card(provider_id, name, **changes):
    value = {"provider": "ygoprodeck", "system_code": "YUGIOH", "language": "English",
             "provider_id": provider_id, "product_type": "CARD", "name": name,
             "set_id": "ABC", "set_name": "Fixture Set", "card_number": "ABC-EN001",
             "rarity": "Rare", "finish": None, "release_date": None,
             "source_url": "https://db.ygoprodeck.com/api/v7/cardinfo.php"}
    value.update(changes)
    return value


class LocalObjects:
    def __init__(self):
        self.objects = {}

    def put_verified_reference_snapshot(self, raw):
        digest = hashlib.sha256(raw).hexdigest()
        self.objects[digest] = raw
        return {"sha256": digest, "verified": True}

    def read_verified_reference_snapshot(self, digest):
        return self.objects[digest]


def publication(snapshot):
    manifest = snapshot.manifest
    return {**{key: manifest[key] for key in ("provider", "system_code", "language", "source_url",
            "source_revision", "permission_ref", "record_count", "raw_bytes")},
            "manifest_sha256": snapshot.manifest_digest, "active": True}


def guide(snapshot, key, value, **changes):
    row = {"reference_key": key, "system_code": snapshot.system_code,
           "source_manifest_sha256": snapshot.manifest_digest, "cardmarket_product_id": 1,
           "match_basis": "MTGJSON_MCM_ID", "market_value_minor": value, "market_value_high_minor": None,
           "quotes": "[]", "observed_at": NOW - timedelta(hours=2), "expires_at": NOW + timedelta(days=5)}
    row.update(changes)
    return row


def shown(row):
    # r2_first_cardmarket.SHOWN_GUIDE_RULE, in Python.
    return row["expires_at"] > datetime.now(timezone.utc) and row["observed_at"] > datetime.now(timezone.utc) - timedelta(days=7)


class Connection:
    """Stand-in SQL: the registry, owner links and the guide table's three reads."""

    def __init__(self, publications=(), guides=()):
        self.publications, self.guides = list(publications), list(guides)
        self.table_ready, self.owned, self.calls, self.fail = True, [], [], None

    async def fetchval(self, sql, *args):
        assert "to_regclass" in sql
        return self.table_ready if "r2_first_cardmarket_guides" in sql else True

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if "r2_first_catalogue_publications" in sql:
            return [dict(row) for row in self.publications]
        if "R2_FIRST_VALUE_ORDER_KEYED" in sql:
            if self.fail:
                raise self.fail
            keys, manifests, limit, offset = args
            assert value_sort.SHOWN_GUIDE_RULE.split(" and ")[0] in sql and len(keys) <= value_sort.KEY_LIMIT
            price = {g["reference_key"]: g["market_value_minor"] for g in self.guides
                     if shown(g) and g["source_manifest_sha256"] in manifests}
            sign = -1 if "g.market_value_minor desc" in sql else 1
            rows = sorted(enumerate(keys), key=lambda pair: (pair[1] not in price,
                                                            sign * price.get(pair[1], 0), pair[0]))
            return [{"key": key, "market_value_minor": price.get(key)} for _, key in rows[offset:offset + limit]]
        if "R2_FIRST_VALUE_ORDER_WALK" in sql:
            if self.fail:
                raise self.fail
            systems, manifests, limit, *cursor = args
            descending = "order by market_value_minor desc,reference_key desc" in sql
            rows = [g for g in self.guides if shown(g) and g["system_code"] in systems
                    and g["source_manifest_sha256"] in manifests]
            rows.sort(key=lambda g: (g["market_value_minor"], g["reference_key"]), reverse=descending)
            if cursor:
                assert "($4::bigint,$5::text)" in sql
                after = tuple(cursor)
                rows = [g for g in rows if ((g["market_value_minor"], g["reference_key"]) < after if descending
                                            else (g["market_value_minor"], g["reference_key"]) > after)]
            return [dict(g) for g in rows[:limit]]
        if "tcg.r2_first_cardmarket_guides" in sql:
            assert sql == cardmarket.READ_SQL
            return [dict(g) for g in self.guides if g["reference_key"] in args[0] and shown(g)]
        if "R2_FIRST_OWNER_PHOTOS" in sql:
            return []
        assert "r2_first_catalogue_links" in sql
        if isinstance(args[1], list):
            return []
        return [{"reference_key": key, "catalogue_id": None, "owned_quantity": 1,
                 "owned_value_minor": None, "unknown_values": 1} for key in self.owned]

    @property
    def stand_in(self):
        return self

    @property
    def value_reads(self):
        return [sql for sql, _ in self.calls if "R2_FIRST_VALUE_ORDER" in sql]


class PostgresConnection:
    """The same reads against a real table (R2_VALUE_SORT_TEST_DSN)."""

    def __init__(self, real, stand_in):
        self.real, self.stand_in = real, stand_in

    async def fetchval(self, sql, *args):
        return await self.stand_in.fetchval(sql, *args)

    async def fetch(self, sql, *args):
        if "r2_first_cardmarket_guides" not in sql:
            return await self.stand_in.fetch(sql, *args)
        self.stand_in.calls.append((sql, args))
        return [dict(row) for row in await self.real.fetch(sql, *args)]

    def __getattr__(self, name):
        return getattr(self.stand_in, name)


@pytest_asyncio.fixture(autouse=True)
async def runtime(monkeypatch):
    await service.close()
    monkeypatch.setenv("TCG_R2_FIRST_CATALOGUE_ENABLED", "true")
    monkeypatch.setenv("TCG_R2_VALUE_SORT_ENABLED", "true")
    monkeypatch.delenv("TCG_BROWSE_DEFAULT_VALUE_ORDER", raising=False)
    monkeypatch.setenv("TCG_ALLOWED_SPORTS", "")
    monkeypatch.setattr(service, "_load_semaphore", asyncio.Semaphore(1))
    monkeypatch.setattr(cardmarket, "_table_ready", None)
    yield
    await service.close()


@pytest_asyncio.fixture
async def world(monkeypatch):
    """make(rows, **scope) loads a real snapshot; connect(guides) returns the SQL to use."""
    store, opened, real = LocalObjects(), [], []
    monkeypatch.setattr(service, "storage", lambda: store)

    async def make(rows, revision="fixture:one", **scope):
        args = {"provider": "ygoprodeck", "system_code": "YUGIOH", "language": "English",
                "source_url": "https://db.ygoprodeck.com/api/v7/cardinfo.php",
                "source_revision": revision, "permission_ref": "https://ygoprodeck.com/api-guide/"}
        args.update(scope)
        rows = [{**row, **{k: args[k] for k in ("provider", "system_code", "language")}} for row in rows]
        manifest = await codec.upload_and_verify(codec.prepare_catalogue(rows, **args), store)
        snapshot = await codec.load_catalogue(manifest, store)
        opened.append(snapshot)
        service._cache[snapshot.manifest_digest] = snapshot
        return snapshot

    async def connect(guides=(), snapshots=None):
        stand_in = Connection([publication(s) for s in (snapshots or opened)], guides)
        if not DSN:
            return stand_in
        import asyncpg
        connection = await asyncpg.connect(DSN)
        real.append(connection)
        for role in ("anon", "authenticated", "service_role", "tcg_api"):
            if not await connection.fetchval("select 1 from pg_roles where rolname=$1", role):
                await connection.execute(f"create role {role}")
        await connection.execute("drop schema if exists tcg cascade; create schema tcg;")
        await connection.execute("create function tcg.current_user_id() returns uuid language sql as 'select null::uuid';"
                                 "create function tcg.is_platform_admin() returns boolean language sql as 'select true';")
        for name in ("20261128140000_r2_first_cardmarket_guides.sql",
                     "20261219130000_r2_guides_value_order_index.sql"):
            await connection.execute((ROOT / "database/migrations" / name).read_text())
        for g in guides:
            await connection.execute(
                "insert into tcg.r2_first_cardmarket_guides(reference_key,system_code,source_manifest_sha256,"
                "cardmarket_product_id,match_basis,market_value_minor,quotes,observed_at,expires_at)"
                " values($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9)", *(g[k] for k in (
                    "reference_key", "system_code", "source_manifest_sha256", "cardmarket_product_id",
                    "match_basis", "market_value_minor", "quotes", "observed_at", "expires_at")))
        return PostgresConnection(connection, stand_in)

    yield SimpleNamespace(make=make, connect=connect)
    for connection in real:
        await connection.close()
    for snapshot in opened:
        snapshot.close()


def key_of(snapshot, provider_id):
    return codec.stable_key(snapshot.provider, snapshot.system_code, snapshot.language, provider_id)


async def names(connection, **options):
    page = await service.browse(connection, owner_id=OWNER, **{"system_code": "YUGIOH", "limit": 40, **options})
    return [row["name"] for row in page["items"]], page


async def every_page(connection, size, **options):
    seen, offset = [], 0
    while True:
        page = await service.browse(connection, owner_id=OWNER, limit=size, offset=offset,
                                    **{"system_code": "YUGIOH", **options})
        seen.extend(page["items"])
        if not page["has_more"]:
            return seen
        assert len(page["items"]) == size
        offset += size


SET = [card("a", "Apple"), card("b", "Banana"), card("c", "Cherry"), card("d", "Damson"),
       card("e", "Elder"), card("f", "Fig"), card("g", "Grape", set_id="XYZ", set_name="Other Set")]
PRICES = {"a": 300, "c": 9000, "d": 300, "f": 45, "g": 70000}


async def priced_set(world, **changes):
    snapshot = await world.make(SET)
    prices = {**PRICES, **changes}
    connection = await world.connect([guide(snapshot, key_of(snapshot, pid), value)
                                      for pid, value in prices.items() if value])
    return snapshot, connection


@pytest.mark.asyncio
async def test_highest_value_first_and_unpriced_last_in_name_order(world):
    _, connection = await priced_set(world)
    listed, page = await names(connection, sort="value_desc")
    assert listed == ["Grape", "Cherry", "Apple", "Damson", "Fig", "Banana", "Elder"]
    assert page["price_sort_available"] is True and page["total_count"] == 7 and not page["has_more"]
    # The order is the price each row shows, and every unpriced row is still there.
    shown_prices = [row.get("market_value_minor") for row in page["items"]]
    assert shown_prices == [70000, 9000, 300, 300, 45, None, None]
    listed, _ = await names(connection, sort="value_asc")
    assert listed == ["Fig", "Apple", "Damson", "Cherry", "Grape", "Banana", "Elder"]
    assert len(connection.value_reads) == 2, "one value-order query per page"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 2, 3, 5])
@pytest.mark.parametrize("sort", ["value_desc", "value_asc"])
async def test_pages_cross_the_priced_unpriced_boundary_without_gaps_or_repeats(world, size, sort):
    _, connection = await priced_set(world)
    whole, _ = await names(connection, sort=sort)
    paged = [row["name"] for row in await every_page(connection, size, sort=sort)]
    assert paged == whole and len(set(paged)) == 7


@pytest.mark.asyncio
async def test_equal_values_keep_name_order_in_both_directions(world):
    _, connection = await priced_set(world, b=300, e=300)
    assert (await names(connection, sort="value_desc"))[0] == [
        "Grape", "Cherry", "Apple", "Banana", "Damson", "Elder", "Fig"]
    assert (await names(connection, sort="value_asc"))[0] == [
        "Fig", "Apple", "Banana", "Damson", "Elder", "Cherry", "Grape"]


@pytest.mark.asyncio
async def test_filters_apply_before_the_order_and_the_count(world):
    snapshot, connection = await priced_set(world)
    listed, page = await names(connection, sort="value_desc", set_id="ABC")
    assert listed == ["Cherry", "Apple", "Damson", "Fig", "Banana", "Elder"] and page["total_count"] == 6
    assert (await names(connection, sort="value_desc", q="an"))[0] == ["Banana"]
    assert (await names(connection, sort="value_desc", q="fixture", limit=2))[0] == ["Cherry", "Apple"]
    assert (await names(connection, sort="value_desc", product_type="FIGURE"))[0] == []
    assert (await names(connection, sort="value_desc", language="Japanese"))[0] == []
    connection.stand_in.owned = [key_of(snapshot, "f"), key_of(snapshot, "b"), key_of(snapshot, "g")]
    assert (await names(connection, sort="value_desc", owned="owned"))[0] == ["Grape", "Fig", "Banana"]
    assert (await names(connection, sort="value_desc", owned="not_owned"))[0] == [
        "Cherry", "Apple", "Damson", "Elder"]
    saved = [key_of(snapshot, "e"), key_of(snapshot, "d"), key_of(snapshot, "c")]
    assert (await names(connection, sort="value_asc", system_code="", keys=saved))[0] == ["Damson", "Cherry", "Elder"]


@pytest.mark.asyncio
async def test_a_guide_the_page_would_not_show_is_ordered_as_unpriced(world):
    snapshot = await world.make(SET[:4])
    k = lambda pid: key_of(snapshot, pid)
    connection = await world.connect([
        guide(snapshot, k("a"), 99999, expires_at=NOW - timedelta(minutes=1)),            # expired
        guide(snapshot, k("b"), 88888, observed_at=NOW - timedelta(days=8),
              expires_at=NOW + timedelta(days=1)),                                         # too old to show
        guide(snapshot, k("c"), 77777, source_manifest_sha256="f" * 64),                   # another file generation
        guide(snapshot, k("d"), 5)])
    listed, page = await names(connection, sort="value_desc")
    assert listed == ["Damson", "Apple", "Banana", "Cherry"]
    assert [row.get("market_value_minor") for row in page["items"]] == [5, None, None, None]


@pytest.mark.asyncio
async def test_no_prices_at_all_is_name_order_and_still_a_true_value_order(world):
    await world.make(SET)
    connection = await world.connect([])
    listed, page = await names(connection, sort="value_desc")
    assert listed == sorted(listed) and len(listed) == 7 and page["price_sort_available"] is True
    paged = [row["name"] for row in await every_page(connection, 3, sort="value_desc")]
    assert paged == listed


@pytest.mark.asyncio
async def test_guide_table_not_created_yet_reads_no_guides_and_lists_by_name(world):
    await world.make(SET)
    connection = await world.connect([])
    connection.stand_in.table_ready = False
    listed, page = await names(connection, sort="value_desc")
    assert listed == sorted(listed) and page["total_count"] == 7
    assert not [sql for sql, _ in connection.calls if "r2_first_cardmarket_guides" in sql]


@pytest.mark.asyncio
async def test_switch_off_keeps_the_previous_name_order_and_says_so(world, monkeypatch):
    monkeypatch.setenv("TCG_R2_VALUE_SORT_ENABLED", "false")
    _, connection = await priced_set(world)
    listed, page = await names(connection, sort="value_desc")
    assert listed == sorted(listed) and page["price_sort_available"] is False
    assert connection.value_reads == []


@pytest.mark.asyncio
async def test_same_request_twice_gives_the_same_page_and_writes_nothing(world):
    _, connection = await priced_set(world)
    first = await names(connection, sort="value_desc", limit=3, offset=2)
    second = await names(connection, sort="value_desc", limit=3, offset=2)
    assert first == second
    assert all(re.match(r"\s*(--[^\n]*\n)?\s*select", sql, re.I) for sql, _ in connection.calls)


@pytest.mark.asyncio
async def test_a_failed_guide_read_fails_the_request_and_never_shows_a_wrong_order(world):
    if DSN:
        pytest.skip("stand-in failure only")
    _, connection = await priced_set(world)
    connection.stand_in.fail = OSError("connection lost")
    with pytest.raises(OSError):
        await names(connection, sort="value_desc")


# ---- a listing too large to send as keys: the guides are walked in value order


@pytest.fixture
def small_bounds(monkeypatch):
    monkeypatch.setattr(value_sort, "KEY_LIMIT", 3)
    monkeypatch.setattr(value_sort, "CHUNK_MIN", 2)
    monkeypatch.setattr(value_sort, "CHUNK_MAX", 3)


def walk_order(snapshots, guides, descending=True, keep=lambda row: True):
    """What the walk must return: priced by (value, key), then unpriced by (name, key)."""
    rows = {}
    for snapshot in snapshots:
        for row in snapshot.iter_rows():
            if keep(row):
                rows[row["key"]] = row
    price = {g["reference_key"]: g["market_value_minor"] for g in guides if shown(g)
             and g["reference_key"] in rows and g["source_manifest_sha256"] in {s.manifest_digest for s in snapshots}}
    priced = sorted(price, key=lambda key: (price[key], key), reverse=descending)
    unpriced = sorted((key for key in rows if key not in price), key=lambda key: (rows[key]["name"].casefold(), key))
    return [rows[key]["name"] for key in [*priced, *unpriced]]


async def two_games(world):
    yugioh = await world.make([card(str(i), f"Card {i:02d}") for i in range(14)])
    lorcana = await world.make([card(str(i), f"Glimmer {i:02d}") for i in range(9)], provider="lorcast",
                               system_code="DISNEY_LORCANA", source_url="https://api.lorcast.com/v0/cards",
                               permission_ref="https://lorcast.com/docs/api")
    values = [500, 20, 500, 7, 500, 1200, 20, 3, 88000, 20]
    guides = [guide(yugioh, key_of(yugioh, str(i)), value) for i, value in enumerate(values)]
    guides += [guide(lorcana, key_of(lorcana, str(i)), value) for i, value in enumerate([500, 9, 40000, 20, 6])]
    # A guide left behind for a card no longer in the file, and one for an unreleased card.
    guides.append(guide(yugioh, "x:" + "e" * 64, 999999))
    return yugioh, lorcana, guides


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", ["value_desc", "value_asc"])
@pytest.mark.parametrize("size", [1, 4, 40])
async def test_walk_orders_a_whole_category_across_games_and_pages_exactly_once(world, small_bounds, sort, size):
    yugioh, lorcana, guides = await two_games(world)
    connection = await world.connect(guides)
    expected = walk_order([yugioh, lorcana], guides, descending=sort == "value_desc")
    paged = [row["name"] for row in await every_page(connection, size, sort=sort, system_code="", category="TCG")]
    assert paged == expected and len(paged) == len(set(paged)) == 23
    assert all("R2_FIRST_VALUE_ORDER_WALK" in sql for sql in connection.value_reads)


@pytest.mark.asyncio
async def test_walk_first_page_of_one_game_is_one_indexed_read(world, small_bounds, monkeypatch):
    # Production reads at least 250 guides at a time, so one leftover guide costs no second read.
    monkeypatch.setattr(value_sort, "CHUNK_MIN", 5)
    monkeypatch.setattr(value_sort, "CHUNK_MAX", 5)
    yugioh, _, guides = await two_games(world)
    connection = await world.connect(guides)
    listed, page = await names(connection, sort="value_desc", limit=2)
    assert listed == walk_order([yugioh], guides)[:2] and page["has_more"] and page["total_count"] == 14
    assert [row["market_value_minor"] for row in page["items"]] == [88000, 1200]
    assert len(connection.value_reads) == 1
    assert connection.calls[[sql for sql, _ in connection.calls].index(connection.value_reads[0])][1][0] == ["YUGIOH"]


@pytest.mark.asyncio
async def test_walk_applies_search_ownership_and_release_filters(world, small_bounds):
    yugioh, lorcana, guides = await two_games(world)
    connection = await world.connect(guides)
    odd = lambda row: row["system_code"] == "YUGIOH" and row["name"].endswith(("1", "3", "5", "7", "9"))
    listed = [row["name"] for row in await every_page(connection, 3, sort="value_desc", q="card", set_id="ABC")]
    assert listed == walk_order([yugioh], guides)
    connection.stand_in.owned = [key for key in (key_of(yugioh, str(i)) for i in range(14)) if int(
        yugioh.get(key)["name"][-2:]) % 2 == 0]
    listed = [row["name"] for row in await every_page(connection, 2, sort="value_desc", owned="not_owned")]
    assert listed == walk_order([yugioh], guides, keep=odd) and len(listed) == 7


@pytest.mark.asyncio
async def test_walk_skips_guides_for_unreleased_or_removed_cards(world, small_bounds):
    future = (NOW + timedelta(days=30)).date().isoformat()
    snapshot = await world.make([card(str(i), f"Card {i}") for i in range(5)]
                                + [card("soon", "Coming Soon", release_date=future)])
    guides = [guide(snapshot, key_of(snapshot, "soon"), 500000), guide(snapshot, "x:" + "d" * 64, 400000),
              guide(snapshot, key_of(snapshot, "3"), 10)]
    connection = await world.connect(guides)
    listed, page = await names(connection, sort="value_desc")
    assert listed == ["Card 3", "Card 0", "Card 1", "Card 2", "Card 4"] and page["total_count"] == 5


@pytest.mark.asyncio
async def test_walk_with_no_guides_lists_by_name_after_one_empty_read(world, small_bounds):
    await world.make([card(str(i), f"Player {i:02d}") for i in range(8)], provider="sportscardchecklist",
                     system_code="SPORTS_CARDS", source_url="https://www.sportscardchecklist.com/",
                     permission_ref="https://www.sportscardchecklist.com/")
    connection = await world.connect([])
    paged = [row["name"] for row in await every_page(connection, 3, sort="value_desc", system_code="SPORTS_CARDS")]
    assert paged == [f"Player {i:02d}" for i in range(8)]


@pytest.mark.asyncio
async def test_walk_that_would_read_past_its_bound_asks_for_a_narrower_list(world, small_bounds, monkeypatch):
    _, _, guides = await two_games(world)
    connection = await world.connect(guides)
    monkeypatch.setattr(value_sort, "WALK_LIMIT", 4)
    with pytest.raises(HTTPException) as refused:
        await names(connection, sort="value_desc", limit=10)
    assert refused.value.status_code == 422


# ---- the query text, the shown-price rule and the migration


def test_the_order_uses_the_same_rule_as_the_price_the_page_shows():
    rule = cardmarket.SHOWN_GUIDE_RULE
    assert rule == "expires_at>now() and observed_at>now()-interval '7 days'"
    assert cardmarket.READ_SQL.endswith("where reference_key=any($1::text[]) and " + rule)
    for sql in (value_sort.walk_sql(True, resume=False), value_sort.walk_sql(False, resume=True)):
        assert rule in sql and "source_manifest_sha256=any($2::text[])" in sql and "where system_code=s.code" in sql
    keyed = value_sort.keyed_sql(True)
    assert "g.expires_at>now() and g.observed_at>now()-interval '7 days'" in keyed
    assert "g.source_manifest_sha256=any($2::text[])" in keyed
    assert "order by (g.market_value_minor is null),g.market_value_minor desc,k.ord" in keyed
    assert "(market_value_minor,reference_key)<($4::bigint,$5::text)" in value_sort.walk_sql(True, resume=True)
    assert "(market_value_minor,reference_key)>($4::bigint,$5::text)" in value_sort.walk_sql(False, resume=True)
    for sql in (keyed, value_sort.walk_sql(True, resume=False)):
        assert not re.search(r"\b(insert|update|delete|create|drop|alter)\b", sql, re.I)


def test_migration_adds_only_the_value_order_index():
    sql = (ROOT / "database/migrations/20261219130000_r2_guides_value_order_index.sql").read_text()
    body = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    assert " ".join(body.split()) == ("begin; create index if not exists r2_first_cardmarket_guides_value_idx "
                                      "on tcg.r2_first_cardmarket_guides (system_code, market_value_minor, reference_key); commit;")


# ---- which order a list takes when none was chosen


@pytest.mark.parametrize("mode,r2_sort,file_stored,library", [
    (None, True, "newest", "newest"), ("off", True, "newest", "newest"), ("nonsense", True, "newest", "newest"),
    ("files", True, "value_desc", "newest"), ("all", True, "value_desc", "value_desc"),
    ("files", False, "newest", "newest"), ("all", False, "newest", "value_desc"),
])
def test_default_order_follows_the_switch(monkeypatch, mode, r2_sort, file_stored, library):
    if mode is not None:
        monkeypatch.setenv("TCG_BROWSE_DEFAULT_VALUE_ORDER", mode)
    monkeypatch.setenv("TCG_R2_VALUE_SORT_ENABLED", "true" if r2_sort else "false")
    assert browse_order.default_sort("", file_stored=True) == file_stored
    assert browse_order.default_sort("", file_stored=False) == library
    # A typed search and a slab suggestion pool keep best match first; a chosen order is kept.
    assert browse_order.default_sort("", q=" luffy ", file_stored=True) == "newest"
    assert browse_order.default_sort("", suggestions=True) == "newest"
    for chosen in ("newest", "name", "number", "value_asc", "value_desc"):
        assert browse_order.default_sort(chosen, q="x", file_stored=True) == chosen


@pytest.fixture
def route(monkeypatch):
    """The products route with its database and both catalogue backends recorded."""
    from contextlib import asynccontextmanager
    seen = SimpleNamespace(file_sort=None, library_sort=None, collectible_sort=None)
    sources = [{"system_code": "MAGIC_THE_GATHERING"}, {"system_code": "SPORTS_CARDS"}]

    @asynccontextmanager
    async def user_connection(*args, **options):
        yield object()

    async def publications(connection):
        return sources

    async def file_browse(connection, **options):
        seen.file_sort = options["sort"]
        return {"items": [], "has_more": False, "offset": 0, "total_count": 0}

    async def collectibles(connection, **options):
        seen.collectible_sort = options["sort"]
        return {"items": [], "has_more": False, "offset": 0, "total_count": 0}

    async def library_fetch(connection, query, params, live, **options):
        seen.library_sort = "value_desc" if browser.REFERENCE_VALUES_CTE in query else "other"
        return []

    async def nothing(*args, **kwargs):
        return None

    async def empty(*args, **kwargs):
        return {}

    async def unchanged(connection, rows, *args, **kwargs):
        return rows

    monkeypatch.setattr(browser, "user_connection", user_connection)
    monkeypatch.setattr(browser, "delivery_enabled", lambda: False)
    monkeypatch.setattr(browser, "_r2_first_publications", publications)
    monkeypatch.setattr(browser.r2_first_service, "browse", file_browse)
    monkeypatch.setattr(r2_collectible_browse, "browse_collectibles", collectibles)
    monkeypatch.setattr(browser.catalogue_r2_live, "enabled", lambda *args: False)
    monkeypatch.setattr(browser.catalogue_r2_live, "read", nothing)
    monkeypatch.setattr(browser.catalogue_r2_live, "fetch", library_fetch)
    monkeypatch.setattr(browser, "read_shared_prices", empty)
    for name in ("add_reference_history", "add_asking_estimates", "add_uk_eu_estimates", "with_book_details",
                 "with_collectible_details", "attach_persisted_cardmarket_prices"):
        monkeypatch.setattr(browser, name, unchanged)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="value-order-test"))

    async def ask(**changes):
        options = dict(q="", system_code="", language="", set_id="", provider=None, product_type="",
                       owned="all", category="", sort="", keys=None, slab_number="", slab_name="",
                       slab_set="", limit=40, offset=0)
        options.update(changes)
        result = await browser.products(request, SimpleNamespace(user_id=OWNER), {"owner_id": OWNER}, **options)
        return result, seen
    return ask


@pytest.mark.asyncio
async def test_route_default_is_unchanged_while_the_switch_is_off(route):
    result, seen = await route(system_code="MAGIC_THE_GATHERING", category="TCG")
    assert seen.file_sort == "newest" and result["sort"] == "newest"
    result, seen = await route(system_code="POKEMON_TCG", category="TCG")
    assert seen.library_sort == "other" and result["sort"] == "newest"
    result, seen = await route(system_code="SPORTS_CARDS", category="SPORTS")
    assert seen.collectible_sort == "newest" and result["sort"] == "newest"


@pytest.mark.asyncio
async def test_route_files_mode_orders_file_stored_lists_by_value_and_leaves_the_library(route, monkeypatch):
    monkeypatch.setenv("TCG_BROWSE_DEFAULT_VALUE_ORDER", "files")
    result, seen = await route(system_code="MAGIC_THE_GATHERING", category="TCG", set_id="LEA")
    assert seen.file_sort == "value_desc" and result["sort"] == "value_desc"
    result, seen = await route(system_code="SPORTS_CARDS", category="SPORTS")
    assert seen.collectible_sort == "value_desc" and result["sort"] == "value_desc"
    result, seen = await route(system_code="POKEMON_TCG", category="TCG")
    assert seen.library_sort == "other" and result["sort"] == "newest"
    # A typed search keeps best match first; a chosen order is passed through untouched.
    result, seen = await route(system_code="MAGIC_THE_GATHERING", q="black lotus")
    assert seen.file_sort == "newest" and result["sort"] == "newest"
    result, seen = await route(system_code="MAGIC_THE_GATHERING", sort="name")
    assert seen.file_sort == "name" and result["sort"] == "name"
    result, seen = await route(system_code="MAGIC_THE_GATHERING", slab_name="Black Lotus")
    assert seen.file_sort == "newest"


@pytest.mark.asyncio
async def test_route_all_mode_also_orders_the_database_library_by_value(route, monkeypatch):
    monkeypatch.setenv("TCG_BROWSE_DEFAULT_VALUE_ORDER", "all")
    result, seen = await route(system_code="POKEMON_TCG", category="TCG")
    assert seen.library_sort == "value_desc" and result["sort"] == "value_desc"
    result, seen = await route(system_code="POKEMON_TCG", category="TCG", q="pikachu")
    assert seen.library_sort == "other" and result["sort"] == "newest"
    result, seen = await route(system_code="POKEMON_TCG", category="TCG", sort="oldest")
    assert seen.library_sort == "other" and result["sort"] == "oldest"


# ---- pages that merge database rows with file-stored rows


def test_mixed_page_orders_both_kinds_by_the_price_on_the_row():
    rows = [
        {"key": "r:" + "1" * 32, "name": "Zoro", "market_value_minor": 1500},
        {"key": "x:" + "2" * 64, "name": "Black Lotus", "market_value_minor": 90000},
        {"key": "r:" + "3" * 32, "name": "Nami", "market_value_minor": None},
        {"key": "x:" + "4" * 64, "name": "Ancient Tomb", "market_value_minor": 1500},
        {"key": "x:" + "5" * 64, "name": "Bayou", "market_value_minor": None},
        {"key": "c:6", "name": "Chopper", "market_value_minor": 20},
    ]
    high = [row["name"] for row in browser._sort_explicit_reference_rows(rows, sort="value_desc")]
    assert high == ["Black Lotus", "Ancient Tomb", "Zoro", "Chopper", "Bayou", "Nami"]
    low = [row["name"] for row in browser._sort_explicit_reference_rows(rows, sort="value_asc")]
    assert low == ["Chopper", "Ancient Tomb", "Zoro", "Black Lotus", "Bayou", "Nami"]
    assert browser._sort_explicit_reference_rows([dict(r, market_value_minor=None) for r in rows],
                                                 sort="value_desc")[0]["name"] == "Ancient Tomb"


@pytest.mark.asyncio
async def test_collectibles_read_each_backend_by_name_and_order_the_merged_rows_by_value(monkeypatch):
    asked = {}

    async def references(connection, **options):
        asked["file"] = options["sort"]
        return {"has_more": False, "items": [
            {"key": "x:" + "1" * 64, "name": "Bellingham", "market_value_minor": None},
            {"key": "x:" + "2" * 64, "name": "Mbappe", "market_value_minor": 4000}]}

    async def canonical(connection, query, params, live):
        asked["library_value_query"] = browser.REFERENCE_VALUES_CTE in query
        return [{"key": "c:1", "name": "Haaland", "market_value_minor": 9000},
                {"key": "c:2", "name": "Ake", "market_value_minor": None}]

    async def details(connection, rows):
        return rows

    monkeypatch.setattr(r2_collectible_browse.r2_first_service, "browse", references)
    monkeypatch.setattr(r2_collectible_browse.catalogue_r2_live, "fetch", canonical)
    monkeypatch.setattr("app.catalogue_collectibles.with_collectible_details", details)
    page = await r2_collectible_browse.browse_collectibles(object(), owner_id=OWNER, system_code="SPORTS_CARDS",
                                                           category="SPORTS", sort="value_desc", limit=3)
    assert [row["name"] for row in page["items"]] == ["Haaland", "Mbappe", "Ake"]
    assert page["has_more"] and page["total_count"] == 4
    assert asked == {"file": "name", "library_value_query": False}
