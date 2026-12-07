"""The OCR reader's detector looks at the longest side, not an enlarged shortest side (6 Dec 2026)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ocr_reader_service", ROOT / "tools/ocr_reader/ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)


def test_the_default_limits_the_longest_side_to_960(monkeypatch):
    monkeypatch.delenv("OCR_DET_LIMIT_SIDE_LEN", raising=False)
    monkeypatch.delenv("OCR_DET_LIMIT_TYPE", raising=False)
    assert service.detector_options() == {"det_limit_side_len": 960, "det_limit_type": "max"}


def test_the_old_behaviour_can_be_measured_and_bad_values_fall_back(monkeypatch):
    monkeypatch.setenv("OCR_DET_LIMIT_SIDE_LEN", "736")
    monkeypatch.setenv("OCR_DET_LIMIT_TYPE", "MIN")
    assert service.detector_options() == {"det_limit_side_len": 736, "det_limit_type": "min"}
    monkeypatch.setenv("OCR_DET_LIMIT_SIDE_LEN", "99999")
    monkeypatch.setenv("OCR_DET_LIMIT_TYPE", "sideways")
    assert service.detector_options() == {"det_limit_side_len": 960, "det_limit_type": "max"}


def test_the_engine_and_the_benchmark_use_the_setting():
    source = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert "_engine = RapidOCR(**detector_options(), intra_op_num_threads=THREADS, inter_op_num_threads=1)" in source
    assert '"detector": detector_options()' in source
    bench = (ROOT / "tools/picture_benchmark_readonly/picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert 'os.environ.get("OCR_DET_LIMIT_SIDE_LEN", "960")' in bench and "det_limit_type=" in bench
