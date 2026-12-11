"""Fable's data rule (8 Dec 2026), one place for every replay and benchmark: benchmark_exclusions.py."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

from app import benchmark_exclusions as bx

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "picture_benchmark_readonly"


def test_each_reason():
    assert bx.excluded_reason({"truth_number": "bt18-043"}, None) == "PRINTING_UNKNOWN"
    assert bx.excluded_reason({"truth_number": "OP01-001"}, {"assist_provider": "CARDSIGHT"}) == "CARDSIGHT_ASSISTED"
    assert bx.excluded_reason({"truth_number": "OP01-001"}, {"created_at": "2026-12-08 13:07:12+00"}) == "RANK_BUG_WINDOW"
    assert bx.excluded_reason({"truth_number": "OP01-001"}, {"created_at": "2026-12-08T13:15:00Z"}) is None
    assert bx.excluded_reason({"truth_number": "OP01-001"}, {"created_at": "2026-12-08 13:02:59"}) is None


def test_apply_counts_what_it_drops():
    answers = [{"run_id": "a", "truth_number": "BT18-004"}, {"run_id": "b", "truth_number": "OP01-001"},
               {"run_id": "c", "truth_number": "OP01-002"}, {"run_id": "d", "truth_number": "OP01-003"}]
    feedback = bx.feedback_by_run([{"run_id": "c", "feedback_at": "2026-12-08 13:10:00", "assist_provider": None},
                                   {"run_id": "d", "feedback_at": None, "assist_provider": "CARDSIGHT"}])
    kept, dropped = bx.apply(answers, feedback)
    assert [a["run_id"] for a in kept] == ["b"]
    assert dropped == {"PRINTING_UNKNOWN": 1, "RANK_BUG_WINDOW": 1, "CARDSIGHT_ASSISTED": 1}


def test_a_failed_read_still_drops_printing_unknown_and_says_so():
    class Broken:
        async def fetch(self, *args):
            raise RuntimeError("no function")
    kept, dropped = asyncio.run(bx.read_and_apply(Broken(), [], [{"run_id": "a", "truth_number": "OP10-111"},
                                                                  {"run_id": "b", "truth_number": "OP01-001"}]))
    assert [a["run_id"] for a in kept] == ["b"] and dropped == {"PRINTING_UNKNOWN": 1, "FEEDBACK_NOT_READ": 1}


def test_every_replay_mode_and_the_speed_check_apply_it():
    for name in ("recall_replay.py", "name_band_replay.py", "version_art_replay.py"):
        assert "benchmark_exclusions.read_and_apply" in (TOOLS / name).read_text(encoding="utf-8"), name
    assert "benchmark_exclusions.read_and_apply" in (ROOT / "backend/app/free_reader_speed_check.py").read_text(encoding="utf-8")
    for name in ("scan_bench.py", "early_sheet_replay.py"):     # through scan_bench.tier_a_reason
        assert "tier_a_reason" in (TOOLS / name).read_text(encoding="utf-8")
    sys.path.insert(0, str(TOOLS))
    spec = importlib.util.spec_from_file_location("scan_bench_exclusions_test", TOOLS / "scan_bench.py")
    sb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sb)
    assert sb.PRINTING_UNKNOWN is bx.PRINTING_UNKNOWN and sb.RANK_BUG is bx.RANK_BUG          # one source


def test_suspect_picture_tap_labels_are_never_truth():
    tap = {"level": "PRINTING", "picked_from": "CANDIDATES", "picked_via": None, "labelled_at": "2026-12-09 15:00:00+00"}
    assert bx.excluded_reason({"truth_number": "OP01-001", "bench_label": tap}, None) == "SUSPECT_PICTURE_TAP"
    # safe: a search pick, can't tell, card level, a recorded control, or outside the window (both ends)
    for safe in ({**tap, "picked_from": "SEARCH"}, {**tap, "level": "CANT_TELL", "picked_from": None},
                 {**tap, "level": "CARD"}, {**tap, "picked_via": "ROW_BUTTON"},
                 {**tap, "labelled_at": "2026-12-08 22:47:17+00"}, {**tap, "labelled_at": bx.SUSPECT_TAP_WINDOW[1]}):
        assert bx.bench_label_suspect_reason(safe) is None, safe
    assert bx.bench_label_suspect_reason({**tap, "labelled_at": "2026-12-08T22:47:18Z"}) == "SUSPECT_PICTURE_TAP"
    from datetime import datetime, timezone
    assert bx.bench_label_suspect_reason({**tap, "labelled_at": datetime(2026, 12, 10, 7, 45, tzinfo=timezone.utc)})
    kept, dropped = bx.apply([{"run_id": "a", "truth_number": "OP01-001", "bench_label": tap},
                              {"run_id": "b", "truth_number": "OP01-002"}], {})
    assert [a["run_id"] for a in kept] == ["b"] and dropped == {"SUSPECT_PICTURE_TAP": 1}


def test_the_suspect_window_is_the_one_in_the_migration():
    sql = (ROOT / "database/migrations/20261209090000_bench_suspect_picture_taps.sql").read_text(encoding="utf-8")
    start, end = (t.replace("T", " ") for t in bx.SUSPECT_TAP_WINDOW)
    assert f"p_labelled_at >= timestamptz '{start}+00'" in sql
    assert f"p_labelled_at < timestamptz '{end}+00'" in sql
