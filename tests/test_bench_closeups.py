"""Scan bench close-ups are cut from the card, not the photo (11 Dec 2026). The page finds the card (the phone's own
corner finder first, then its box finder for hand-held photos), turns it upright, and cuts the name and number at the
places in the shared file backend/app/static/card-boxes.json; with no card or no measured place there are none.
The behaviour on a hand-held photo is checked in the browser by tests/ui/scan-bench-e2e.py."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "app" / "static" / "founder-scan-bench.js").read_text(encoding="utf-8")
BOXES = json.loads((ROOT / "backend" / "app" / "static" / "card-boxes.json").read_text(encoding="utf-8"))


def test_the_places_come_from_the_shared_file():
    assert 'fetch("/assets/card-boxes.json"' in JS
    assert "const CROPS" not in JS and "w * 0.86" not in JS     # no second copy of the places, no fixed photo box
    for game in ("ONE_PIECE_CARD_GAME", "POKEMON_TCG", "DRAGON_BALL_SUPER_MASTERS", "DRAGON_BALL_SUPER_FUSION_WORLD"):
        assert {"name", "number"} <= set(BOXES["games"][game]), game
    for alias in ("one piece card", "pokemon tcg", "dragon ball super fusion world"):   # live system codes
        assert alias in BOXES["aliases"], alias


def test_pokemon_number_follows_the_era_and_an_unknown_era_gets_the_whole_strip():
    assert 'sets.every(set => MODERN_POKEMON.test(set)) ? "number"' in JS
    assert 'sets.every(set => OLD_POKEMON.test(set)) ? "number_older" : "number_unknown_era"' in JS
    assert BOXES["games"]["POKEMON_TCG"]["number_unknown_era"][2] == 1.0   # full width


def test_the_card_is_found_then_turned_upright_or_there_are_no_close_ups():
    assert "S.findCardCorners(" in JS and "S.warpCard(" in JS and "S.cardGeometry(found).straighten" in JS
    assert "const box = findCardBox(img);" in JS
    assert "Math.abs(best.aspect - CARD_ASPECT) > 0.0105 || best.weakest < 5.5) return null" in JS
    assert "const places = !entry.item.graded && placesFor(entry, boxes)" in JS     # graded slabs: none
    assert "if (!card) { entry.crops = {hidden: true};" in JS
    assert "return null;   // a game whose layout is not measured" in JS
    assert 'node("div", "dr-bench-crops"); crops.hidden = true;' in JS and '"Tap the photo to zoom"' in JS
