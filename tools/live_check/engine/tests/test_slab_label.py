import pytest

from engine import slab_label as sl


def test_psa_style_label():
    lab = sl.parse(["2025 POKEMON M2a JP", "MEGA CHARIZARD X ex", "#223", "GEM MT 10", "PSA 123456789"])
    assert lab.grader == "PSA" and lab.grader_known
    assert lab.grade == "10" and lab.grade_words == "GEM MT"
    assert lab.year == 2025 and lab.number == "223" and lab.language == "Japanese"
    assert lab.cert == "123456789"
    assert "M2A" in lab.words and "CHARIZARD" in lab.words


def test_label_without_grader_name():
    lab = sl.parse(["2021 VMAX CLIMAX", "CHARIZARD", "HOLO", "#017 JPN", "10 GEM MINT", "1496004"])
    assert lab.grader is None and not lab.grader_known
    assert lab.grade == "10" and lab.number == "017" and lab.language == "Japanese" and lab.year == 2021


def test_pg_grading_is_graded_with_no_graded_price():
    lab = sl.parse(["PG Grading", "2026 30TH CLBRTN", "PIKACHU", "#043", "MINT 9", "185931"])
    assert lab.grader == "PG Grading" and not lab.grader_known and lab.grade == "9"
    policy, text = sl.price_policy(lab)
    assert policy == sl.NO_GRADED_PRICE and text == "Graded PG Grading 9 – no graded price"


def test_half_grades_and_bgs():
    lab = sl.parse(["BECKETT", "HODY JONES", "#081", "GEM MINT 9.5"])
    assert lab.grader == "BGS" and lab.grade == "9.5"
    assert sl.price_policy(lab) == (sl.GRADED_ASKING_ALLOWED, "Graded BGS 9.5")


def test_one_piece_number_on_a_slab():
    lab = sl.parse(["2024 ONE PIECE OP07 EN", "MONKEY D. LUFFY", "ALTERNATE ART #OP07-109", "GEM MT 10", "PSA"])
    assert lab.number == "OP07-109" and lab.language == "English"


@pytest.mark.parametrize("lines", [None, [], ["blurry"], ["#223"]])
def test_unreadable_label_never_gives_a_price(lines):
    policy, text = sl.price_policy(sl.parse(lines))
    assert policy == sl.NO_LABEL and text == "Graded – grade not read"


def test_price_policy_without_a_label():
    assert sl.price_policy(None)[0] == sl.NO_LABEL


CANDS = [
    {"ref_key": "r:jp", "number": "223/193", "set_id": "M2a", "language": "Japanese"},
    {"ref_key": "r:en", "number": "223/193", "set_id": "me2", "language": "English"},
    {"ref_key": "r:other", "number": "110/193", "set_id": "M2a", "language": "Japanese"},
]


def test_pick_by_number_and_language():
    lab = sl.parse(["2025 POKEMON M2a JP", "MEGA CHARIZARD X ex", "#223", "GEM MT 10"])
    assert sl.pick(lab, CANDS) == ["r:jp"]


def test_pick_by_set_when_language_is_not_printed():
    lab = sl.parse(["2025 POKEMON M2a", "MEGA CHARIZARD X ex", "#223", "GEM MT 10"])
    assert sl.pick(lab, CANDS) == ["r:jp"]


def test_pick_returns_nothing_for_a_chinese_card():
    lab = sl.parse(["2023 VVD PRTRYLS CHN", "CHARIZARD VMAX", "#031", "PG Grading", "10"])
    assert sl.pick(lab, CANDS + [{"ref_key": "r:c", "number": "031/115", "language": "English"}]) == []


def test_pick_needs_a_number():
    assert sl.pick(sl.parse(["GEM MT 10"]), CANDS) == []
