"""Card-relative cuts (11 Dec 2026): one shared box file (bench page + reader experiment), the card straightened from
the photo, and the bands cut where each game prints its name and number."""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from app import card_boxes


def test_the_shared_box_file_is_well_formed_and_every_box_is_on_the_card():
    table = card_boxes.boxes()
    assert set(table["games"]) == {"ONE_PIECE_CARD_GAME", "POKEMON_TCG", "DRAGON_BALL_SUPER_MASTERS",
                                   "DRAGON_BALL_SUPER_FUSION_WORLD"}
    every = [b for spec in table["games"].values() for b in spec.values()] + table["any_game"]["name"] + table["any_game"]["number"]
    for x, y, w, h in every:
        assert 0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 0.17 and x + w <= 1.0001 and y + h <= 1.0001
    for spec in table["games"].values():
        assert "name" in spec and "number" in spec


def _photo(card_box=(160, 120, 160 + 450, 120 + 628), marks=None):
    """A flat grey card (63 x 88) on a dark table, with dark marks at given card fractions."""
    photo = Image.new("RGB", (800, 900), (30, 30, 30))
    draw = ImageDraw.Draw(photo)
    left, top, right, bottom = card_box
    draw.rectangle(card_box, fill=(225, 225, 225))
    for fx, fy in marks or []:
        cx, cy = left + fx * (right - left), top + fy * (bottom - top)
        draw.rectangle((cx - 6, cy - 4, cx + 6, cy + 4), fill=(0, 0, 0))
    return photo


def test_the_card_is_found_and_straightened_and_the_bands_hold_the_printed_places():
    one_piece = card_boxes.boxes()["games"]["ONE_PIECE_CARD_GAME"]
    name_x, name_y, name_w, name_h = one_piece["name"]
    num_x, num_y, num_w, num_h = one_piece["number"]
    photo = _photo(marks=[(name_x + name_w / 2, name_y + name_h / 2), (num_x + num_w / 2, num_y + num_h / 2)])
    found = card_boxes.straighten(photo)
    assert found is not None and found.sides_found == 4 and found.card.size == card_boxes.CARD_OUT
    assert 0.3 < found.share_of_frame < 0.5
    cuts = card_boxes.cuts_for(found.card, "ONE_PIECE_CARD_GAME")
    for kind in ("name", "number"):
        band = cuts[kind][0]
        assert band.height == card_boxes.TEXT_HEIGHT[kind]
        assert np.asarray(band.convert("L")).min() < 60, f"the {kind} mark is inside the {kind} cut"


def test_no_outline_means_none_so_the_caller_keeps_todays_cuts():
    assert card_boxes.straighten(Image.new("RGB", (600, 800), (200, 200, 200))) is None


def test_unknown_game_reads_every_place():
    card = Image.new("RGB", card_boxes.CARD_OUT, (220, 220, 220))
    cuts = card_boxes.cuts_for(card, None)
    assert len(cuts["name"]) == 2 and len(cuts["number"]) == 2
    assert len(card_boxes.cuts_for(card, "POKEMON_TCG")["number"]) == 2, "Pokémon: newer and older number places"


def test_hand_held_photos_fall_back_to_the_box_finder(monkeypatch):
    # The phone's corner rule finds nothing on hand-held photos (24-J, 11 Dec: 0 of 36); the box finder then must.
    monkeypatch.setattr(card_boxes, "find_card_corners", lambda *a, **k: (None, 0))
    one_piece = card_boxes.boxes()["games"]["ONE_PIECE_CARD_GAME"]
    nx, ny, nw, nh = one_piece["number"]
    photo = _photo(marks=[(nx + nw / 2, ny + nh / 2)])
    found = card_boxes.straighten(photo)
    assert found is not None and found.method == "box" and found.card.size == card_boxes.CARD_OUT
    assert 0.3 < found.share_of_frame < 0.5
    band = card_boxes.cuts_for(found.card, "One Piece")["number"][0]
    assert np.asarray(band.convert("L")).min() < 60, "the number mark is inside the number cut"
    assert card_boxes.straighten(photo, box_fallback=False) is None


def test_game_names_as_rows_carry_them():
    for name, key in (("ONE_PIECE_CARD", "ONE_PIECE_CARD_GAME"), ("One Piece", "ONE_PIECE_CARD_GAME"),
                      ("Pokemon", "POKEMON_TCG"), ("Dragon Ball Super", "DRAGON_BALL_SUPER_MASTERS"),
                      ("DRAGON_BALL_SUPER_FUSION_WORLD", "DRAGON_BALL_SUPER_FUSION_WORLD"), ("Lorcana", None)):
        assert card_boxes.game_key(name) == key, name
