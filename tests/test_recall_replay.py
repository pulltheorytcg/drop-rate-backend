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
    assert replay.ANSWERS_SQL == "select * from tcg.benchmark_kept_answers($1::uuid[])"
    assert job.statements_are_reads([replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])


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
    assert seen["same_key"] and [c["name"] for c in seen["body"]["cuts"]] == ["strip", "name", "lower"]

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


def test_answers_come_through_the_audited_function_and_the_label_policy():
    """7 Dec 2026: read as the founder, row-level security showed 4 of 106 answers."""
    base = {"run_id": "11111111-1111-1111-1111-111111111111", "truth_number": "OP08-118", "truth_language": "English",
            "read_language": "English", "outcome": "CONFIRMED_TOP", "label_provenance": "OUR_MODEL_SUGGESTION"}
    assert replay.answer_allowed(base)
    assert replay.answer_allowed({**base, "outcome": "CORRECTED_BY_SEARCH", "label_provenance": "OUR_SEARCH"})
    assert replay.answer_allowed({**base, "outcome": "CORRECTED_TO_CANDIDATE"})
    assert not replay.answer_allowed({**base, "label_provenance": "CARDSIGHT_ACCEPTED"})          # never CardSight's
    assert not replay.answer_allowed({**base, "label_provenance": "OUR_AUTO_ACCEPT"})             # never our own answer
    assert not replay.answer_allowed({**base, "run_id": "56875b17-1878-44ca-999f-1856b2809202"})   # known wrong
    assert not replay.answer_allowed({**base, "outcome": "CORRECTED_BY_SEARCH", "label_provenance": "OUR_SEARCH",
                                      "read_language": "Japanese"})                                # wrong-language search
    assert replay.answer_allowed({**base, "outcome": "CORRECTED_BY_SEARCH", "label_provenance": "OUR_SEARCH",
                                  "read_language": "unknown"})
    assert not replay.answer_allowed({**base, "truth_number": None})


def test_the_answers_function_is_narrow_and_audited():
    sql = (ROOT / "database/migrations/20261207030000_benchmark_kept_answers.sql").read_text(encoding="utf-8").lower()
    assert "security definer" in sql and "set search_path to 'pg_catalog'" in sql and "tcg.is_platform_admin()" in sql
    assert "r.owner_id = any(p_owner_ids)" in sql and "cardinality(p_owner_ids) > 10" in sql and "k.deleted_at is null" in sql
    assert "benchmark_kept_answers_read" in sql and sql.count("insert into") == 1
    assert "update " not in sql and "delete from" not in sql
    assert "revoke all on function tcg.benchmark_kept_answers(uuid[]) from public" in sql


def test_a_catalogue_number_without_the_set_size_is_the_same_number():
    """Baseline replay 7 Dec: Pikachu, catalogue "58", read and accepted as 58/102, was counted wrong."""
    assert replay.same_number("58/102", "58") and replay.same_number("058/102", "58")
    assert not replay.same_number("59/102", "58") and not replay.same_number("58", "58/102")
    verdict = replay.judge({"would_accept": True, "snapped_number": "58/102", "reads": ["58/102"]}, {"truth_number": "58"})
    assert verdict["right"] and not verdict["wrong_accept"]



def test_the_phone_test_of_7_dec_is_its_own_held_out_group():
    """7 Dec 2026: the owner's test scans are a new held-out group, apart from the 95 main scans,
    the tuning set and the frozen CI fixture."""
    from datetime import datetime, timezone
    assert replay.group_of(datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc)) is None
    assert replay.group_of("2026-12-07T11:24:48+00:00") == "phone_test_20261207"
    assert replay.group_of(None) is None
    later = (("a", "2026-12-07T00:00:00+00:00"), ("b", "2026-12-09T00:00:00+00:00"))
    assert replay.group_of("2026-12-10T00:00:00Z", later) == "b" and replay.group_of("2026-12-08T00:00:00Z", later) == "a"
    row = lambda right, game: {"accepted": right, "right": right, "wrong_accept": False, "number_read_right": right,  # noqa: E731
                               "cause": None if right else "READER_ERROR", "game": game, "group": "phone_test_20261207"}
    groups = replay.group_summary([row(True, "POKEMON_TCG"), row(False, "POKEMON_TCG"), row(False, "ONE_PIECE_CARD_GAME"),
                               {**row(True, "X"), "group": None}])
    test = groups["phone_test_20261207"]
    assert test["scans"] == 3 and test["accepted_right"] == 1 and test["silence"] == {"READER_ERROR": 2}
    assert set(test["by_game"]) == {"POKEMON_TCG", "ONE_PIECE_CARD_GAME"} and "1 of 3 scans" in test["coverage_line"]
    source = (ROOT / "tools/picture_benchmark_readonly/recall_replay.py").read_text(encoding="utf-8")
    assert '"held_out": held_out(run_id) and group is None' in source
    assert "continue                           # a test group is never in the CI fixture" in source
    assert "rows = [r for r in rows if not r.get(\"group\")]" in source and '"groups": groups' in source
