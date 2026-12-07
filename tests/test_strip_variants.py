"""Section D, measured (overnight part 2, 7 Dec 2026): the number strip read several ways, two must agree."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"
spec = importlib.util.spec_from_file_location("strip_variants", FOLDER / "strip_variants.py")
sv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sv)
sys.path.insert(0, str(ROOT / "tools" / "ocr_reader"))
spec = importlib.util.spec_from_file_location("ocr_reader_service", ROOT / "tools/ocr_reader/ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)


def test_two_ways_must_agree_on_one_number():
    assert sv.agreed({"strip": "OP08-118", "strip_eq": "OP08-118", "strip_deglare": None, "strip_big": "OP08-183"},
                     fr.bare) == "OP08-118"
    assert sv.agreed({"strip": "019/64", "strip_eq": "19/64"}, fr.bare) == "019/64"          # padding ignored
    assert sv.agreed({"strip": "OP08-118", "strip_eq": "OP08-183"}, fr.bare) is None        # one each
    assert sv.agreed({"strip": "A-1", "strip_eq": "A-1", "strip_big": "B-2", "strip_deglare": "B-2"}, fr.bare) is None


def test_the_reader_accepts_the_new_cuts_and_cuts_the_same_band():
    names = [name for name, _ in service.parse_cuts([{"name": n, "fill": 0.86} for n in sv.VARIANTS])]
    assert names == list(sv.VARIANTS)
    photo = Image.new("RGB", (700, 1000), (240, 240, 240))
    plain = service.cut(photo, "strip", 0.86)
    big = service.cut(photo, "strip_big", 0.86)
    assert big.width == pytest.approx(plain.width * service.STRIP_BIG_UPSCALE / service.STRIP_UPSCALE, abs=2)
    glare = service.deglared(Image.fromarray(np.full((4, 4, 3), 255, np.uint8)))
    dark = service.deglared(Image.fromarray(np.full((4, 4, 3), 100, np.uint8)))
    assert np.asarray(glare).max() < 255 and np.asarray(dark).max() > 100       # highlights pulled down, rest lifted


def test_summary_counts_plain_any_and_two_agree():
    rows = [{"held_out": True, "v_measured": True, "v_plain_right": True, "v_any_right": True, "v_agreed": "X",
             "v_agreed_right": True, "number_read_right": True, "v_right_by_way": {"strip": True}},
            {"held_out": True, "v_measured": True, "v_plain_right": False, "v_any_right": True, "v_agreed": "Y",
             "v_agreed_right": True, "number_read_right": False, "v_right_by_way": {"strip_eq": True}},
            {"held_out": False, "v_measured": True, "v_agreed": "Z", "v_agreed_right": False}]
    out = sv.summary(rows)
    assert out["held_out"]["plain_right"] == 1 and out["held_out"]["any_way_right"] == 2
    assert out["held_out"]["two_agree_new_right"] == 1 and out["all"]["two_agree_wrong"] == 1
    assert out["held_out"]["by_way_right"]["strip_eq"] == 1


def test_every_distinct_variant_number_is_a_candidate_for_the_picture():
    snapped = {"strip": "OP08-183", "strip_eq": "OP08-118", "strip_deglare": None, "strip_big": "OP08-0118"}
    assert sv.variant_numbers(snapped, fr.bare) == ["OP08-183", "OP08-118"]
    assert sv.variant_numbers({"strip": None}, fr.bare) == []
    source = (ROOT / "tools/picture_benchmark_readonly/recall_replay.py").read_text(encoding="utf-8")
    assert '"variant_numbers_by_picture"' in source and '"margin_0.08_floor_0.5"' in source
    assert 'not row["accepted"]' in source.split("variant_numbers(snapped")[1][:200]     # silent scans only
