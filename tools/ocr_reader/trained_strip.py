"""The trained number reader inside the free reader service (19 Dec 2026, off unless its model is configured).

The strip-training pilot (#1481) fine-tuned PP-OCRv4's English recogniser on number strips. On strips cut from
library pictures it beat RapidOCR's stock recogniser by 39.6 points; on real seller photos it has NOT been measured
(tools/picture_benchmark_readonly/trained_strip_replay.py, mode TRAINED_STRIP_READER, does that, read only).

Here it is an ADDITIONAL reader, never a replacement: RapidOCR's own text detector finds the lines as today, each
line is read by RapidOCR (unchanged) and, when a caller asks for it on a cut ("trained": true), again by the trained
model. The reply then carries "trained_lines" beside "lines". The API decides whether to use them
(TCG_R7C_TRAINED_STRIP, off).

Configuration (all on the reader service; nothing loads without both):
    OCR_TRAINED_STRIP_MODEL    path of the exported ONNX model on the reader's volume (e.g. /data/models/strip.onnx)
    OCR_TRAINED_STRIP_SHA256   the SHA-256 the training job recorded for it (its job-state report's model.sha256)
Fail closed: a missing file, a wrong size or checksum, or an ONNX error leaves the model unloaded; a read asking for
it then returns the stock lines with "trained_error" and never fails because of it.

Pre- and post-processing are the ones the training job's step 6 used (compare_strips.py): PaddleOCR's 48x320
resize, greedy CTC with PaddleOCR's English dictionary (en_dict.txt, Apache-2.0, commit 2172c14b) plus space.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

log = logging.getLogger("ocr_reader.trained_strip")

HERE = Path(__file__).resolve().parent
DICT_PATH = HERE / "en_dict.txt"
SHAPE = (3, 48, 320)
MAX_MODEL_BYTES = 200 * 1024 * 1024
MAX_LINES = 40                 # per cut: a strip has a handful of lines; anything more is not read twice

_lock = threading.Lock()
_state: dict[str, Any] = {"loaded": False, "error": "NOT_CONFIGURED", "sha256": None, "session": None}


def characters(dict_path: Path = DICT_PATH, use_space: bool = True) -> list[str]:
    chars = [line.rstrip("\r\n") for line in dict_path.read_text(encoding="utf-8").splitlines()]
    return ["blank", *chars, *([" "] if use_space else [])]


def resize_norm(image, shape: tuple[int, int, int] = SHAPE):
    """PaddleOCR's RecResizeImg: height 48, width at most 320, scaled to -1..1, zero padded on the right."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    channels, height, width = shape
    h, w = image.shape[:2]
    resized_w = min(width, int(math.ceil(height * w / float(max(h, 1)))))
    resized = cv2.resize(image, (max(resized_w, 1), height)).astype("float32")
    resized = (resized.transpose((2, 0, 1)) / 255.0 - 0.5) / 0.5
    padded = np.zeros((channels, height, width), dtype=np.float32)
    padded[:, :, :resized.shape[2]] = resized
    return padded


def ctc_decode(probs, chars: Sequence[str]) -> str:
    best = probs.argmax(axis=-1)
    out, previous = [], -1
    for index in best.tolist():
        if index != previous and index != 0 and index < len(chars):
            out.append(chars[index])
        previous = index
    return "".join(out)


def box_crop(image, box):
    """The axis-aligned rectangle around one detected line (RapidOCR's four corner points); None when degenerate."""
    try:
        xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
    except (TypeError, ValueError, IndexError):
        return None
    if not xs or not ys:
        return None
    h, w = image.shape[:2]
    left, right = max(0, int(math.floor(min(xs)))), min(w, int(math.ceil(max(xs))))
    top, bottom = max(0, int(math.floor(min(ys)))), min(h, int(math.ceil(max(ys))))
    if right - left < 2 or bottom - top < 2:
        return None
    return image[top:bottom, left:right]


def verify_bytes(data: bytes, want_sha256: str) -> None:
    if not want_sha256 or len(want_sha256) != 64:
        raise ValueError("TRAINED_SHA256_MISSING")
    if hashlib.sha256(data).hexdigest() != want_sha256.lower():
        raise ValueError("TRAINED_MODEL_CHECKSUM")


def load(path: str | None = None, sha256: str | None = None, *, session_factory: Callable | None = None) -> dict:
    """Load the model once (thread-safe). Returns status(); never raises."""
    path = os.environ.get("OCR_TRAINED_STRIP_MODEL", "").strip() if path is None else path
    sha256 = os.environ.get("OCR_TRAINED_STRIP_SHA256", "").strip() if sha256 is None else sha256
    with _lock:
        if _state["loaded"]:
            return status()
        if not path:
            _state.update(loaded=False, error="NOT_CONFIGURED", session=None)
            return status()
        try:
            size = os.path.getsize(path)
            if size <= 0 or size > MAX_MODEL_BYTES:
                raise ValueError("TRAINED_MODEL_SIZE")
            with open(path, "rb") as handle:
                data = handle.read()
            verify_bytes(data, sha256)
            if session_factory is None:
                import onnxruntime as ort  # noqa: PLC0415
                options = ort.SessionOptions()
                options.intra_op_num_threads = 1
                options.inter_op_num_threads = 1
                session = ort.InferenceSession(data, options, providers=["CPUExecutionProvider"])
            else:
                session = session_factory(data)
            chars = characters()
            _state.update(loaded=True, error=None, sha256=sha256.lower(), session=session, chars=chars,
                          input=session.get_inputs()[0].name)
        except FileNotFoundError:
            _state.update(loaded=False, error="TRAINED_MODEL_MISSING", session=None)
        except ValueError as exc:
            _state.update(loaded=False, error=str(exc)[:40], session=None)
        except Exception as exc:  # noqa: BLE001 - never stops the reader
            _state.update(loaded=False, error=f"TRAINED_LOAD_{type(exc).__name__}"[:40], session=None)
        if not _state["loaded"]:
            log.warning("OCR_TRAINED_STRIP_UNAVAILABLE error=%s", _state["error"])
        return status()


def reset() -> None:
    """Tests only: forget the loaded model."""
    with _lock:
        _state.clear()
        _state.update(loaded=False, error="NOT_CONFIGURED", sha256=None, session=None)


def status() -> dict[str, Any]:
    return {"loaded": bool(_state.get("loaded")), "error": _state.get("error"),
            "sha256": (_state.get("sha256") or "")[:12] or None}


def read_line(crop) -> str:
    import numpy as np  # noqa: PLC0415
    session = _state["session"]
    probs = session.run(None, {_state["input"]: resize_norm(crop)[np.newaxis]})[0][0]
    return ctc_decode(probs, _state["chars"])


def lines_for(image_rgb, result: Sequence[Any] | None) -> tuple[list[str] | None, str | None]:
    """The trained model's reading of every line RapidOCR detected (same order), or (None, reason).

    A line whose box cannot be cut reads as "" so the two lists stay aligned. Never raises."""
    if not _state.get("loaded"):
        return None, str(_state.get("error") or "NOT_CONFIGURED")
    out: list[str] = []
    try:
        for line in list(result or [])[:MAX_LINES]:
            crop = box_crop(image_rgb, line[0])
            out.append(read_line(crop) if crop is not None else "")
    except Exception as exc:  # noqa: BLE001 - the stock lines still go back
        return None, f"TRAINED_READ_{type(exc).__name__}"[:40]
    return out, None
