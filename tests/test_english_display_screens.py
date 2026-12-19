"""English words on the remaining screens (19 Dec 2026): scanner result tiles, the scanner's early
sheet and "mine isn't here" versions, seller and mobile search results, the inventory list.

Same overlay as the catalogue: English shown, ``original_*`` kept, language still Japanese, ids,
numbers, pictures and prices untouched; switch off or nothing stored: the very same answer.
File-stored catalogues (Magic, Yu-Gi-Oh!, Lorcana, sports, figures) are all English publications
(measured 19 Dec 2026), so they need nothing.
"""
from __future__ import annotations

import asyncio
import inspect

import pytest

from app import english_display as ed

PKM = "POKEMON_TCG"
FOUND = {"provider": "TCGdex", "system_code": PKM, "language": "Japanese", "provider_id": "SV2a-006",
         "stored_name": "リザードンex", "stored_set_name": "ポケモンカード151", "stored_rarity": "RR",
         "name_en": "Charizard ex", "source_name": "リザードンex", "rarity_en": None, "source_rarity": "RR",
         "set_name_en": "Pokémon Card 151", "set_source_name": "ポケモンカード151"}
CATALOGUE = {**FOUND, "catalogue_id": "c0000000-0000-0000-0000-000000000001"}


class Conn:
    def __init__(self):
        self.calls = []

    def transaction(self):
        class Tx:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False
        return Tx()

    async def fetch(self, sql, *params):
        self.calls.append(sql)
        if sql == ed.LOOKUP_SQL:
            return [FOUND]
        if sql == ed.CATALOGUE_LOOKUP_SQL:
            return [CATALOGUE]
        return []


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(ed, "_missing_until", 0.0)


CANDIDATE = {"id": "cand-1", "source_kind": "PROVIDER", "system_code": PKM, "provider": "TCGdex",
             "provider_id": "SV2a-006", "provider_language": "Japanese", "catalogue_id": None, "rank": 1,
             "market_value_minor": 4200,
             "candidate_snapshot": {"name": "リザードンex", "set_name": "ポケモンカード151", "rarity": "RR",
                                    "language": "Japanese", "card_number": "006/165", "image_url": "https://img/jp.webp"}}


def test_scanner_tiles_read_in_english_and_keep_everything_else(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    out = asyncio.run(ed.overlay_snapshots(Conn(), [CANDIDATE]))[0]
    snap = out["candidate_snapshot"]
    assert (snap["name"], snap["set_name"], snap["original_name"]) == ("Charizard ex", "Pokémon Card 151", "リザードンex")
    assert snap["language"] == "Japanese" and snap["card_number"] == "006/165" and snap["image_url"] == "https://img/jp.webp"
    assert snap["rarity"] == "RR" and "original_rarity" not in snap
    assert {k: v for k, v in out.items() if k != "candidate_snapshot"} == {
        k: v for k, v in CANDIDATE.items() if k != "candidate_snapshot"}
    assert CANDIDATE["candidate_snapshot"]["name"] == "リザードンex"   # the stored evidence is never rewritten


def test_scanner_tiles_unchanged_with_switch_off_or_nothing_stored(monkeypatch):
    monkeypatch.delenv(ed.DISPLAY_FLAG, raising=False)
    conn = Conn()
    assert asyncio.run(ed.overlay_snapshots(conn, [CANDIDATE])) == [CANDIDATE] and conn.calls == []
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    other = {**CANDIDATE, "provider_id": "SV2a-999"}
    assert asyncio.run(ed.overlay_snapshots(Conn(), [other])) == [other]
    broken = {**CANDIDATE, "candidate_snapshot": "not json"}
    assert asyncio.run(ed.overlay_snapshots(Conn(), [broken])) == [broken]


def test_search_rows_that_call_the_catalogue_id_id(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    row = {"id": "c0000000-0000-0000-0000-000000000001", "name": "リザードンex", "set_name": "ポケモンカード151",
           "rarity": "RR", "language": "Japanese", "card_number": "006/165"}
    out = asyncio.run(ed.overlay(Conn(), [row], catalogue_field="id"))[0]
    assert (out["name"], out["original_name"], out["language"], out["id"]) == (
        "Charizard ex", "リザードンex", "Japanese", row["id"])
    # without the field name the row is left alone (nothing to read it by)
    assert asyncio.run(ed.overlay(Conn(), [row]))[0] == row


def test_two_japanese_printings_stay_distinct_tiles(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    second = {**CANDIDATE, "id": "cand-2", "provider_id": "SV2a-201",
              "candidate_snapshot": {**CANDIDATE["candidate_snapshot"], "image_url": "https://img/jp-sar.webp"}}
    out = asyncio.run(ed.overlay_snapshots(Conn(), [CANDIDATE, second]))
    assert [c["provider_id"] for c in out] == ["SV2a-006", "SV2a-201"]
    assert out[1]["candidate_snapshot"]["name"] == "リザードンex"   # only its own stored words apply


def test_every_remaining_screen_is_wired():
    from app import api, free_first, inventory_intake, owner_portal_api, recognition
    assert "english_display.overlay_snapshots(connection, payload_candidates)" in inspect.getsource(recognition._run_payload)
    assert "english_display.overlay(connection, printings)" in inspect.getsource(free_first.early_card)
    assert "english_display.overlay(connection, out)" in inspect.getsource(free_first.all_versions)
    assert 'catalogue_field="id"' in inspect.getsource(owner_portal_api.owner_catalogue_search)
    assert 'catalogue_field="id"' in inspect.getsource(inventory_intake.search_catalogue)
    assert "english_display.overlay(connection, items)" in inspect.getsource(api.list_inventory)
