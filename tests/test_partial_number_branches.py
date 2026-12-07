"""Branches 4 and 5, measured (overnight part 2, section B, 7 Dec 2026): a partial number plus a second signal."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pn = _load("partial_number")
job = _load("picture_benchmark_readonly")
PREFIXES = {"OP08": [3], "OP09": [3], "BT18": [3], "P": [3]}


def test_the_lookup_only_reads_and_the_replay_reports_both_branches():
    assert job.statements_are_reads([pn.PARTIAL_REFS_SQL])
    source = (FOLDER / "recall_replay.py").read_text(encoding="utf-8")
    assert '"partial_branches": partial_branches' in source and "partial_number.PARTIAL_REFS_SQL" in source


def test_extract_reads_set_codes_and_digit_groups_but_not_powers():
    out = pn.extract("Rayleigh | OPC9-118EE | OP08 | 3000 power", PREFIXES, fr._prefix_fits)
    assert out == {"codes": {"OP08"}, "digits": {"118"}}
    assert pn.extract("HP 70 | 019/064", PREFIXES, fr._prefix_fits)["digits"] == {"19"}
    assert pn.extract("nothing here", PREFIXES, fr._prefix_fits) == {"codes": set(), "digits": set()}


def test_number_parts_and_fit():
    assert pn.number_parts("OP08-118") == ("OP08", "118") and pn.number_parts("019/064") == ("", "19")
    partial = {"codes": {"OP08"}, "digits": set()}
    assert pn.fits_partial("OP08-118", partial) and not pn.fits_partial("OP09-118", partial)


def test_branch4_keeps_cards_fitting_the_partial_whose_name_appears_in_the_text():
    refs = [{"card_number": "OP08-118", "name": "Silvers Rayleigh"}, {"card_number": "OP08-118", "name": "Silvers Rayleigh"},
            {"card_number": "OP08-119", "name": "Kaido"}, {"card_number": "OP02-085", "name": "Silvers Rayleigh"}]
    text = "Former Roger Pirates Silvers Rayleigh 7000 | OPC9-118EE"
    assert pn.branch4(refs, {"codes": {"OP08"}, "digits": set()}, text, fr.name_agrees) == ("OP08-118", "ONE_CARD")
    assert pn.branch4(refs, {"codes": set(), "digits": {"118"}}, text, fr.name_agrees) == ("OP08-118", "ONE_CARD")
    assert pn.branch4(refs, {"codes": {"OP08", "OP02"}, "digits": set()}, text, fr.name_agrees) == (None, "2_NUMBERS")
    assert pn.branch4(refs, {"codes": {"OP08"}, "digits": set()}, "Shanks", fr.name_agrees) == (None, "NO_NAME_MATCH")


def test_gallery_reason_says_why_branch5_abstained():
    refs = [{"card_number": f"OP08-{i:03d}"} for i in range(1, 80)]
    assert pn.gallery_reason(refs, {"codes": {"OP08"}, "digits": set()}) == "TOO_MANY_79"
    assert pn.gallery_reason(refs[:10], {"codes": {"OP08"}, "digits": set()}) == "GALLERY_10"
    assert pn.gallery_reason([], {"codes": {"OP08"}, "digits": set()}) == "NO_CANDIDATES"


def test_branch5_gallery_needs_both_parts_when_both_were_read_and_stays_small():
    refs = [{"card_number": f"OP08-{i:03d}"} for i in range(1, 80)] + [{"card_number": "OP09-118"}]
    assert [r["card_number"] for r in pn.gallery(refs, {"codes": {"OP08"}, "digits": {"18"}})] == ["OP08-018"]
    assert pn.gallery(refs, {"codes": {"OP08"}, "digits": set()}) == []                  # 79 cards: too many
    assert len(pn.gallery(refs, {"codes": set(), "digits": {"118"}})) == 1


def test_route_grid_counts_the_picture_over_the_partial_gallery():
    rows = [{"p5_references": 3, "p5_art_margin": 0.1, "p5_top2_same_name": False, "p5_orb_agrees": True, "p5_art_pick_truth": True},
            {"p5_references": 3, "p5_art_margin": 0.1, "p5_top2_same_name": False, "p5_orb_agrees": True, "p5_art_pick_truth": False},
            {"p5_references": 3, "p5_art_margin": 0.1, "p5_top2_same_name": False, "p5_orb_agrees": False}, {}]
    sig = _load("picture_signal")
    out = pn.route_grid(rows, "p5_", sig.picture_accepts, sig.picture_right, (0.05,), (0.5,))
    assert out["margin_0.05_floor_0.5"] == {"accepted": 2, "right": 1, "wrong": 1, "wrong_rate": 0.5}
    tally = pn.tally([{"b4_number": "X", "b4_right": True}, {"b4_number": "Y", "b4_right": False}, {}], "b4")
    assert tally == {"accepted": 2, "right": 1, "wrong": 1}
