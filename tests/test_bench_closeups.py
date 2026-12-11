"""Scan bench close-ups are cut from the card, not the photo (11 Dec 2026): the page finds the card's outline itself,
turns it upright, cuts each game's name and number places, and shows no close-ups when it is not sure. The behaviour
on a hand-held photo is checked in the browser by tests/ui/scan-bench-e2e.py."""
from __future__ import annotations

import re
from pathlib import Path

JS = (Path(__file__).resolve().parents[1] / "backend" / "app" / "static" / "founder-scan-bench.js").read_text(encoding="utf-8")


def test_the_card_is_found_in_the_photo_and_turned_upright():
    assert "function findCardBox(image)" in JS
    assert "for (const degrees of [0, -2, 2, -4, 4])" in JS                 # small tilts, turned upright
    assert "Math.abs(best.aspect - CARD_ASPECT) > 0.035 || best.weakest < 3.5) return null" in JS   # unsure: none
    assert "const CARD_ASPECT = 63 / 88;" in JS
    # the old guess (the scanner's guide box, the centre 86% of the photo) is gone
    assert "w * 0.86" not in JS


def test_each_game_has_its_own_places_and_an_unknown_game_gets_none():
    plan = JS[JS.index("const CROPS = {"):JS.index("  // entry.crops:")]
    for game in ("pokemon", "pokemonOld", "onepiece", "fusion", "masters"):
        assert re.search(rf"\b{game}: {{name: \[", plan), game
    assert 'replace(/[_-]+/g, " ")' in plan          # system codes such as ONE_PIECE_CARD match too
    assert "return null;   // a game whose layout is not measured" in plan


def test_no_close_ups_without_a_card_and_the_photo_says_it_zooms():
    assert 'node("div", "dr-bench-crops"); crops.hidden = true;' in JS
    assert '"Tap the photo to zoom"' in JS
    assert "if (!box) { entry.crops = {hidden: true};" in JS
