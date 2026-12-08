"""The free reader's CI gate (overnight part 2, section E1, 7 Dec 2026).

tests/fixtures/free_reader_gate.json is the frozen replay: for each scan with a known card, what the
reader read, the library numbers and names near the read, the true number and the decision at the
time it was frozen. Card text and public card data only: no photo, run id or owner. Every build
replays it through the production rules and fails if a wrong answer appears, or a scan that was
answered right stops being right. (The picture branch needs the photos and stays in the private
replay, run before every scanner merge.)
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "free_reader_gate.json"
spec = importlib.util.spec_from_file_location("recall_replay", ROOT / "tools/picture_benchmark_readonly/recall_replay.py")
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


def replay_scan(scan: dict, prefixes: dict) -> dict:
    record = fr.shadow_record(strip_text=scan["strip_text"], name_text=scan["name_text"], prefixes=prefixes,
                              candidates={k: set(v) for k, v in scan["library"].items()}, paid_number=None,
                              ms_ocr=None, ms_total=0.0)
    # 8 Dec 2026: a scan frozen with the late name read's text replays that rule too (its game from the number).
    if scan.get("name_band_text") is not None and not record["would_accept"] and fr.game_of_number(record["snapped_number"]):
        record = fr.with_name_band(record, scan["name_band_text"], prefixes=prefixes,
                                   candidates={k: set(v) for k, v in scan["library"].items()},
                                   strip_text=scan["strip_text"], name_text=scan["name_text"])
    accepted = bool(record["would_accept"])
    return {"accepted": accepted, "snapped": record["snapped_number"],
            "right": accepted and replay.same_number(record["snapped_number"], scan["truth_number"])}


def gate(fixture: dict) -> dict:
    prefixes = {k: list(v) for k, v in fixture["prefixes"].items()}
    results = [(scan, replay_scan(scan, prefixes)) for scan in fixture["scans"]]
    return {"right": sum(1 for _, r in results if r["right"]),
            "wrong": [scan["truth_number"] for scan, r in results if r["accepted"] and not r["right"]],
            "lost": [scan["truth_number"] for scan, r in results if scan["expected"]["right"] and not r["right"]]}


def test_the_gate_catches_a_lost_right_answer_and_a_wrong_one():
    scan = {"strip_text": "OP08-118", "name_text": "Silvers Rayleigh", "library": {"OP08-118": ["Silvers Rayleigh"]},
            "truth_number": "OP08-118", "expected": {"right": True}}
    fixture = {"prefixes": {"OP08": [3]}, "scans": [scan]}
    assert gate(fixture) == {"right": 1, "wrong": [], "lost": []}
    lost = {**fixture, "scans": [{**scan, "name_text": "Rayleigh Silvers?"}]}
    assert gate(lost)["lost"] == ["OP08-118"]
    wrong = {**fixture, "scans": [{**scan, "truth_number": "OP08-119", "expected": {"right": False}}]}
    assert gate(wrong)["wrong"] == ["OP08-119"]


@pytest.mark.skipif(not FIXTURE.exists(), reason="frozen fixture not committed yet (from a RECALL_REPLAY run)")
def test_the_frozen_replay_keeps_every_right_answer_and_no_wrong_one():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    out = gate(fixture)
    assert out["wrong"] == [], f"wrong answers appeared: {out['wrong']}"
    assert out["lost"] == [], f"right answers lost: {out['lost']}"
    assert out["right"] >= fixture["baseline_right"]


def test_the_fixture_holds_no_private_fields():
    """Only the expected fields, and nothing that looks like an id, a hash, a link or an email address.
    (Card rules text may say "owner's hand": words are not checked, structure is.)"""
    if not FIXTURE.exists():
        pytest.skip("no fixture yet")
    import re
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert set(fixture) == {"version", "reader_rules", "prefixes", "baseline_right", "scans"}
    for scan in fixture["scans"]:
        assert set(scan) - {"name_band_text"} == {"strip_text", "name_text", "library", "truth_number", "game",
                                                  "held_out", "expected"}
    text = FIXTURE.read_text(encoding="utf-8").lower()
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", text)   # uuids
    assert not re.search(r"[0-9a-f]{32,}", text)                                          # hashes
    assert "http" not in text and "object_key" not in text
    assert not re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", text)                                   # email addresses


def test_the_fixture_keeps_all_of_the_reader_text():
    """7 Dec 2026: cut at 300 characters, the fixture lost the lower-part lines (they come last), and with
    them two right answers (FB07-010, 58/102) that the replay had made. The text is kept whole."""
    assert replay.FIXTURE_TEXT >= 4000
