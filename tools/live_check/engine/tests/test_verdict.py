import json
from pathlib import Path

import pytest

from engine.verdict import verdict

CASES = json.loads((Path(__file__).resolve().parents[1] / "verdict_cases.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_shared_case(case):
    got = verdict(case["rows"], case["printing_proven"], case["bid_minor"], case["shipping_minor"])
    for key, want in case["expect"].items():
        assert got[key] == want, f"{case['id']}: {key}"


def test_case_ids_are_unique_and_cover_every_state():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids))
    assert {c["expect"]["state"] for c in CASES} == {"UNDER", "OVER", "ABOUT_RIGHT", "NONE"}


@pytest.mark.parametrize("bad", [-1, 1.5, "200"])
def test_money_must_be_whole_pence(bad):
    with pytest.raises(ValueError):
        verdict([{"price_minor": 650, "best_guess": True}], True, bad, 263)


def test_no_rows_gives_no_verdict():
    assert verdict([], True, 100, 100)["state"] == "NONE"
