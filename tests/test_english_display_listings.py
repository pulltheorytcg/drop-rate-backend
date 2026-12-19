"""Listing text reads the English display words (19 Dec 2026).

A Japanese Pokémon trainer card lists under its English name with the "Japanese" marker on Shopify,
eBay and Whatnot (Whatnot sells the Shopify product). Only text built for future publishes changes:
nothing here publishes, and a listing already live keeps its text until it is next created, relisted
or deliberately re-synced. Switch off, tables missing or nothing stored: today's text.
"""
from __future__ import annotations

import asyncio
import inspect

import pytest

from app import english_display as ed
from app.listing_names import english_names, listing_view
from app.shopify_completeness import product_tags, product_title

PKM = "POKEMON_TCG"
LIBRARY = {"provider": "TCGdex", "system_code": PKM, "language": "Japanese", "provider_id": "SV9-094",
           "name": "アイリスの闘志", "card_number": "094/100", "set_id": "SV9", "set_name": "バトルパートナーズ"}


def item(**library_extra):
    return {"id": "1", "inventory_code": "INV-1", "catalogue_id": "c", "product_type": "CARD", "game": "Pokemon",
            "name": "アイリスの闘志", "set_name": "バトルパートナーズ", "card_number": "094/100", "variant": "Normal",
            "rarity": "Uncommon", "language": "Japanese", "catalogue_language": "Japanese", "condition": "Near Mint",
            "grading_company": None, "grade": None, "seal_status": None, "store_price_minor": 120,
            "library": {**LIBRARY, **library_extra}}


DISPLAY = {"name_en": "Iris's Fighting Spirit", "name_basis": "CARDTRADER_JAPANESE_EXPANSION_NUMBER",
           "source_name": "アイリスの闘志", "set_name_en": "Battle Partners", "set_source_name": "バトルパートナーズ"}


def test_without_display_words_a_trainer_keeps_its_japanese_name_as_today():
    names = english_names(item())
    assert names["name"] == "アイリスの闘志" and names["name_basis"] == "KEPT_NO_EXACT_ENGLISH"
    assert names["set_name"] == "Battle Partners"            # the reviewed set table already applied


def test_a_trainer_card_lists_under_its_english_name_and_says_japanese():
    row = item(display=DISPLAY)
    names = english_names(row)
    assert (names["name"], names["name_basis"]) == ("Iris's Fighting Spirit", "ENGLISH_DISPLAY_TEXT")
    title = product_title(row)
    assert title.startswith("Iris's Fighting Spirit") and "Japanese" in title and "アイリス" not in title
    assert "Language:Japanese" in product_tags(row)
    view = listing_view(row)
    assert view["catalogue_name"] == "アイリスの闘志" and view["language"] == "Japanese"


def test_reviewed_translation_counts_but_a_set_and_number_label_never_titles_a_listing():
    reviewed = item(display={**DISPLAY, "name_en": "Lana", "name_basis": "REVIEWED_TRANSLATION"})
    assert english_names(reviewed)["name"] == "Lana"
    unidentified = item(display={**DISPLAY, "name_en": "Battle Partners 094/100", "name_basis": "UNIDENTIFIED_SET_AND_NUMBER"})
    assert english_names(unidentified)["name_basis"] == "KEPT_NO_EXACT_ENGLISH"


def test_display_words_read_from_other_text_are_not_used():
    stale = item(display={**DISPLAY, "source_name": "アイリスの闘志（旧）"})
    assert english_names(stale)["name"] == "アイリスの闘志"


def test_an_exact_listing_rule_still_wins_over_the_display_words():
    species = item(display={**DISPLAY, "name_en": "Something Else"})
    species["name"] = species["library"]["name"] = "リザードンex"
    species["library"]["display"]["source_name"] = "リザードンex"
    assert english_names(species)["name"] == "Charizard ex"


def test_two_japanese_printings_keep_their_own_words():
    first = item(display=DISPLAY)
    second = item(provider_id="SV9-121", display={**DISPLAY, "name_en": "Iris's Fighting Spirit"})
    assert listing_view(first)["library"]["provider_id"] == "SV9-094"
    assert listing_view(second)["library"]["provider_id"] == "SV9-121"


class Conn:
    def __init__(self, rows=(), fail=False):
        self.rows, self.fail, self.calls = list(rows), fail, []

    def transaction(self):
        class Tx:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False
        return Tx()

    async def fetch(self, sql, *params):
        self.calls.append((sql, params))
        if self.fail:
            raise RuntimeError("missing")
        return self.rows


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(ed, "_missing_until", 0.0)


def test_attach_adds_the_stored_words_beside_the_library_printing(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    stored = {"provider": "TCGdex", "system_code": PKM, "language": "Japanese", "provider_id": "SV9-094", **DISPLAY}
    row = item()
    out = asyncio.run(ed.attach_listing_text(Conn([stored]), [row]))[0]
    assert out["library"]["display"]["name_en"] == "Iris's Fighting Spirit"
    assert "display" not in row["library"]                    # the caller's row is not mutated
    assert product_title(out).startswith("Iris's Fighting Spirit")


def test_attach_switch_off_missing_table_or_english_card_changes_nothing(monkeypatch):
    monkeypatch.delenv(ed.DISPLAY_FLAG, raising=False)
    conn = Conn()
    rows = [item()]
    assert asyncio.run(ed.attach_listing_text(conn, rows)) == rows and conn.calls == []
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    assert asyncio.run(ed.attach_listing_text(Conn(fail=True), rows)) == rows
    english = {**item(), "library": {**LIBRARY, "language": "English", "name": "Iris's Fighting Spirit"}}
    conn = Conn()
    assert asyncio.run(ed.attach_listing_text(conn, [english])) == [english] and conn.calls == []


def test_publish_preview_ebay_and_reconciliation_attach_the_words_and_nothing_publishes_here():
    from app import ebay_sales, shopify_linked_draft_reconciliation, shopify_pipeline
    pipeline = inspect.getsource(shopify_pipeline)
    assert pipeline.count("english_display.attach_listing_text") == 2
    assert "english_display.attach_listing_text" in inspect.getsource(ebay_sales)
    assert "english_display.attach_listing_text" in inspect.getsource(shopify_linked_draft_reconciliation._load_item)
    # attach only reads: no write, no remote call
    source = inspect.getsource(ed.attach_listing_text)
    assert "_read(connection, LOOKUP_SQL" in source and "execute(" not in source and "client" not in source
