"""Recipe "card-relative cuts" (11 Dec 2026): each variant's texts go through today's reader logic; the report splits
small-in-frame and blur, and the outline find rate by game. Dev only."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))
spec = importlib.util.spec_from_file_location("card_relative_test", TOOLS / "card_relative.py")
cr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cr)


def same_number(a, b):
    return str(a or "").upper() == str(b or "").upper() and bool(a)


def name_agrees(text, names):
    return any(str(n).lower() in str(text).lower() for n in names if n)


TRUTH = {"truth_number": "OP01-024", "truth_name": "Luffy"}


def test_text_outcome_counts_reads_names_and_right_or_wrong_first_cards():
    right = cr.text_outcome("OP01-024", "Monkey D. Luffy", "OP01-024", True, "Luffy", ["OP01-024"], TRUTH, same_number, name_agrees)
    assert right == {"number_read": True, "snapped_right": True, "name_matched": True, "accepted": True,
                     "first_right": True, "first_wrong": False}
    wrong = cr.text_outcome("OP01-025", "Zoro", "OP01-025", True, "Zoro", ["OP01-025"], TRUTH, same_number, name_agrees)
    assert wrong["first_wrong"] and not wrong["first_right"] and not wrong["number_read"]
    silent = cr.text_outcome("", "", None, False, None, [], TRUTH, same_number, name_agrees)
    assert not silent["accepted"] and not silent["first_wrong"]


def test_read_cuts_joins_every_cut_text():
    texts = iter([(["OP01"], [0.9], 1.0), (["024 L"], [0.8], 1.0)])
    assert cr.read_cuts(lambda image: next(texts), ["a", "b"]) == "OP01 | 024 L"


def test_report_splits_and_find_rate():
    def row(game, found, share, blurred, today_right, cr_right):
        base = {"number_read": today_right, "snapped_right": today_right, "name_matched": True, "accepted": today_right,
                "first_right": today_right, "first_wrong": False}
        better = {**base, "number_read": cr_right, "snapped_right": cr_right, "accepted": cr_right, "first_right": cr_right}
        return {"game": game, "_blur": blurred, "card_relative": {
            "today": base, "known_game": better, "any_game": better, "known_game_ms": 120.0, "any_game_ms": 200.0,
            "outline": {"found": found, "found_relaxed": True, "share": share, "sides": 4 if found else 2}}}
    rows = [row("ONE_PIECE_CARD_GAME", True, 0.3, True, False, True), row("ONE_PIECE_CARD_GAME", False, None, True, False, False),
            row("POKEMON_TCG", True, 0.7, False, True, True)]
    out = cr.report(rows, lambda r: r["_blur"])
    assert out["outline"]["found_strict"] == 2 and out["outline"]["by_game"]["ONE_PIECE_CARD_GAME"] == {"scans": 2, "found": 1}
    assert out["all"]["today"]["first_right"] == 1 and out["all"]["known_game"]["first_right"] == 2
    assert out["small_in_frame"]["scans"] == 1 and out["blurred"]["scans"] == 2 and out["sharp"]["scans"] == 1
    assert out["added_ms"]["known_game"]["p50"] == 120.0


def test_report_splits_by_finder_and_counts_where_a_variant_did_worse():
    def row(method, today, variant):
        def outcome(kind):
            right, wrong = kind == "right", kind == "wrong"
            return {"number_read": right, "snapped_right": right, "name_matched": right, "accepted": right or wrong,
                    "first_right": right, "first_wrong": wrong}
        return {"game": "ONE_PIECE_CARD_GAME", "card_relative": {
            "today": outcome(today), "known_game": outcome(variant), "any_game": outcome(variant),
            "outline": {"found": method is not None, "method": method, "share": 0.3}}}
    rows = [row("box", "right", "wrong"), row("box", "silent", "right"), row("corners", "right", "right"),
            row(None, "silent", "silent")]
    out = cr.report(rows, lambda r: None)
    assert out["by_finder"]["box"]["scans"] == 2 and out["by_finder"]["corners"]["scans"] == 1
    assert out["by_finder"]["none"]["scans"] == 1
    box = out["by_finder"]["box"]["worse_than_today"]["known_game"]
    assert box == {"new_wrong_first": 1, "lost_right_first": 1, "number_lost": 1, "snapped_elsewhere": 1}
    assert out["worse_than_today"]["any_game"]["new_wrong_first"] == 1


def test_reframe_puts_the_found_card_where_the_guide_expects_it():
    """box_strip (11 Dec): after reframing, the guide's card box (ocr_reader_service.card_box at the strip fill) is
    the found card, so today's strip and name band land on the card's own bottom and top."""
    import sys as _sys
    from pathlib import Path as _Path
    from PIL import Image, ImageDraw
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "tools" / "ocr_reader"))
    import ocr_reader_service as svc
    photo = Image.new("RGB", (1200, 1600), (20, 20, 20))
    card = (300, 500, 300 + 315, 500 + 440)                 # a 63:88 card, small and off-centre
    ImageDraw.Draw(photo).rectangle(card, fill=(250, 250, 250))
    box = {"x": card[0] / 1200, "y": card[1] / 1600, "w": 315 / 1200, "h": 440 / 1600, "degrees": 0}
    framed = cr.reframe_to_guide(photo, box, 0.86)
    left, top, w, h = svc.card_box(framed.size, 0.86)
    assert abs(w - 315) <= 2 and abs(h - 440) <= 3
    inside = framed.getpixel((round(left + w / 2), round(top + h * 0.95)))      # the strip's band: on the card
    outside = framed.getpixel((max(0, round(left - 10)), round(top + h / 2)))    # just left of the card: background
    assert inside == (250, 250, 250) and outside[0] < 60
