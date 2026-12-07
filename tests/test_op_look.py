"""The One Piece look (7 Dec 2026, Fable's spec): pure parts on synthetic cards, and what it may write."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"
spec = importlib.util.spec_from_file_location("op_look", FOLDER / "op_look.py")
op = importlib.util.module_from_spec(spec)
spec.loader.exec_module(op)


def test_where_the_number_is_against_the_cut():
    cut = (100, 800, 900, 1000)
    assert op.where((700, 900, 850, 950), cut) == "inside"
    assert op.where((850, 900, 950, 950), cut) == "clipped"
    assert op.where((910, 900, 990, 950), cut) == "outside_right"
    assert op.where((700, 1001, 850, 1040), cut) == "below"
    assert op.where((10, 900, 90, 950), cut) == "outside_left"


def test_kinds_and_boxes():
    assert op.kind_of({"truth_number": "P-040"}) == "PROMO"
    assert op.kind_of({"truth_number": "OP12-118", "truth_provider_ids": ["OP12-118_p2"]}) == "PARALLEL"
    assert op.fraction_box(op.OP_BOX, op.RECT_SIZE) == (630, 1558, 1260, 1760)
    assert op.number_seen(["OP12-", "118"], "OP12-118") and not op.number_seen(["OP12-113"], "OP12-118")


def card_photo(angle=8.0):
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    photo = np.full((1400, 1000, 3), 30, np.uint8)
    box = cv2.boxPoints(((500, 700), (700, 980), angle)).astype(np.int32)
    cv2.fillPoly(photo, [box], (230, 230, 230))
    return photo, box


def test_the_card_is_found_straightened_and_measured():
    import numpy as np
    photo, box = card_photo(8.0)
    quad = op.find_card(photo)
    assert quad is not None
    assert abs(abs(op.geometry(quad)["bottom_angle_deg"]) - 8.0) < 2.0 and op.geometry(quad)["perspective"] < 0.05
    assert op.outside_share((0, 0, 1000, 100), quad, (1000, 1400)) > 0.9          # top strip: background
    assert op.outside_share((400, 600, 600, 800), quad, (1000, 1400)) == 0.0      # middle: card
    flat = op.rectify(photo, quad)
    assert flat.shape[:2] == (op.RECT_SIZE[1], op.RECT_SIZE[0]) and flat[880, 630].mean() > 200


def test_print_style_and_glare():
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    dark = np.full((60, 200, 3), 20, np.uint8)
    cv2.putText(dark, "OP12-118", (5, 45), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (250, 250, 250), 2)
    style = op.print_style(dark, (0, 0, 200, 60))
    assert style["style"] == "light_on_dark" and style["glare_share"] > 0
    light = np.full((60, 200, 3), 235, np.uint8)
    cv2.putText(light, "OP12-118", (5, 45), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (10, 10, 10), 2)
    assert op.print_style(light, (0, 0, 200, 60))["style"] == "dark_on_light"


def test_the_summary_by_group_and_route():
    route = lambda seen, right, wrong: {"seen": seen, "right": right, "wrong": wrong}  # noqa: E731
    rows = [{"group": "miss", "location": "outside_right", "kind": "BASE?", "card_found": True, "bottom_angle_deg": -3.0,
             "perspective": 0.02, "strip_not_card": 0.1, "text_h": 18.0, "style": "light_on_dark", "glare_share": 0.1,
             "a_today": route(False, False, False), "b_rectified": route(True, True, False), "c_picture": route(True, True, False),
             "reference_number_box": [0.7, 0.93, 0.95, 0.97]},
            {"group": "hit", "location": "inside", "kind": "PARALLEL", "a_today": route(True, True, False),
             "b_rectified": route(True, True, False), "c_picture": route(False, False, False)}]
    out = op.summary(rows)
    assert out["miss"]["number_location"] == {"outside_right": 1} and out["miss"]["routes"]["b_rectified"]["right"] == 1
    assert out["miss"]["glare_over_5pct"] == 1 and out["hit"]["routes"]["a_today"]["right"] == 1
    assert out["reference_number_box_fractions"]["y0"]["p50"] == 0.93


def test_read_only_but_for_one_zip_and_reachable():
    source = (FOLDER / "op_look.py").read_text(encoding="utf-8")
    assert source.count("put_verified_file(") == 1 and 'category="exports"' in source
    assert "put_job_state" not in source and "insert " not in source.lower() and "statements_are_reads(" in source
    job = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '== "OP_LOOK"' in job and "op_look.run()" in job and "OP_MISS_PICTURES" not in job


def test_sharpness_and_the_found_cards_fill():
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    photo, _ = card_photo(0.0)
    sharp = photo.copy()
    cv2.putText(sharp, "OP12-118", (300, 1100), cv2.FONT_HERSHEY_SIMPLEX, 2, (0, 0, 0), 3)
    soft = cv2.GaussianBlur(sharp, (31, 31), 0)
    assert op.sharpness(sharp) > 3 * op.sharpness(soft)
    assert op.sharpness(sharp, (250, 1000, 750, 1150)) > op.sharpness(sharp, (0, 0, 100, 100))
    quad = op.find_card(photo)
    shares = op.fill(quad, (1000, 1400))
    assert abs(shares["card_width_share"] - 0.70) < 0.03 and abs(shares["card_height_share"] - 0.70) < 0.03


def test_number_seen_ignores_zero_padding():
    """CAPTURE_MEASURES, 7 Dec 2026: catalogue 005/71, 019/64, 046/80; the cards print 005/071, 019/064, 046/080."""
    assert op.number_seen(["005/071"], "005/71") and op.number_seen(["019/064"], "019/64")
    assert op.number_seen(["046/080"], "046/80") and op.number_seen(["58/102"], "58")
    assert not op.number_seen(["046/080"], "044/80") and not op.number_seen(["130/187"], "136/187")
    assert op.number_seen(["OP10-111"], "OP10-111") and not op.number_seen(["OP10-118"], "OP10-111")
