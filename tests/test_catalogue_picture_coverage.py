"""Picture coverage of the storage-file catalogues in the CATALOGUE_COVERAGE receipt (19 Dec 2026).

Counts what the catalogue view would show; never loads a catalogue file; additive and switch-gated.
"""
import threading
from unittest.mock import AsyncMock

import pytest

from app import catalogue_coverage_context as context
from app import r2_first_catalogue as codec
from app import r2_first_service
from app.catalogue_coverage import coverage_summary
from tests.test_catalogue_coverage_by_line import GUIDES, LORCANA, MAGIC, PUBLICATIONS, ROWS, YUGIOH, publication

SCRYFALL = "0a1b2c3d-0000-4000-8000-00000000000{}"
LORCAST = "lorcast:crd_" + "a" * 31 + "{}"


def record(provider, system, provider_id, *, details=None, release="2020-01-01", n=0):
    return {"provider": provider, "system_code": system, "language": "English", "provider_id": provider_id,
            "product_type": "CARD", "name": f"Card {n}", "set_id": "SET", "set_name": "Set",
            "card_number": str(n), "rarity": None, "finish": None, "release_date": release,
            "source_url": "https://example.com/source", "details": details or {}}


class Counted:
    """Stand-in for a catalogue file in memory: records the calls made to it."""
    def __init__(self, values, error=None):
        self.values, self.error, self.calls, self.thread = values, error, [], None

    def count_released(self, path, accept):
        self.calls.append(path)
        self.thread = threading.current_thread()
        if self.error:
            raise self.error
        return sum(1 for value in self.values if accept(value))

    def finish_counts(self):
        return {}


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setattr(context.r2_first_service, "enabled", lambda: True)
    monkeypatch.setattr(context.r2_first_service, "sources", AsyncMock(return_value=PUBLICATIONS))
    monkeypatch.setattr(context.r2_first_service, "_cache", {})
    monkeypatch.setattr(context.r2_first_cardmarket, "_table_ready", True)
    monkeypatch.setattr(context, "_link_counts", {})
    monkeypatch.setenv(context.PICTURES_FLAG, "true")
    connection = AsyncMock()
    connection.fetchrow.return_value = {"database_bytes": 1, "default_read_only": "off"}
    connection.fetch.return_value = [
        {"system_code": system, "source_manifest_sha256": manifest, **counts}
        for (system, manifest), counts in GUIDES.items()]
    return connection


def held(monkeypatch, value):
    from app import yugioh_pictures
    monkeypatch.setattr(yugioh_pictures, "pictured_printings", AsyncMock(return_value=value))


def by_provider(found):
    return {row["provider"]: row for row in found["storage_file_pictures"]}


@pytest.mark.asyncio
async def test_switch_is_off_by_default_and_nothing_changes(reader, monkeypatch):
    monkeypatch.delenv(context.PICTURES_FLAG)
    assert context.pictures_enabled() is False
    magic = Counted([SCRYFALL.format(1)])
    context.r2_first_service._cache[MAGIC] = magic
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    assert "storage_file_pictures" not in found and magic.calls == []
    assert "pictures_by_line" not in coverage_summary(ROWS, found)


@pytest.mark.asyncio
async def test_counts_what_the_catalogue_view_shows_for_each_line(reader, monkeypatch):
    magic = Counted([SCRYFALL.format(n) for n in range(8)] + [None, "not-an-id"])
    lorcana = Counted([LORCAST.format(n) for n in range(5)] + ["lorcast:other"])
    yugioh = Counted(["ygoprodeck:a", "ygoprodeck:b", "ygoprodeck:c"])
    context.r2_first_service._cache.update({MAGIC: magic, LORCANA: lorcana, YUGIOH: yugioh})
    held(monkeypatch, frozenset({"ygoprodeck:a", "ygoprodeck:c", "ygoprodeck:gone"}))
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    lines = by_provider(found)
    assert lines["mtgjson"] == {
        "provider": "mtgjson", "system_code": "MAGIC_THE_GATHERING", "language": "English",
        "picture_feed": "SCRYFALL", "basis": "LINK_BUILT_FROM_STORED_ID", "released": 990,
        "with_picture": 8, "without_picture": 982, "status": "MEASURED", "reason": None}
    assert (lines["lorcast"]["with_picture"], lines["lorcast"]["picture_feed"]) == (5, "LORCAST")
    # Yu-Gi-Oh!: only printings whose copy we hold; a link is never counted.
    assert (lines["ygoprodeck"]["with_picture"], lines["ygoprodeck"]["without_picture"]) == (2, 398)
    assert lines["ygoprodeck"]["basis"] == "COPY_HELD_IN_OUR_STORAGE"
    assert (magic.calls, lorcana.calls, yugioh.calls) == (
        ["$.details.scryfall_id"], ["$.provider_id"], ["$.provider_id"])
    assert magic.thread is not threading.main_thread()     # counted off the event loop
    assert context.r2_first_service._leases == {}
    # Lines with no picture source say so; on-demand copies are not counted as pictures.
    assert lines["reviewed_figures"]["status"] == "NO_PICTURE_SOURCE"
    assert lines["cardcollectorcapital"]["with_picture"] == 0
    reader.execute.assert_not_called()
    # Earlier blocks are unchanged by the new one.
    summary = coverage_summary(ROWS, found)
    assert summary["by_line"] == coverage_summary(
        ROWS, {k: v for k, v in found.items() if k != "storage_file_pictures"})["by_line"]
    line = {(x["system_code"], x["source"]): x for x in summary["pictures_by_line"]}
    assert line[("YUGIOH", "STORAGE_FILE")] == {
        "system_code": "YUGIOH", "language": "English", "source": "STORAGE_FILE", "status": "MEASURED",
        "released": 400, "with_picture": 2, "without_picture": 398, "percent": 0.5, "reasons": []}
    assert line[("MAGIC_THE_GATHERING", "STORAGE_FILE")]["percent"] == 0.8
    # Two sports sources share a line: both have no picture source.
    assert line[("SPORTS_CARDS", "STORAGE_FILE")]["with_picture"] == 0
    # SQL lines: physical printings only, from the count the receipt already reads.
    assert line[("POKEMON_TCG", "REFERENCE_CARDS")] == {
        "system_code": "POKEMON_TCG", "language": "English", "source": "REFERENCE_CARDS",
        "status": "MEASURED", "released": 95, "with_picture": 0, "without_picture": 95, "percent": 0.0}


@pytest.mark.asyncio
async def test_a_file_not_in_memory_is_not_measured_and_is_never_loaded(reader, monkeypatch):
    load = AsyncMock(side_effect=AssertionError("must not load a catalogue file"))
    monkeypatch.setattr(context.r2_first_service, "_load", load)
    held(monkeypatch, frozenset())
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    for provider in ("mtgjson", "lorcast", "ygoprodeck"):
        line = by_provider(found)[provider]
        assert (line["status"], line["with_picture"], line["reason"]) == (
            "NOT_MEASURED", None, "CATALOGUE_FILE_NOT_IN_MEMORY")
    line = next(x for x in coverage_summary(ROWS, found)["pictures_by_line"] if x["system_code"] == "YUGIOH")
    assert (line["status"], line["with_picture"], line["percent"]) == ("NOT_MEASURED", None, None)
    load.assert_not_called()


@pytest.mark.asyncio
async def test_link_counts_are_made_once_per_file_and_the_copy_count_every_time(reader, monkeypatch):
    magic, yugioh = Counted([SCRYFALL.format(1)]), Counted(["ygoprodeck:a"])
    context.r2_first_service._cache.update({MAGIC: magic, YUGIOH: yugioh})
    held(monkeypatch, frozenset())
    await context.read_catalogue_context(reader, ROWS)
    held(monkeypatch, frozenset({"ygoprodeck:a"}))
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    assert len(magic.calls) == 1 and len(yugioh.calls) == 2
    assert by_provider(found)["mtgjson"]["with_picture"] == 1
    assert by_provider(found)["ygoprodeck"]["with_picture"] == 1   # the copy job moved on


@pytest.mark.asyncio
async def test_one_failing_source_leaves_the_others_and_the_receipt_intact(reader, monkeypatch):
    context.r2_first_service._cache.update({
        MAGIC: Counted([], error=RuntimeError("closed")), LORCANA: Counted([LORCAST.format(1)]),
        YUGIOH: Counted(["ygoprodeck:a"])})
    held(monkeypatch, None)     # the copy record cannot be read: unknown, not zero
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    lines = by_provider(found)
    assert (lines["mtgjson"]["status"], lines["mtgjson"]["reason"]) == ("NOT_MEASURED", "COUNT_FAILED")
    assert (lines["ygoprodeck"]["with_picture"], lines["ygoprodeck"]["reason"]) == (None, "COPY_RECORD_UNAVAILABLE")
    assert lines["lorcast"]["with_picture"] == 1
    assert context.r2_first_service._leases == {}
    assert context._link_counts == {LORCANA: 1}      # a failed count is not remembered
    assert coverage_summary(ROWS, found)["by_line"]  # the price scoreboard is still there


@pytest.mark.asyncio
async def test_the_whole_picture_block_failing_never_fails_the_receipt(reader, monkeypatch):
    monkeypatch.setattr(context, "_picture_counts", AsyncMock(side_effect=RuntimeError("boom")))
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    assert "storage_file_pictures" not in found and found["published_sources"]


def test_counts_never_exceed_released_and_bad_counts_fail_closed():
    lines = context.picture_coverage(PUBLICATIONS, {MAGIC: 1000})
    magic = next(x for x in lines if x["provider"] == "mtgjson")
    assert (magic["with_picture"], magic["without_picture"]) == (990, 0)
    for bad in (-1, True, 2.5):
        with pytest.raises(ValueError, match="picture count"):
            context.picture_coverage(PUBLICATIONS, {MAGIC: bad})
    inactive = [{**publication("mtgjson", "MAGIC_THE_GATHERING", 5, manifest=MAGIC), "active": False}]
    assert context.picture_coverage(inactive, {MAGIC: 5}) == []


def test_the_counting_rule_is_the_rule_the_view_uses():
    feed, path, accept = r2_first_service.picture_rule("MAGIC_THE_GATHERING", "mtgjson")
    for value in (SCRYFALL.format(1), "", None, "NOT-A-UUID", SCRYFALL.format(1).upper(), 7):
        shown = r2_first_service.scryfall_image({"system_code": "MAGIC_THE_GATHERING", "provider": "mtgjson",
                                                 "details": {"scryfall_id": value}})
        assert accept(value) is bool(shown), value
    assert (feed, path) == ("SCRYFALL", "$.details.scryfall_id")
    feed, path, accept = r2_first_service.picture_rule("DISNEY_LORCANA", "lorcast")
    for value in ("lorcast:crd_" + "a" * 32, "lorcast:crd_xyz", "", None, "crd_" + "a" * 32):
        shown = r2_first_service.lorcast_image({"system_code": "DISNEY_LORCANA", "provider": "lorcast",
                                                "provider_id": value})
        assert accept(value) is bool(shown), value
    assert (feed, path) == ("LORCAST", "$.provider_id")
    # No link rule for Yu-Gi-Oh! (never linked) or for another provider of the same game.
    assert r2_first_service.picture_rule("YUGIOH", "ygoprodeck") is None
    assert r2_first_service.picture_rule("MAGIC_THE_GATHERING", "scryfall") is None


def test_real_catalogue_file_counts_released_printings_only_and_refuses_other_paths():
    rows = [record("mtgjson", "MAGIC_THE_GATHERING", f"mtgjson:{n}", n=n,
                   details={"scryfall_id": SCRYFALL.format(n)} if n < 6 else {},
                   release="2999-01-01" if n == 0 else "2020-01-01") for n in range(9)]
    bundle = codec.prepare_catalogue(rows, provider="mtgjson", system_code="MAGIC_THE_GATHERING",
                                     language="English", source_url="https://example.com/source",
                                     permission_ref="https://example.com/licence", source_revision="test")
    snap = codec.Snapshot(bundle.manifest)
    try:
        for part, raw in zip(bundle.manifest["parts"], bundle.parts):
            snap._append(codec._parse_part(raw, part, (snap.provider, snap.system_code, snap.language)))
        snap._finish()
        _, path, accept = r2_first_service.picture_rule("MAGIC_THE_GATHERING", "mtgjson")
        assert snap.count_released(path, accept) == 5              # the unreleased card is not counted
        assert snap.count_released(path, accept, batch=2) == 5     # bounded batches, same answer
        assert snap.count_released("$.provider_id", lambda value: value == "mtgjson:3") == 1
        with pytest.raises(codec.R2FirstCatalogueError):
            snap.count_released("$.name", accept)
    finally:
        snap.close()
