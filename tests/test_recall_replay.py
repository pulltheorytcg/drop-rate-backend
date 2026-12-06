"""READ-ONLY recall replay of the free reader (Plan 25 recall step 0, 6 Dec 2026): pure parts and guarantees."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay = _load("recall_replay")
job = _load("picture_benchmark_readonly")


def test_queries_only_read():
    from app import free_number_reader as fr
    from app.recognition_label_policy import training_label_sql
    truth_sql = replay.TRUTH_SQL.replace("{label_filter}", training_label_sql("a", run_column="a.run_id"))
    assert "{label_filter}" not in truth_sql
    assert job.statements_are_reads([truth_sql, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])


@pytest.mark.parametrize("a,b", [("019/064", "19/64"), ("op05-007", "OP05-7"), ("BT23-048", "bt23 048".replace(" ", "-")),
                                 ("P-040", "p-40"), ("058/102", "58/102")])
def test_number_key_matches_the_same_number_written_differently(a, b):
    assert replay.number_key(a) == replay.number_key(b)


def test_number_key_keeps_different_numbers_apart():
    assert replay.number_key("58") != replay.number_key("58/102")
    assert replay.number_key("OP05-119") != replay.number_key("OP15-119")
    assert replay.number_key("P-040") != replay.number_key("P-004")


def test_one_scan_in_three_is_held_out_and_the_split_never_moves():
    ids = [uuid4() for _ in range(3000)]
    share = sum(replay.held_out(i) for i in ids) / len(ids)
    assert 0.28 < share < 0.39
    assert all(replay.held_out(i) == replay.held_out(str(i)) for i in ids[:50])


TRUTH = {"truth_number": "019/064"}


def test_judge_accepts_right_wrong_and_silence():
    right = replay.judge({"would_accept": True, "snapped_number": "19/64", "reads": ["019/064"]}, TRUTH)
    assert right == {"accepted": True, "right": True, "wrong_accept": False, "number_read_right": True, "cause": None}
    wrong = replay.judge({"would_accept": True, "snapped_number": "18/64", "reads": ["018/064"]}, TRUTH)
    assert wrong["wrong_accept"] and not wrong["right"] and not wrong["number_read_right"]
    lost = replay.judge({"would_accept": False, "snapped_number": None, "reads": ["019/064"],
                         "silence_cause": "NOT_VALID_NUMBER"}, TRUTH)
    assert lost["number_read_right"] and lost["cause"] == "NOT_VALID_NUMBER" and not lost["accepted"]
    error = replay.judge({"would_accept": False, "silence_cause": "READER_ERROR", "reads": []}, TRUTH)
    assert error["cause"] == "READER_ERROR"


def _row(held, game, accepted, right, cause=None, read=False):
    return {"held_out": held, "game": game, "accepted": accepted, "right": accepted and right,
            "wrong_accept": accepted and not right, "number_read_right": read or (accepted and right), "cause": cause}


def test_summarise_splits_games_causes_and_the_gate():
    rows = [_row(True, "POKEMON", True, True), _row(True, "POKEMON", False, False, "NOT_VALID_NUMBER", read=True),
            _row(True, "ONE_PIECE_CARD_GAME", False, False, "NO_STRIP_TEXT"),
            _row(False, "ONE_PIECE_CARD_GAME", True, False)]
    out = replay.summarise(rows)
    held = out["held_out"]
    assert (held["scans"], held["accepted"], held["accepted_right"], held["wrong_accepts"]) == (3, 1, 1, 0)
    assert held["silence"] == {"NOT_VALID_NUMBER": 1, "NO_STRIP_TEXT": 1} and held["number_read_right"] == 2
    assert held["by_game"]["POKEMON"]["scans"] == 2
    assert out["tuning"]["wrong_accept_rate"] == 1.0          # the tuning set is never the quoted result
    assert out["gate_ok"] is True
    assert out["headline"] == {"right_first_of_all_held_out": 0.333, "right": 1, "of": 3, "wrong": 0,
                               "target_ladder": (0.90, 0.95, 0.967)}
    assert out["coverage_line"].startswith("Free reader right first on 1 of 3 held-out scans (33%; target 90%), 0 wrong")
    bad = replay.summarise(rows + [_row(True, "POKEMON", True, False)])
    assert bad["held_out"]["wrong_accept_rate"] == 0.5 and bad["gate_ok"] is False
    assert replay.summarise([])["held_out"]["scans"] == 0


def test_read_in_process_uses_the_reader_services_own_handler():
    from app.free_number_reader import STRIP_FILL, read_request_body
    seen = {}

    class Service:
        @staticmethod
        def handle_read(body, given, expected):
            seen.update(body=body, same_key=given == expected and len(given) >= 32)
            return 200, {"reads": {f"strip@{STRIP_FILL}": {"lines": ["OP05-119", "x"], "ms": 12.0},
                                   f"name@{STRIP_FILL}": {"lines": ["Luffy"]}}}
    strip, name, ms = replay.read_in_process(Service, b"jpeg", read_request_body)
    assert (strip, name, ms) == ("OP05-119 | x", "Luffy", 12.0)
    assert seen["same_key"] and [c["name"] for c in seen["body"]["cuts"]] == ["strip", "name"]

    class Broken:
        @staticmethod
        def handle_read(body, given, expected):
            return 400, {"error": "BAD_IMAGE"}
    with pytest.raises(RuntimeError, match="READER_400_BAD_IMAGE"):
        replay.read_in_process(Broken, b"x", read_request_body)


def test_mode_and_reader_code_are_in_the_benchmark_image():
    text = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '"RECALL_REPLAY"' in text and "recall_replay.run(" in text
    dockerfile = (ROOT / "Dockerfile.picture-benchmark").read_text(encoding="utf-8")
    assert "COPY tools/ocr_reader /app/tools/ocr_reader" in dockerfile
    assert (ROOT / "tools/ocr_reader/ocr_reader_service.py").exists()
