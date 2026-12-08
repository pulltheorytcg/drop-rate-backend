"""Pane checks are not phone photos (9 Dec 2026): stock or shop pictures uploaded through the scanner on the founder
account to test it were in the bench queue as if they were phone photos. One reviewed list, one scanner tag, one rule
for the bench, every replay, the label filter and the labelling queue."""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app import benchmark_exclusions as bx
from app import recognition_label_policy as policy
from app import scan_bench
from app.recognition_capture_quality import CaptureQuality

ROOT = Path(__file__).resolve().parents[1]
LISTED = "f91bc868-e290-4b57-8d63-b19e1fa9efc7"


def test_the_reviewed_list_is_loaded_and_well_formed():
    data = json.loads((ROOT / "backend/app/data/pane_test_uploads.json").read_text(encoding="utf-8"))
    assert len(data["run_ids"]) == len(set(data["run_ids"])) >= 9
    assert policy.PANE_TEST_UPLOAD_RUN_IDS == frozenset(r.lower() for r in data["run_ids"])
    assert LISTED in policy.PANE_TEST_UPLOAD_RUN_IDS


def test_listed_or_tagged_runs_are_never_truth():
    assert bx.excluded_reason({"run_id": LISTED, "truth_number": "OP01-001"}, None) == "PANE_TEST_UPLOAD"
    assert bx.excluded_reason({"run_id": LISTED.upper(), "truth_number": "OP01-001"}, None) == "PANE_TEST_UPLOAD"
    assert bx.excluded_reason({"run_id": "x", "truth_number": "OP01-001", "test_upload": True}, None) == "PANE_TEST_UPLOAD"
    assert bx.excluded_reason({"run_id": "x", "truth_number": "OP01-001", "test_upload": False}, None) is None
    kept, dropped = bx.apply([{"run_id": LISTED, "truth_number": "OP01-001"}, {"run_id": "y", "truth_number": "OP01-001"}], {})
    assert [k["run_id"] for k in kept] == ["y"] and dropped == {"PANE_TEST_UPLOAD": 1}


def test_the_label_filter_leaves_them_out_of_every_export():
    sql = policy.training_label_sql("f", run_column="f.run_id")
    assert all(f"'{run_id}'" in sql for run_id in policy.PANE_TEST_UPLOAD_RUN_IDS)
    assert "'56875b17-1878-44ca-999f-1856b2809202'" in sql, "the known-wrong label stays excluded too"


def test_the_labelling_queue_skips_them():
    source = inspect.getsource(scan_bench.bench_queue)
    assert "PANE_TEST_UPLOAD_RUN_IDS" in source and "skipped = skipped +" in source


def test_the_scanner_tag_is_kept_on_the_scan_row():
    quality = CaptureQuality.model_validate({"checks_version": "pane-check", "test_upload": True})
    assert quality.stored()["test_upload"] is True
    assert "test_upload" not in CaptureQuality.model_validate({"checks_version": "c1"}).stored()
