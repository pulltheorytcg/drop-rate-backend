"""Coverage scoreboard: exact, all-language guide and no value, per product line.

Owner decision A1 (1 Dec 2026): an all-language guide is counted apart from
exact prices. The new blocks are additive; earlier receipt blocks never change.
"""
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import catalogue_coverage_context as context
from app.catalogue_coverage import coverage_summary

MAGIC, YUGIOH, LORCANA = "a" * 64, "b" * 64, "c" * 64


def row(system, language, status, products, at_100=None, kind="CARD", asking=0):
    result = {"kind": kind, "system_code": system, "language": language, "status": status,
              "products": products, "asking_estimates": asking, "artwork_urls": 0}
    if at_100 is not None:
        result["priced_at_100_minor_or_more"] = at_100
    return result


def publication(provider, system, count, released=None, manifest=None, language="English"):
    return {"provider": provider, "system_code": system, "language": language, "record_count": count,
            "released_record_count": count if released is None else released, "generation": 1,
            "active": True, "manifest_sha256": manifest or hashlib.sha256(provider.encode()).hexdigest()}


ROWS = [
    row("POKEMON_TCG", "English", "REFERENCE_AVAILABLE", 60, 20),
    row("POKEMON_TCG", "English", "ASKING_BASED_MARKET_VALUE", 5, 5),
    row("POKEMON_TCG", "English", "MIXED_LANGUAGE_GUIDE", 20, 4),
    row("POKEMON_TCG", "English", "EXACT_QUOTE_UNAVAILABLE", 10, 0, asking=2),
    row("POKEMON_TCG", "English", "NOT_APPLICABLE_DIGITAL", 7, 0),
    row("ONE_PIECE_CARD_GAME", "English", "MIXED_LANGUAGE_GUIDE", 30, 3),
    row("ONE_PIECE_CARD_GAME", "English", "PROVIDER_MAPPING_REQUIRED", 10, 0),
    row("NARUTO_KAYOU", "Unknown", "SOURCE_ACCESS_REQUIRED", 8, 0),
    row("POKEMON_TCG", "Unknown", "MIXED_LANGUAGE_GUIDE", 9, 9, kind="SEALED"),
]
PUBLICATIONS = [
    publication("mtgjson", "MAGIC_THE_GATHERING", 1000, 990, MAGIC),
    publication("ygoprodeck", "YUGIOH", 400, manifest=YUGIOH),
    publication("lorcast", "DISNEY_LORCANA", 50, manifest=LORCANA),
    publication("cardcollectorcapital", "SPORTS_CARDS", 30),
    publication("cardcollectorcapital_heritage", "SPORTS_CARDS", 10),
    publication("reviewed_figures", "FIGURES", 4, language="Not applicable"),
]
GUIDES = {("MAGIC_THE_GATHERING", MAGIC): {"guides": 900, "at_100": 300},
          ("YUGIOH", YUGIOH): {"guides": 120, "at_100": 20},
          # A guide of a superseded generation never counts for the current one.
          ("DISNEY_LORCANA", "d" * 64): {"guides": 50, "at_100": 50}}


def scoreboard(guides=GUIDES, finishes={MAGIC: 40}, rows=ROWS, publications=PUBLICATIONS, enabled=True):
    found = context.catalogue_context(rows, publications, r2_enabled=enabled,
                                      guides=guides, unpriced_finishes=finishes)
    return found, {(line["system_code"], line["language"], line["source"]): line
                   for line in coverage_summary(rows, found)["by_line"]}


def test_every_line_has_three_tiers_and_a_reason_for_each_card_without_a_value():
    found, lines = scoreboard()
    assert lines[("POKEMON_TCG", "English", "REFERENCE_CARDS")] == {
        "system_code": "POKEMON_TCG", "language": "English", "source": "REFERENCE_CARDS",
        "status": "MEASURED", "stored": 95, "released": 95, "exact": 65, "guide": 20, "none": 10,
        "priced_at_100_minor_or_more": 29, "none_by_reason": {"EXACT_QUOTE_UNAVAILABLE": 10}}
    # An all-language guide is its own tier: One Piece is no longer "0%, nothing".
    one_piece = lines[("ONE_PIECE_CARD_GAME", "English", "REFERENCE_CARDS")]
    assert (one_piece["exact"], one_piece["guide"], one_piece["none"]) == (0, 30, 10)
    assert one_piece["none_by_reason"] == {"PROVIDER_MAPPING_REQUIRED": 10}
    naruto = lines[("NARUTO_KAYOU", "Unknown", "REFERENCE_CARDS")]
    assert (naruto["exact"], naruto["guide"], naruto["none"]) == (0, 0, 8)
    assert lines[("MAGIC_THE_GATHERING", "English", "STORAGE_FILE")] == {
        "system_code": "MAGIC_THE_GATHERING", "language": "English", "source": "STORAGE_FILE",
        "status": "MEASURED", "stored": 1000, "released": 990, "exact": 0, "guide": 900, "none": 90,
        "priced_at_100_minor_or_more": 300,
        "none_by_reason": {"NO_CARDMARKET_LINK": 50, "FINISH_NOT_PRICED": 40, "NO_SOURCE": 0}}
    yugioh = lines[("YUGIOH", "English", "STORAGE_FILE")]
    assert (yugioh["guide"], yugioh["none"], yugioh["none_by_reason"]["NO_CARDMARKET_LINK"]) == (120, 280, 280)
    lorcana = lines[("DISNEY_LORCANA", "English", "STORAGE_FILE")]
    assert (lorcana["guide"], lorcana["none"]) == (0, 50)
    # Two sports sources are one line; no price source is its own reason.
    sports = lines[("SPORTS_CARDS", "English", "STORAGE_FILE")]
    assert (sports["stored"], sports["released"], sports["exact"], sports["guide"], sports["none"]) == (40, 40, 0, 0, 40)
    assert sports["none_by_reason"] == {"NO_CARDMARKET_LINK": 0, "FINISH_NOT_PRICED": 0, "NO_SOURCE": 40}
    assert lines[("FIGURES", "Not applicable", "STORAGE_FILE")]["none_by_reason"]["NO_SOURCE"] == 4
    assert lines[("RIFTBOUND", None, "NOT_PUBLISHED")] == {
        "system_code": "RIFTBOUND", "language": None, "source": "NOT_PUBLISHED", "status": "NOT_PUBLISHED",
        "stored": 0, "released": 0, "exact": 0, "guide": 0, "none": 0,
        "priced_at_100_minor_or_more": 0, "none_by_reason": {}}
    # Every card is in exactly one tier and every card without a value has a reason.
    for line in lines.values():
        assert line["exact"] + line["guide"] + line["none"] == line["released"] <= line["stored"]
        assert sum(line["none_by_reason"].values()) == line["none"]
    sources = {source["provider"]: source for source in found["published_sources"]}
    assert (sources["mtgjson"]["pricing_feed"], sources["mtgjson"]["artwork_feed"],
            sources["mtgjson"]["market_value_coverage"]) == (
        "CARDMARKET_DAILY_GUIDE_ALL_LANGUAGES", "SCRYFALL", "ALL_LANGUAGE_GUIDE_ONLY")
    assert (sources["ygoprodeck"]["pricing_feed"], sources["ygoprodeck"]["artwork_feed"]) == (
        "CARDMARKET_DAILY_GUIDE_ALL_LANGUAGES", "NONE")
    assert sources["lorcast"]["market_value_coverage"] == "NONE"
    assert sources["lorcast"]["artwork_feed"] == "LORCAST"
    assert (sources["reviewed_figures"]["pricing_feed"], sources["reviewed_figures"]["artwork_feed"]) == ("NONE", "NONE")
    assert MAGIC not in json.dumps(found)


def test_scryfall_pictures_are_claimed_only_for_mtgjson_magic_rows():
    found, _ = scoreboard(publications=[publication("scryfall", "MAGIC_THE_GATHERING", 5, manifest=MAGIC)])
    assert found["published_sources"][0]["artwork_feed"] == "NONE"


def test_earlier_receipt_blocks_are_byte_for_byte_unchanged():
    # Captured from coverage_summary(ROWS) before the scoreboard was added.
    before = json.loads((Path(__file__).parent / "fixtures"
                         / "coverage_summary_before_by_line.json").read_text())
    legacy = [{key: value for key, value in item.items() if key != "priced_at_100_minor_or_more"}
              for item in ROWS]
    found, _ = scoreboard()
    for summary in (coverage_summary(legacy), coverage_summary(ROWS), coverage_summary(ROWS, found)):
        assert set(summary) - set(before) == {"by_line"}
        for name, block in before.items():
            assert json.dumps(summary[name]) == json.dumps(block), name
    for name in ("coverage_target", "combined_coverage_target", "by_game", "by_kind", "by_status"):
        assert name in before


def test_a_count_that_was_not_measured_is_none_never_zero():
    # Guide table unreadable: guide and none are unknown; stored/released stay.
    _, lines = scoreboard(guides=None)
    magic = lines[("MAGIC_THE_GATHERING", "English", "STORAGE_FILE")]
    assert (magic["status"], magic["stored"], magic["released"]) == ("NOT_MEASURED", 1000, 990)
    assert magic["guide"] is magic["none"] is magic["priced_at_100_minor_or_more"] is None
    assert set(magic["none_by_reason"].values()) == {None}
    assert lines[("SPORTS_CARDS", "English", "STORAGE_FILE")]["none_by_reason"]["NO_SOURCE"] == 40
    # Magic file not in memory: the total is known, the finish split is not.
    _, lines = scoreboard(finishes={})
    magic = lines[("MAGIC_THE_GATHERING", "English", "STORAGE_FILE")]
    assert (magic["status"], magic["guide"], magic["none"]) == ("MEASURED", 900, 90)
    assert magic["none_by_reason"] == {"NO_CARDMARKET_LINK": None, "FINISH_NOT_PRICED": None, "NO_SOURCE": 0}
    assert lines[("YUGIOH", "English", "STORAGE_FILE")]["none_by_reason"]["FINISH_NOT_PRICED"] == 0
    # Rows read before the one-pound count existed.
    legacy = [{k: v for k, v in item.items() if k != "priced_at_100_minor_or_more"} for item in ROWS]
    pokemon = coverage_summary(legacy)["by_line"][-1]
    assert (pokemon["system_code"], pokemon["priced_at_100_minor_or_more"]) == ("POKEMON_TCG", None)


def test_reader_off_or_no_context_lists_only_sql_lines():
    assert {line["source"] for line in coverage_summary(ROWS)["by_line"]} == {"REFERENCE_CARDS"}
    _, lines = scoreboard(enabled=False)
    assert {source for _, _, source in lines} == {"REFERENCE_CARDS"}
    assert coverage_summary([])["by_line"] == []


def test_guides_never_exceed_released_cards_and_bad_counts_fail_closed():
    # Guides on cards not yet released cannot push "none" below zero.
    _, lines = scoreboard(guides={("MAGIC_THE_GATHERING", MAGIC): {"guides": 1000, "at_100": 1000}},
                          finishes={MAGIC: 40})
    magic = lines[("MAGIC_THE_GATHERING", "English", "STORAGE_FILE")]
    assert (magic["guide"], magic["none"], magic["priced_at_100_minor_or_more"]) == (990, 0, 990)
    assert magic["none_by_reason"] == {"NO_CARDMARKET_LINK": 0, "FINISH_NOT_PRICED": 0, "NO_SOURCE": 0}
    for guides in ({"guides": 5, "at_100": 6}, {"guides": -1, "at_100": 0}, {"guides": "5", "at_100": 0},
                   {"guides": True, "at_100": 0}):
        with pytest.raises(ValueError, match="guide count"):
            scoreboard(guides={("MAGIC_THE_GATHERING", MAGIC): guides})
    for finish in (-1, "3", True):
        with pytest.raises(ValueError, match="finish"):
            scoreboard(finishes={MAGIC: finish})
    for released in (1001, -1, "9", True):
        with pytest.raises(ValueError, match="published catalogue"):
            scoreboard(publications=[{**PUBLICATIONS[0], "released_record_count": released}])
    for at_100 in (61, -1, "2", True):
        with pytest.raises(ValueError, match="one-pound"):
            coverage_summary([row("POKEMON_TCG", "English", "REFERENCE_AVAILABLE", 60, at_100)])


class Snapshot:
    def __init__(self, counts=None, error=None):
        self.counts, self.error, self.calls = counts, error, 0

    def finish_counts(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.counts


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setattr(context.r2_first_service, "enabled", lambda: True)
    monkeypatch.setattr(context.r2_first_service, "sources", AsyncMock(return_value=PUBLICATIONS))
    monkeypatch.setattr(context.r2_first_service, "_cache", {})
    monkeypatch.setattr(context.r2_first_cardmarket, "_table_ready", True)
    connection = AsyncMock()
    connection.fetchrow.return_value = {"database_bytes": 1, "default_read_only": "off"}
    connection.fetch.return_value = [
        {"system_code": system, "source_manifest_sha256": manifest, **counts}
        for (system, manifest), counts in GUIDES.items()]
    return connection


@pytest.mark.asyncio
async def test_receipt_context_reads_guides_once_and_only_a_file_already_in_memory(reader):
    magic, other = Snapshot({"nonfoil": 600, "foil": 350, "etched": 30, "": 10}), Snapshot({"etched": 9})
    context.r2_first_service._cache.update({MAGIC: magic, YUGIOH: other})
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    line = {(x["system_code"]): x for x in coverage_summary(ROWS, found)["by_line"]}["MAGIC_THE_GATHERING"]
    assert line["none_by_reason"] == {"NO_CARDMARKET_LINK": 50, "FINISH_NOT_PRICED": 40, "NO_SOURCE": 0}
    assert (magic.calls, other.calls) == (1, 0)
    assert context.r2_first_service._leases == {}
    reader.fetch.assert_awaited_once_with(context.GUIDE_COUNTS_SQL)
    reader.execute.assert_not_called()  # read-only: nothing is written or loaded
    for forbidden in ("insert", "update ", "delete", "reference_key"):
        assert forbidden not in context.GUIDE_COUNTS_SQL.lower()
    assert "expires_at>now() and observed_at>now()-interval '7 days'" in context.GUIDE_COUNTS_SQL
    assert "expires_at>now() and observed_at>now()-interval '7 days'" in context.r2_first_cardmarket.READ_SQL


@pytest.mark.asyncio
async def test_finish_count_failure_or_missing_table_never_fails_the_receipt(reader, monkeypatch):
    context.r2_first_service._cache[MAGIC] = Snapshot(error=RuntimeError("closed"))
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    magic = next(x for x in found["published_sources"] if x["provider"] == "mtgjson")
    assert (magic["cardmarket_guides"], magic["none_by_reason"]["FINISH_NOT_PRICED"]) == (900, None)
    assert context.r2_first_service._leases == {}
    # Guide table not created yet: not measured, and the table is never read.
    monkeypatch.setattr(context.r2_first_cardmarket, "_table_ready", False)
    reader.fetchval.return_value = False
    reader.fetch.reset_mock()
    found = (await context.read_catalogue_context(reader, ROWS))["catalogue"]
    assert next(x for x in found["published_sources"] if x["provider"] == "mtgjson")["market_value_coverage"] == "NOT_MEASURED"
    reader.fetch.assert_not_called()
    # A failing guide query fails the receipt rather than reporting zero guides.
    monkeypatch.setattr(context.r2_first_cardmarket, "_table_ready", True)
    reader.fetch.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await context.read_catalogue_context(reader, ROWS)
