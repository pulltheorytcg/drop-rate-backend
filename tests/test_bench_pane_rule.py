"""The scan bench leaves pane checks out of tier A (9 Dec 2026): the reviewed list, or a scan tagged test_upload."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"


def load():
    sys.path.insert(0, str(TOOLS))
    spec = importlib.util.spec_from_file_location("scan_bench_pane_rule", TOOLS / "scan_bench.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_listed_and_tagged_scans_never_reach_tier_a():
    bench = load()
    good = {"outcome": "CONFIRMED_TOP", "label_provenance": "OUR_MODEL_SUGGESTION", "selected_catalogue_id": "c",
            "truth_number": "OP01-001"}
    assert bench.tier_a_reason({**good, "run_id": "x"}, None, True) is None
    assert bench.tier_a_reason({**good, "run_id": "F91BC868-E290-4B57-8D63-B19E1FA9EFC7"}, None, True) == "PANE_TEST_UPLOAD"
    assert bench.tier_a_reason({**good, "run_id": "x", "test_upload": True}, None, True) == "PANE_TEST_UPLOAD"
    assert len(bench.PANE_TEST_UPLOADS) >= 9 and 0.9 <= bench.PANE_SUSPECT_SIM < 1
