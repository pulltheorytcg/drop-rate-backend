"""Japanese Pokemon card names -> English, from PokeAPI species names.

Only names made entirely of known parts are translated; everything else is
None so the card is never searched or matched under a guessed English name.
"""
import json

import pytest

from app.pokemon_japanese_names import DATA_PATH, english_pokemon_name, species_names


def test_the_table_ships_with_its_licence_and_attribution():
    payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    assert "BSD-3-Clause" in payload["licence"] and "PokeAPI" in payload["copyright"]
    assert (DATA_PATH.parent / "POKEAPI_LICENSE.md").read_text(encoding="utf-8").startswith("Copyright")
    assert len(species_names()) >= 1000
    assert species_names()["リザードン"] == "Charizard"


@pytest.mark.parametrize("japanese,english", [
    ("リザードン", "Charizard"),
    ("リザードンex", "Charizard ex"),
    ("リザードンEX", "Charizard EX"),
    ("リザードンGX", "Charizard GX"),
    ("リザードンV", "Charizard V"),
    ("リザードンVMAX", "Charizard VMAX"),
    ("リザードンVSTAR", "Charizard VSTAR"),
    ("ピカチュウ＆ゼクロムGX", "Pikachu & Zekrom GX"),
    ("ライチュウ&アローラライチュウGX", "Raichu & Alolan Raichu GX"),
    ("メガレックウザex", "Mega Rayquaza ex"),
    ("メガリザードンXex", "Mega Charizard X ex"),
    ("MゲンガーEX", "M Gengar EX"),
    ("ひかるルギア", "Shining Lugia"),
    ("はくばバドレックスVMAX", "Ice Rider Calyrex VMAX"),
    ("アローラ ナッシーex", "Alolan Exeggutor ex"),
    ("ヒスイ ゾロアークVSTAR", "Hisuian Zoroark VSTAR"),
    ("オリジンパルキアVSTAR", "Origin Forme Palkia VSTAR"),
    ("いちげきウーラオスVMAX", "Single Strike Urshifu VMAX"),
    ("ロケット団のミュウツーex", "Team Rocket's Mewtwo ex"),
])
def test_known_species_forms_and_mechanics_translate(japanese, english):
    assert english_pokemon_name(japanese) == english


@pytest.mark.parametrize("japanese", [
    "シロナ",                # trainer
    "いいきずぐすり",          # item
    "基本闘エネルギー",         # energy
    "ナンジャモのハラバリーex",  # a trainer's Pokemon not in the reviewed list
    "ペルシャ（デルタ種）",      # Delta Species
    "リザードンとなにか",        # unknown words
    "&リザードン",
    "", None, 42,
])
def test_anything_not_fully_known_is_not_translated(japanese):
    assert english_pokemon_name(japanese) is None
