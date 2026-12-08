"""Every thread pool in the reader is sized explicitly (7 Dec 2026, reader-timing probe).

The host shows 48 CPUs while the container may use 4: a pool left at its default made 48 threads, the
container was CFS-throttled (271 of 1,000 periods) and one OCR read took 4-8 s instead of 0.2-0.4 s."""
from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / "tools" / "ocr_reader"
SERVICE = (READER / "ocr_reader_service.py").read_text(encoding="utf-8")
PICK = (READER / "picture_pick.py").read_text(encoding="utf-8")


def test_numeric_libraries_are_pinned_before_numpy_is_imported():
    pins = SERVICE.index("for _name in PINNED_ENV:")
    assert pins < SERVICE.index("import numpy as np")
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        assert f'"{name}"' in SERVICE.split("PINNED_ENV = (")[1].split(")")[0]
    spec = importlib.util.spec_from_file_location("ocr_reader_service_pins", READER / "ocr_reader_service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert os.environ["OMP_NUM_THREADS"] == "1" and os.environ["OPENBLAS_NUM_THREADS"] == "1"
    settings = module.thread_settings()
    assert settings["onnx_ocr_intra"] >= 1 and settings["onnx_ocr_inter"] == 1 and settings["onnx_picture_inter"] == 1
    assert settings["env"]["MKL_NUM_THREADS"] == "1"


def test_no_onnx_session_or_ocr_engine_is_left_on_default_threads():
    # Every RapidOCR engine the service serves with passes its thread counts; the timing probe's
    # default-thread run happens only when a caller names 0, and its default list never does.
    engines = [m.start() for m in re.finditer(r"RapidOCR\(", SERVICE)]
    assert SERVICE.count("RapidOCR(**detector_options(), intra_op_num_threads=THREADS, inter_op_num_threads=1)") == 1
    # 8 Dec 2026: the name-band cut's larger-detector engine is pinned the same way (engine_for).
    assert re.search(r'RapidOCR\(det_limit_side_len=int\(det\), det_limit_type="max",\s+'
                     r'intra_op_num_threads=THREADS, inter_op_num_threads=1\)', SERVICE)
    assert "def timing_probe(image, thread_options=(1, 2, 4), repeats" in SERVICE and len(engines) == 3
    assert "options.intra_op_num_threads = max(1, min(_pick_threads(), _cpu_limit()))" in PICK
    assert "options.inter_op_num_threads = 1" in PICK and PICK.count("InferenceSession(") == 1
    assert "cv2.setNumThreads(OPENCV_THREADS)" in SERVICE
    assert "pin_opencv()                     # before the first OpenCV call RapidOCR makes" in SERVICE
    assert '"thread_settings": thread_settings()' in SERVICE
    speed = (ROOT / "backend/app/free_reader_speed_check.py").read_text(encoding="utf-8")
    assert '"threads": [1, 2, 4]},' in speed
