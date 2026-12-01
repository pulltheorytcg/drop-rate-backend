"""Plan 23 WP-S: the scan lookup is exact, one game, capped and index-only.

Lesson of 29 Nov 2026: a scan must never walk a whole catalogue.
"""
import asyncio
import re

from fastapi import HTTPException
import pytest
import pytest_asyncio

from app import r2_first_catalogue as codec
from app import r2_first_service as service
from app import recognition_r2_reference as scan

from plan23_storage_fixtures import (
    MAGIC, YUGIOH, build, magic_catalogue, magic_rows, publication, yugioh_rows,
)


class Registry:
    """The only SQL a lookup may run: the registry existence check and read."""

    def __init__(self, publications):
        self.publications, self.calls = publications, []

    async def fetchval(self, sql, *args):
        self.calls.append(sql)
        assert "to_regclass('tcg_private.r2_first_catalogue_publications')" in sql
        return True

    async def fetch(self, sql, *args):
        self.calls.append(sql)
        assert "from tcg_private.r2_first_catalogue_publications" in sql and "limit 13" in sql
        return list(self.publications)


@pytest_asyncio.fixture(autouse=True)
async def runtime(monkeypatch):
    await service.close()
    monkeypatch.setenv("TCG_R2_FIRST_CATALOGUE_ENABLED", "true")
    monkeypatch.setattr(service, "_load_semaphore", asyncio.Semaphore(1))
    opened = []
    yield opened
    await service.close()
    for snapshot in opened:
        snapshot.close()


async def cached(runtime, rows, scope):
    snapshot = await build(rows, scope)
    runtime.append(snapshot)
    service._cache[snapshot.manifest_digest] = snapshot
    return snapshot


def traced(snapshot):
    statements = []
    snapshot._connection.set_trace_callback(statements.append)
    return statements


def plans(snapshot, statements):
    """EXPLAIN QUERY PLAN of every statement the lookup really ran."""
    snapshot._connection.set_trace_callback(None)
    details = []
    for statement in statements:
        if not statement.lstrip().lower().startswith("select"):
            continue
        details.extend(row[3] for row in snapshot._connection.execute("explain query plan " + statement))
    return details


@pytest.mark.asyncio
async def test_lookup_by_set_code_and_number_returns_only_that_printing(runtime):
    snapshot = await cached(runtime, magic_catalogue(), MAGIC)
    rows = snapshot.lookup(numbers=["401"], set_id="mh2", name="Lightning Bolt")
    assert {(row["set_id"], row["card_number"], row["name"]) for row in rows} == {("MH2", "401", "Lightning Bolt")}
    assert sorted(row["finish"] for row in rows) == ["etched", "foil", "nonfoil"]


@pytest.mark.asyncio
async def test_lookup_without_a_set_falls_back_to_exact_number_then_exact_name(runtime):
    snapshot = await cached(runtime, magic_catalogue(), MAGIC)
    by_number = snapshot.lookup(numbers=["401"])
    assert {row["name"] for row in by_number} == {"Lightning Bolt", "Counterspell"}
    assert all(row["set_id"] != "FUT" for row in by_number), "unreleased cards are never offered"
    by_name = snapshot.lookup(name="lightning BOLT")
    assert {row["set_id"] for row in by_name} == {"MH2", "2X2"}
    assert snapshot.lookup(name="Lightning") == [], "a partial name is not a match"
    assert snapshot.lookup(numbers=["40"]) == [], "a partial number is not a match"
    # A wrong set code with a right number still yields the number matches,
    # so the reviewer is not left empty-handed by one misread token.
    assert {row["set_id"] for row in snapshot.lookup(numbers=["401"], set_id="ZZZ")} == {"MH2", "2X2"}


@pytest.mark.asyncio
async def test_row_cap_holds_however_many_cards_share_a_number_or_a_name(runtime):
    rows = []
    for index in range(140):
        rows += magic_rows(f"land-{index}", "Island", f"S{index:03d}", f"Set {index}", "1", ["nonfoil", "foil"])
    snapshot = await cached(runtime, rows, MAGIC)
    assert snapshot.record_count == 280
    assert codec.MAX_LOOKUP_ROWS == 50 == service.REFERENCE_LOOKUP_LIMIT
    assert len(snapshot.lookup(numbers=["1"])) == 50
    assert len(snapshot.lookup(name="Island")) == 50
    assert len(snapshot.lookup(numbers=["1"], name="Island")) == 50
    assert len(snapshot.lookup(numbers=["1"], limit=7)) == 7
    for bad in (0, 51, 1000, "50", None):
        with pytest.raises(codec.R2FirstCatalogueError):
            snapshot.lookup(numbers=["1"], limit=bad)
    with pytest.raises(codec.R2FirstCatalogueError):
        snapshot.lookup(numbers=[str(n) for n in range(7)])
    with pytest.raises(codec.R2FirstCatalogueError):
        snapshot.lookup()  # nothing printed was read: no lookup at all
    connection = Registry([publication(snapshot)])
    found = await service.reference_lookup(connection, system_code="MAGIC_THE_GATHERING", card_number="1", name="Island")
    assert len(found) == 50
    for bad in (0, 51, 500):
        with pytest.raises(ValueError):
            await service.reference_lookup(connection, system_code="MAGIC_THE_GATHERING", card_number="1", limit=bad)


@pytest.mark.asyncio
async def test_every_statement_is_an_index_search_never_a_scan_or_a_text_search(runtime):
    rows = magic_catalogue()
    for index in range(300):
        rows += magic_rows(f"bulk-{index}", f"Bulk Card {index}", "BLK", "Bulk", str(1000 + index), ["nonfoil"])
    snapshot = await cached(runtime, rows, MAGIC)
    for arguments in ({"numbers": ["401"], "set_id": "MH2", "name": "Lightning Bolt"},
                      {"numbers": ["401", "0401"]}, {"name": "Lightning Bolt"},
                      {"numbers": ["9999"], "set_id": "MH2", "name": "No Such Card"}):
        statements = traced(snapshot)
        snapshot.lookup(**arguments)
        selects = [s for s in statements if s.lstrip().lower().startswith("select")]
        assert selects, arguments
        for statement in selects:
            lowered = statement.lower()
            assert "indexed by records_number" in lowered or "indexed by records_name" in lowered
            assert "search_text" not in lowered and "record_search" not in lowered
            assert "count(" not in lowered and " like " not in lowered and "instr(" not in lowered
            assert re.search(r"limit \d+$", lowered.strip())
        details = plans(snapshot, statements)
        assert details and all(not detail.startswith("SCAN") for detail in details), details
        assert any("USING INDEX records_n" in detail for detail in details), details


@pytest.mark.asyncio
async def test_no_lookup_runs_without_one_card_game_and_never_touches_another_game(runtime, monkeypatch):
    magic = await cached(runtime, magic_catalogue(), MAGIC)
    yugioh = await cached(runtime, yugioh_rows(), YUGIOH)
    connection = Registry([publication(magic), publication(yugioh)])
    for missing in ("", None, "SPORTS_CARDS", "FIGURES", "POKEMON_TCG", "magic_the_gathering"):
        with pytest.raises(ValueError):
            await service.reference_lookup(connection, system_code=missing, card_number="401")
    assert connection.calls == [], "a refused lookup reads nothing"
    queried = []
    real = codec.Snapshot.lookup

    def spy(self, **arguments):
        queried.append(self.system_code)
        return real(self, **arguments)

    monkeypatch.setattr(codec.Snapshot, "lookup", spy)
    found = await service.reference_lookup(connection, system_code="MAGIC_THE_GATHERING",
                                           card_number="401", set_code="MH2", name="Lightning Bolt")
    assert queried == ["MAGIC_THE_GATHERING"]
    assert found and all(row["system_code"] == "MAGIC_THE_GATHERING" for row in found)
    queried.clear()
    found = await service.reference_lookup(connection, system_code="YUGIOH", card_number="LOB-EN001")
    assert queried == ["YUGIOH"] and [row["card_number"] for row in found] == ["LOB-EN001"]
    # Nothing printed was read: no index is opened at all.
    queried.clear()
    assert await service.reference_lookup(connection, system_code="YUGIOH") == []
    assert queried == []
    # The only SQL is the small registry read; never a catalogue table.
    assert all("r2_first_catalogue_publications" in sql for sql in connection.calls)


def test_number_spellings_are_whole_token_rewrites_only():
    assert service.lookup_numbers("045/280") == ["045/280", "045", "45"]
    assert service.lookup_numbers(" 0401 ") == ["0401", "401"]
    assert service.lookup_numbers("LOB-EN001") == ["lob-en001"]
    assert service.lookup_numbers("0") == ["0"] and service.lookup_numbers("") == []
    assert len(service.lookup_numbers("0001/0002/0003")) <= codec.MAX_LOOKUP_NUMBERS


@pytest.mark.asyncio
async def test_storage_trouble_gives_no_candidates_and_never_raises(runtime, monkeypatch):
    snapshot = await cached(runtime, magic_catalogue(), MAGIC)
    connection = Registry([publication(snapshot)])
    wanted = {"system_code": "MAGIC_THE_GATHERING", "card_number": "401", "set_code": "MH2", "name": "Lightning Bolt"}
    assert len(await scan.r2_reference_candidates(connection, **wanted)) == 1

    # Cold index: the service says 503 and warms in the background; the scan
    # lookup turns that into "no storage candidates" plus a recorded reason.
    service._cache.clear()
    monkeypatch.setattr(service, "_load", lambda publication: asyncio.sleep(0))
    with pytest.raises(HTTPException) as cold:
        await service.reference_lookup(connection, **wanted)
    assert cold.value.status_code == 503
    errors = []
    assert await scan.r2_reference_candidates(connection, **wanted, errors=errors) == []
    assert errors == [{"provider": "Storage catalogue", "reason": "STORAGE_CATALOGUE_UNAVAILABLE", "retryable": True}]

    for failure in (codec.R2FirstCatalogueError("corrupt"), RuntimeError("storage down"), OSError("disk")):
        async def broken(*args, **kwargs):
            raise failure
        monkeypatch.setattr(service, "reference_lookup", broken)
        errors = []
        assert await scan.r2_reference_candidates(connection, **wanted, errors=errors) == []
        assert errors and errors[0]["reason"] == "STORAGE_CATALOGUE_UNAVAILABLE"

    # Feature off, or a game with no storage-file catalogue: nothing is read.
    lookup = []
    async def recording(*args, **kwargs):
        lookup.append(kwargs)
        return []
    monkeypatch.setattr(service, "reference_lookup", recording)
    assert await scan.r2_reference_candidates(connection, **{**wanted, "system_code": "POKEMON_TCG"}) == []
    assert await scan.r2_reference_candidates(connection, **{**wanted, "system_code": "ONE_PIECE_CARD_GAME"}) == []
    monkeypatch.setenv("TCG_R2_FIRST_CATALOGUE_ENABLED", "false")
    assert await scan.r2_reference_candidates(connection, **wanted) == []
    assert lookup == []
