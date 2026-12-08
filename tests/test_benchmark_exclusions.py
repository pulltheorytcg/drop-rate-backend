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
