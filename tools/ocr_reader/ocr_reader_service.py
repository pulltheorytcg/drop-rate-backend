"""Internal free OCR reader (Plan 25, architecture decision 5 Dec 2026).

A small private service: it reads text on a card photo with RapidOCR (PP-OCRv4,
ONNX, CPU) and returns the text lines and how long each read took. It knows
nothing about cards, prices or accounts, writes nothing, and keeps nothing.
The API decides what the text means (game pattern, valid numbers, names).

Runs as its own Railway service on private networking only (no public domain).
Every request but the health check needs the shared key in X-OCR-Reader-Key;
with no key configured, every read is refused.

Routes:
    GET  /healthz        engine loaded or not, and the deployment id (no key needed, no data)
    POST /v1/read        {"image_b64": ..., "cuts": [{"name": "strip", "fill": 0.86}, {"name": "name"}],
                          "lane": "scan" | "pre_read"}
    GET  /v1/stats       process CPU seconds, memory, reads in flight, busy refusals (key needed)
    POST /v1/features/index, GET /v1/features/index, POST /v1/features/nearest
                         9 Dec 2026, read-only: a photo's nearest library pictures over one game's whole gallery
                         (nearest.py), in its own lane, refused at once while any live read runs (key needed)
    POST /v1/features/indexes  12 Dec 2026: several games at once, queued; "persist" keeps each game's list so the
                         reader rebuilds it on start (nearest.py)

Load (phone test 7 Dec 2026): with one CPU, several scans in flight and the pre-read frames, every
read queued past the API's time limit. Reads now run in lanes with a fixed number of slots each
(scan reads, pre-read frames, picture picks); a read that cannot start within its lane's short wait
is refused at once with 503 BUSY, so the API falls through to the paid answer instead of piling up.
ONNX Runtime is given the container's CPU limit as its thread count, not the host's core count.

Usage:
    python tools/ocr_reader/ocr_reader_service.py --self-test     # no network: reads a printed number
    python tools/ocr_reader/ocr_reader_service.py                 # the service, on $PORT (default 8080)
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import io
import json
import logging
import os
import sys
import time
from typing import Any

# 7 Dec 2026 (reader-timing probe): the host shows 48 CPUs (AMD EPYC) while the container may use 4
# (cgroup cpu.max 400000/100000). Any thread pool left at its default sizes itself to 48 threads, blows
# through the quota and gets the whole container CFS-throttled (271 of 1,000 periods, 925 s throttled):
# one OCR read is 0.2-0.4 s capped, 4-8 s on default threads. So every numeric library is told its
# thread count here, BEFORE numpy, OpenCV or ONNX Runtime is imported: BLAS/OpenMP/MKL/numexpr = 1 (the
# small matrix work here gains nothing from threads), OpenCV = 1 (set after import, below), ONNX Runtime
# sessions = their own explicit counts (RapidOCR: THREADS; the picture model: OCR_PICK_THREADS).
PINNED_ENV = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
              "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS")
# 7 Dec 2026: a malformed OCR_LIBRARY_THREADS (anything but a whole number 1-16) pins 1, never passes
# through to the libraries (an invalid value would leave them at their 48-thread default).
_library_threads = os.environ.get("OCR_LIBRARY_THREADS", "1").strip()
if not (_library_threads.isdigit() and 1 <= int(_library_threads) <= 16):
    print("SETTING_INVALID_FALLBACK name=OCR_LIBRARY_THREADS fallback=1", file=sys.stderr)
    _library_threads = "1"
for _name in PINNED_ENV:
    os.environ[_name] = _library_threads

import numpy as np  # noqa: E402 - after the thread pins above, on purpose
# Module-level on purpose (5 Dec 2026): with postponed annotations FastAPI resolves a route's
# "Request" from these globals. Imported inside build_app it could not, took `request` for a
# required query parameter and answered 422 to every read.
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse



def _sibling(name: str):
    """A module from this folder, whether this file runs as a script, a package module or a test's spec load."""
    import importlib.util  # noqa: PLC0415
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


trained_strip = _sibling("trained_strip")   # 19 Dec 2026: the trained number reader (off unless configured)

log = logging.getLogger("ocr_reader")

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 30_000_000
STRIP = (0.80, 1.03)        # number band, as shares of the card's height (benchmark run 3)
NAME_BAND = (0.0, 0.20)     # name band at the top of the card
STRIP_UPSCALE = 2.5
# Recall step 3 (6 Dec 2026): the lower part of the card, wider than the strip, for numbers the fixed
# strip misses (DBS Masters bottom left, cards framed a little high or low). Enlarged like the strip.
LOWER_BAND = (0.60, 1.04)
# 7 Dec 2026 (LOWER_CUT_SIZES on 123 kept scans): the lower cut at 1.5x kept the numbers (main 45 right /
# 2 wrong against 46 / 3 at 2.5x; phone test 17 / 0 both) and halved its time (p50 1.66 -> 0.75 s).
# OCR_LOWER_UPSCALE sets it; 2.5 (as before) until the recall replay gate and a live-speed check pass.
def _lower_upscale() -> float:
    try:
        value = float(os.environ.get("OCR_LOWER_UPSCALE", "") or 2.5)
    except ValueError:
        return 2.5
    return value if 1.0 <= value <= 4.0 else 2.5


LOWER_UPSCALE = _lower_upscale()
# Overnight part 2, section D (7 Dec 2026): the number strip read three ways and at two sizes, so a read
# can be accepted when two variants agree: as is, contrast-equalised, glare-reduced, and larger.
STRIP_VARIANTS = ("strip_eq", "strip_deglare", "strip_big")
STRIP_BIG_UPSCALE = 4.0
# 12 Dec 2026 (R7c live part 3): "card" is the whole card as the guide frames it (card_box at the cut's fill), read
# with the larger detector: the bench's whole-card read (scan_bench whole_reader on guide_card), used by the R7c shadow.
CUT_NAMES = ("strip", "name", "photo", "lower", "card", *STRIP_VARIANTS)
TRAINED_CUTS = ("strip", "lower", "card", *STRIP_VARIANTS)   # cuts the trained number reader may read again
MAX_CUTS = 8
_engine: Any = None
# 8 Dec 2026: a name-band cut may ask for a larger text detector (NAME_BAND_REPLAY); one engine per size,
# loaded on first use. Only these sizes, so a caller can never make the reader load engines without end.
DET_SIDES = (960, 2000)
NAME_BAND_LIMITS = (-0.10, 1.10)
_det_engines: dict[int, Any] = {}


def cpu_limit() -> int:
    """The container's CPU limit (cgroup v2 cpu.max, then v1), else the visible CPUs; at least 1.
    os.cpu_count() reports the host's cores on Railway, which made ONNX Runtime start far too many threads."""
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max", encoding="ascii").read().split()[:2]
        if quota != "max":
            return max(1, int(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    try:
        quota = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", encoding="ascii").read())
        period = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us", encoding="ascii").read())
        if quota > 0:
            return max(1, quota // period)
    except (OSError, ValueError):
        pass
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except AttributeError:
        return max(1, os.cpu_count() or 1)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.environ.get(name, "") or default)))
    except ValueError:
        return default


CPUS = cpu_limit()
# Lanes: (slots, seconds a read may wait for a slot before it is refused BUSY). Overridable for tuning.
LANES = {
    "scan": (_env_int("OCR_SCAN_SLOTS", max(1, CPUS // 2), 1, 16), float(os.environ.get("OCR_SCAN_WAIT_S", "") or 1.0)),
    "pre_read": (_env_int("OCR_PRE_READ_SLOTS", 1, 1, 8), float(os.environ.get("OCR_PRE_READ_WAIT_S", "") or 0.3)),
    "pick": (_env_int("OCR_PICK_SLOTS", 1, 1, 8), float(os.environ.get("OCR_PICK_WAIT_S", "") or 1.0)),
    # 8 Dec 2026: the late name read (the whole photo, about 1.7 s) has its own lane: never a scan slot, at most
    # OCR_LATE_SLOTS at once, refused at once when busy, so a fast seller's late reads cannot pile up.
    "late": (_env_int("OCR_LATE_SLOTS", 1, 1, 4), float(os.environ.get("OCR_LATE_WAIT_S", "") or 0.2)),
    # 9 Dec 2026: nearest pictures over a game's gallery (bench first stage): one slot, its own lane, never a scan
    # slot; besides, a call is refused at once while any live lane below has a read running (live_busy).
    "nearest": (1, 0.2),
    # 12 Dec 2026 (R7c live part 3): the silent R7c shadow's read, after a scan's answer was sent. Never a live lane;
    # refused at once while any live read runs (as the nearest lane), so it never delays a scan's start.
    "shadow": (1, 0.2),
}
LIVE_LANES = ("scan", "pre_read", "pick", "late")
# Threads one read may use: the CPUs shared by the scan slots (pre-read and pick reads are small).
THREADS = _env_int("OCR_THREADS", max(1, CPUS // max(1, LANES["scan"][0])), 1, 16)
OPENCV_THREADS = _env_int("OCR_OPENCV_THREADS", 1, 1, 16)


def pin_opencv() -> int | None:
    """OpenCV's own pool (ORB, resizing, RapidOCR's preprocessing): sized here, never to the host."""
    try:
        import cv2  # noqa: PLC0415
        cv2.setNumThreads(OPENCV_THREADS)
        return int(cv2.getNumThreads())
    except Exception:  # noqa: BLE001 - OpenCV missing: nothing to pin
        return None


def thread_settings() -> dict[str, Any]:
    """Every thread pool's size, for /v1/stats: none may be left at the host's default."""
    return {"onnx_ocr_intra": THREADS, "onnx_ocr_inter": 1,
            "onnx_picture_intra": _env_int("OCR_PICK_THREADS", 2, 1, 16), "onnx_picture_inter": 1,
            "opencv": pin_opencv(), "env": {name: os.environ.get(name) for name in PINNED_ENV}}


_stats: dict[str, Any] = {"in_flight": 0, "busy_refusals": 0, "by_lane": {}}
_timing = {"busy": False}
STRIP_FILL_DEFAULT = 0.86          # the API's STRIP_FILL (app.free_number_reader)
LANE_COUNTS = {"done": 0, "busy": 0, "wait_ms_total": 0.0, "wait_ms_max": 0.0, "work_ms_total": 0.0, "work_ms_max": 0.0}


def detector_options() -> dict[str, Any]:
    """How large the text detector looks (6 Dec 2026).

    RapidOCR's default enlarges a picture until its SHORTEST side is 736 px, so a 1200x100 number
    strip was read at about 8800x736 (detection alone took about 3 s per strip on a laptop, and the
    shadow reads took 2-3 s). Limiting the LONGEST side to 960 px makes detection about 30x faster;
    the text itself is still read from the full-size picture. Overridable for the benchmark:
    OCR_DET_LIMIT_SIDE_LEN (pixels) and OCR_DET_LIMIT_TYPE ("max" or "min"; "min" with 736 is the
    old behaviour)."""
    side = os.environ.get("OCR_DET_LIMIT_SIDE_LEN", "960").strip()
    kind = os.environ.get("OCR_DET_LIMIT_TYPE", "max").strip().lower()
    return {"det_limit_side_len": int(side) if side.isdigit() and 320 <= int(side) <= 4096 else 960,
            "det_limit_type": kind if kind in {"max", "min"} else "max"}


def engine():
    """RapidOCR, loaded once (None when it cannot load)."""
    global _engine
    if _engine is None:
        try:
            pin_opencv()                     # before the first OpenCV call RapidOCR makes
            from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
            _engine = RapidOCR(**detector_options(), intra_op_num_threads=THREADS, inter_op_num_threads=1)
        except Exception as exc:  # noqa: BLE001
            log.warning("OCR_ENGINE_UNAVAILABLE type=%s", type(exc).__name__)
            _engine = False
    return _engine or None


def engine_for(det: int | None):
    """The engine for one cut: today's, or (a name-band cut asking for it) one with a larger detector."""
    if not det or det == detector_options()["det_limit_side_len"]:
        return engine()
    if det not in _det_engines:
        try:
            pin_opencv()
            from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
            _det_engines[det] = RapidOCR(det_limit_side_len=int(det), det_limit_type="max",
                                         intra_op_num_threads=THREADS, inter_op_num_threads=1)
        except Exception as exc:  # noqa: BLE001
            log.warning("OCR_ENGINE_UNAVAILABLE det=%s type=%s", det, type(exc).__name__)
            _det_engines[det] = False
    return _det_engines[det] or None


def card_box(size: tuple[int, int], fill: float) -> tuple[float, float, float, float]:
    """The card as the scanner's guide crop frames it: centred, ``fill`` of the width, card-shaped."""
    width, height = size
    card_w = width * fill
    card_h = min(height, card_w * 88 / 63)
    left, top = (width - card_w) / 2, (height - card_h) / 2
    return left, top, card_w, card_h


def cut(image, name: str, fill: float, band_shares: tuple[float, float] | None = None):
    """A strip, the name band (or, given ``band_shares``, the name read at that height), or the whole photo."""
    from PIL import Image  # noqa: PLC0415
    if name == "photo":
        return image
    left, top, card_w, card_h = card_box(image.size, fill)
    if name == "card":
        return image.crop((round(left), round(top), round(left + card_w), round(top + card_h)))
    low, high = {"strip": STRIP, "lower": LOWER_BAND}.get(name, STRIP if name in STRIP_VARIANTS else NAME_BAND)
    if name == "name" and band_shares is not None:
        low, high = band_shares
    band = image.crop((round(left), max(0, round(top + card_h * low)), round(left + card_w),
                       round(min(image.size[1], top + card_h * high))))
    if name == "lower":
        band = band.resize((round(band.width * LOWER_UPSCALE), round(band.height * LOWER_UPSCALE)), Image.LANCZOS)
    elif name in ("strip", "strip_eq", "strip_deglare"):
        band = band.resize((round(band.width * STRIP_UPSCALE), round(band.height * STRIP_UPSCALE)), Image.LANCZOS)
    elif name == "strip_big":
        band = band.resize((round(band.width * STRIP_BIG_UPSCALE), round(band.height * STRIP_BIG_UPSCALE)), Image.LANCZOS)
    if name == "strip_eq":
        band = equalised(band)
    elif name == "strip_deglare":
        band = deglared(band)
    return band


def equalised(image):
    """Local contrast evened out (CLAHE on the lightness), for faint or low-contrast print."""
    import cv2  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    lab = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2LAB)
    lab[:, :, 0] = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(lab[:, :, 0])
    return Image.fromarray(cv2.cvtColor(lab, cv2.COLOR_LAB2RGB))


def deglared(image):
    """Highlights pulled down (sleeves and foil): bright pixels compressed, the rest kept."""
    from PIL import Image  # noqa: PLC0415
    array = np.asarray(image.convert("RGB")).astype(np.float32)
    bright = array > 200
    array[bright] = 200 + (array[bright] - 200) * 0.25
    return Image.fromarray(np.clip(array * (255.0 / 215.0), 0, 255).astype(np.uint8))


def read_image_scored(image, det: int | None = None) -> tuple[list[str], list[float], float]:
    """Text lines, the engine's confidence for each line (0-1), and milliseconds for one image."""
    lines, scores, ms, _raw = read_image_raw(image, det)
    return lines, scores, ms


def read_image_raw(image, det: int | None = None) -> tuple[list[str], list[float], float, tuple[Any, Any]]:
    """As read_image_scored, plus (the RGB array, RapidOCR's raw result with each line's box) for a second reader."""
    reader = engine_for(det)
    if reader is None:
        raise RuntimeError("OCR_ENGINE_UNAVAILABLE")
    began = time.perf_counter()
    rgb = np.asarray(image.convert("RGB"))
    result, _ = reader(rgb)
    lines = [str(line[1]) for line in (result or [])]
    scores = []
    for line in result or []:
        try:
            scores.append(round(float(line[2]), 3))
        except (IndexError, TypeError, ValueError):
            scores.append(0.0)
    return lines, scores, round((time.perf_counter() - began) * 1000, 1), (rgb, result)


def cpu_facts() -> dict[str, Any]:
    """What CPU the reader really has: the cgroup quota and throttling, the CPUs it may run on, the model."""
    def read(path: str) -> str | None:
        try:
            return open(path, encoding="ascii", errors="replace").read().strip()
        except OSError:
            return None
    model = None
    info = read("/proc/cpuinfo") or ""
    for line in info.splitlines():
        if line.startswith("model name"):
            model = line.split(":", 1)[1].strip()
            break
    try:
        usable = len(os.sched_getaffinity(0))
    except AttributeError:
        usable = None
    return {"cpu_max": read("/sys/fs/cgroup/cpu.max"), "cpu_stat": read("/sys/fs/cgroup/cpu.stat"),
            "os_cpu_count": os.cpu_count(), "usable_cpus": usable, "cpu_limit": CPUS, "threads": THREADS,
            "model": model}


def timing_probe(image, thread_options=(1, 2, 4), repeats: int = 2) -> dict[str, Any]:
    """7 Dec 2026 (calm reads took 4-9 s on 4 vCPU against 1.4-2.6 s on 1 vCPU the day before): time one
    photo's strip and lower reads with fresh engines at each thread count (0 = ONNX Runtime's default),
    split into the cut (crop and enlarge) and RapidOCR's own detect / classify / recognise times, plus the
    shared engine as it runs now, and the cgroup throttling before and after. Diagnostic only."""
    from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
    before = cpu_facts()
    out: dict[str, Any] = {"cuts": {}, "engines": {}}
    cuts = {}
    for name in ("strip", "lower"):
        began = time.perf_counter()
        band = cut(image, name, STRIP_FILL_DEFAULT)
        out["cuts"][name] = {"ms_cut": round((time.perf_counter() - began) * 1000, 1), "size": list(band.size)}
        cuts[name] = np.asarray(band.convert("RGB"))

    def measure(reader) -> dict[str, Any]:
        parts = {}
        for name, array in cuts.items():
            runs = []
            for _ in range(max(1, repeats)):
                began = time.perf_counter()
                result, elapse = reader(array)
                runs.append({"ms": round((time.perf_counter() - began) * 1000, 1), "boxes": len(result or []),
                             "det_cls_rec_s": [round(float(x), 3) for x in (elapse or [])]})
            parts[name] = runs
        return parts
    shared = engine()
    if shared is not None:
        out["engines"]["shared"] = measure(shared)
    for threads in thread_options:
        options = {**detector_options()}
        if threads:
            options.update(intra_op_num_threads=int(threads), inter_op_num_threads=1)
        began = time.perf_counter()
        fresh = RapidOCR(**options)
        load_ms = round((time.perf_counter() - began) * 1000, 1)
        out["engines"][f"threads_{threads or 'default'}"] = {"load_ms": load_ms, **measure(fresh)}
        del fresh
    return {**out, "cpu_before": before, "cpu_after": cpu_facts()}


def read_image(image) -> tuple[list[str], float]:
    """Text lines and milliseconds for one image."""
    lines, _scores, ms = read_image_scored(image)
    return lines, ms


def decode(image_b64: str):
    from PIL import Image  # noqa: PLC0415
    try:
        data = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("BAD_IMAGE") from exc
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("IMAGE_SIZE")
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("BAD_IMAGE") from exc
    return image.convert("RGB")


def parse_cuts(raw: Any) -> list[tuple[str, float]]:
    cuts = raw if isinstance(raw, list) and raw else [{"name": "strip", "fill": 0.86}]
    out = []
    for item in cuts[:MAX_CUTS]:
        if not isinstance(item, dict) or item.get("name") not in CUT_NAMES:
            raise ValueError("BAD_CUT")
        fill = float(item.get("fill", 0.86))
        if not 0.5 <= fill <= 1.0:
            raise ValueError("BAD_CUT")
        out.append((str(item["name"]), fill))
    return out


def parse_extras(raw: Any) -> list[dict[str, Any]]:
    """Per cut (same order as parse_cuts): an optional "band" ([low, high], shares of the card; name cut only)
    and "det" (detector size; name cut or the whole photo) (8 Dec 2026, the name where a game prints it)."""
    cuts = raw if isinstance(raw, list) and raw else [{}]
    out = []
    for item in cuts[:MAX_CUTS]:
        band, det, trained = item.get("band"), item.get("det"), item.get("trained", False)
        # 19 Dec 2026: "trained": true asks for the trained number reader's lines too (trained_strip.py), number cuts only.
        if not isinstance(trained, bool) or (trained and item.get("name") not in TRAINED_CUTS):
            raise ValueError("BAD_CUT")
        if (band is not None and item.get("name") != "name") or (det is not None and item.get("name") not in ("name", "photo", "card")):
            raise ValueError("BAD_CUT")
        if band is not None:
            if not isinstance(band, list) or len(band) != 2:
                raise ValueError("BAD_CUT")
            low, high = float(band[0]), float(band[1])
            if not NAME_BAND_LIMITS[0] <= low < high <= NAME_BAND_LIMITS[1]:
                raise ValueError("BAD_CUT")
            band = (round(low, 3), round(high, 3))
        if det is not None:
            if isinstance(det, bool) or int(det) not in DET_SIDES:
                raise ValueError("BAD_CUT")
            det = int(det)
        out.append({"band": band, "det": det, **({"trained": True} if trained else {})})
    return out


def read_key(name: str, fill: float, band: tuple[float, float] | None = None, det: int | None = None) -> str:
    """The reply's key for one cut ("name@0.86" as before; a banded name cut says its band and detector)."""
    if name == "photo":
        return f"photo@det{det}" if det else name
    key = f"{name}@{fill}"
    if band is not None:
        key += f"@{band[0]}-{band[1]}"
    if det:
        key += f"@det{det}"
    return key


MIN_KEY_LENGTH = 32


def key_usable(expected: str | None) -> bool:
    """A configured key that is a real secret: 32+ characters and not an unexpanded template.

    5 Dec 2026: Railway expands ${{secret(...)}} only in templates; in a service variable the
    literal text stays, and that text is public in the PR. Such a key reads nothing."""
    key = str(expected or "")
    return len(key) >= MIN_KEY_LENGTH and "${{" not in key and "}}" not in key


def key_ok(given: str | None, expected: str | None) -> bool:
    """Constant-time key check; no usable configured key means no reads at all."""
    return key_usable(expected) and bool(given) and hmac.compare_digest(str(given), str(expected))


def handle_read(body: dict, given_key: str | None, expected_key: str | None) -> tuple[int, dict]:
    if not key_ok(given_key, expected_key):
        return 401, {"error": "UNAUTHORISED"}
    try:
        image = decode(str(body.get("image_b64") or ""))
        cuts = parse_cuts(body.get("cuts"))
        extras = parse_extras(body.get("cuts"))
    except (ValueError, TypeError) as exc:
        return 400, {"error": str(exc) if str(exc) in {"BAD_IMAGE", "IMAGE_SIZE", "BAD_CUT"} else "BAD_REQUEST"}
    began = time.perf_counter()
    reads = {}
    try:
        for (name, fill), extra in zip(cuts, extras):
            band = cut(image, name, fill, extra["band"])
            if extra.get("trained"):
                lines, scores, ms, (rgb, raw) = read_image_raw(band, extra["det"])
            else:      # unchanged path when the trained reader is not asked for
                lines, scores, ms = read_image_scored(band, extra["det"])
            # 6 Dec 2026: "scores" is added beside "lines" (same order); older callers ignore it.
            # "px": the band's size in the photo before enlarging (recall step 3: strip height per scan).
            scale = (STRIP_BIG_UPSCALE if name == "strip_big" else LOWER_UPSCALE if name == "lower"
                     else STRIP_UPSCALE if name in ("strip", "strip_eq", "strip_deglare") else 1.0)
            reads[read_key(name, fill, extra["band"], extra["det"])] = {
                "lines": lines, "scores": scores, "ms": ms,
                "px": [round(band.width / scale), round(band.height / scale)]}
            if extra.get("trained"):
                # 19 Dec 2026: the trained reader's lines for the SAME detected boxes; stock lines are unchanged.
                trained_began = time.perf_counter()
                trained_lines, trained_error = trained_strip.lines_for(rgb, raw)
                entry = reads[read_key(name, fill, extra["band"], extra["det"])]
                if trained_lines is None:
                    entry["trained_error"] = trained_error
                else:
                    entry["trained_lines"] = trained_lines
                    entry["trained_ms"] = round((time.perf_counter() - trained_began) * 1000, 1)
    except RuntimeError as exc:
        return 503, {"error": str(exc)}
    return 200, {"reads": reads, "ms": round((time.perf_counter() - began) * 1000, 1),
                 "engine": "RapidOCR 1.4.4 (PP-OCRv4, ONNX, CPU)", "detector": detector_options()}


def handle_pick(body: dict, given_key: str | None, expected_key: str | None, *, pick_fn=None) -> tuple[int, dict]:
    """Recall step 2 (6 Dec 2026): the photo's card against reference pictures of one card number."""
    if not key_ok(given_key, expected_key):
        return 401, {"error": "UNAUTHORISED"}
    urls = body.get("reference_urls")
    if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
        return 400, {"error": "BAD_REFERENCES"}
    try:
        image = decode(str(body.get("image_b64") or ""))
        fill = float(body.get("fill", 0.86))
        if not 0.5 <= fill <= 1.0:
            raise ValueError("BAD_CUT")
    except (ValueError, TypeError) as exc:
        return 400, {"error": str(exc) if str(exc) in {"BAD_IMAGE", "IMAGE_SIZE", "BAD_CUT"} else "BAD_REQUEST"}
    if pick_fn is None:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import picture_pick  # noqa: PLC0415 - same folder
        if picture_pick.embedder() is None:
            return 503, {"error": "PICTURE_MODEL_UNAVAILABLE"}
        pick_fn = picture_pick.pick
    left, top, card_w, card_h = card_box(image.size, fill)
    card = image.crop((round(left), round(top), round(left + card_w), round(top + card_h)))
    return 200, pick_fn(card, urls)


def handle_nearest(body: dict, given_key: str | None, expected_key: str | None, galleries, *,
                   embed_fn=None) -> tuple[int, dict]:
    """The photo's card cut as for a pick, embedded with the pinned picture model, against one game's index."""
    if not key_ok(given_key, expected_key):
        return 401, {"error": "UNAUTHORISED"}
    if galleries is None:
        return 409, {"error": "FEATURE_CACHE_OFF"}
    try:
        image = decode(str(body.get("image_b64") or ""))
        fill = float(body.get("fill", 0.86))
        k = int(body.get("k", 20))
        if not 0.5 <= fill <= 1.0 or not 1 <= k <= 200:
            raise ValueError("BAD_CUT")
    except (ValueError, TypeError) as exc:
        return 400, {"error": str(exc) if str(exc) in {"BAD_IMAGE", "IMAGE_SIZE", "BAD_CUT"} else "BAD_REQUEST"}
    if embed_fn is None:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import picture_pick  # noqa: PLC0415 - same folder
        if picture_pick.embedder() is None:
            return 503, {"error": "PICTURE_MODEL_UNAVAILABLE"}
        embed_fn = picture_pick.embed
    names = body.get("indexes")
    sims_for = body.get("sims_for")
    if names is not None and (not isinstance(names, list) or not 0 < len(names) <= 8
                              or not all(isinstance(n, str) for n in names)):
        return 400, {"error": "BAD_INDEXES"}
    if sims_for is not None and (not isinstance(sims_for, list) or len(sims_for) > SIMS_MAX
                                 or not all(isinstance(u, str) for u in sims_for)):
        return 400, {"error": "BAD_SIMS_FOR"}
    left, top, card_w, card_h = card_box(image.size, fill)
    card = image.crop((round(left), round(top), round(left + card_w), round(top + card_h)))
    began = time.perf_counter()
    vector = embed_fn(card)
    embed_ms = round((time.perf_counter() - began) * 1000, 1)
    extra = {"sims": galleries.sims(vector, sims_for)} if sims_for is not None else {}
    if names is not None:
        # 12 Dec 2026 (R7c live part 3): one embedding, several games' indexes (the shadow's game vote).
        by_index = {}
        for name in dict.fromkeys(names):
            one_status, one = galleries.nearest(name, vector, k)
            by_index[name] = {"status": one_status, **one}
        return 200, {"by_index": by_index, "embed_ms": embed_ms, **extra}
    status, payload = galleries.nearest(str(body.get("index") or ""), vector, k)
    return status, {**payload, "embed_ms": embed_ms, **extra}


SIMS_MAX = 400          # the R7c shadow's text and union candidates (at most 80 union rows, 3 numbers, 60 names)


def live_busy(lanes) -> bool:
    """A live read (scan, pre-read, pick or late) is running: the nearest lane then stands aside."""
    return any(lanes.slots[name]._value < LANES[name][0] for name in LIVE_LANES if name in lanes.slots)


def lane_of(body: Any) -> str:
    lane = body.get("lane") if isinstance(body, dict) else None
    return lane if lane in ("scan", "pre_read", "late", "shadow") else "scan"


class Lanes:
    """A fixed number of slots per lane; a read that cannot start within the lane's wait is refused."""

    def __init__(self, lanes: dict[str, tuple[int, float]] = LANES):
        import asyncio  # noqa: PLC0415
        self.slots = {name: asyncio.Semaphore(count) for name, (count, _) in lanes.items()}
        self.waits = {name: wait for name, (_, wait) in lanes.items()}

    async def run(self, lane: str, fn, *args, gone=None):
        """(status, payload): fn's answer in a worker thread, or 503 BUSY when no slot came free in time.

        ``gone`` (8 Dec 2026): an async check that the caller has hung up (the API cancels a free read when
        the paid answer is shown first). Checked once a slot is free and before the work starts: a read
        nobody waits for is abandoned (499) instead of run. A read already running cannot be stopped (ONNX
        Runtime gives no way to interrupt RapidOCR's run), so the late lane's one slot is the bound."""
        import asyncio  # noqa: PLC0415
        slot = self.slots[lane]
        counts = _stats["by_lane"].setdefault(lane, dict(LANE_COUNTS))
        began = time.perf_counter()
        try:
            await asyncio.wait_for(slot.acquire(), self.waits[lane])
        except asyncio.TimeoutError:
            _stats["busy_refusals"] += 1
            counts["busy"] += 1
            return 503, {"error": "BUSY", "lane": lane}
        # 7 Dec 2026 (live-speed check diagnosis): queue wait and work time, apart, per request and per lane.
        waited = (time.perf_counter() - began) * 1000
        try:
            hung_up = bool(gone is not None and await gone())
        except Exception:  # noqa: BLE001 - when unsure, do the work
            hung_up = False
        if hung_up:
            slot.release()
            _stats["abandoned"] = _stats.get("abandoned", 0) + 1
            counts["abandoned"] = counts.get("abandoned", 0) + 1
            return 499, {"error": "CLIENT_GONE", "lane": lane}
        _stats["in_flight"] += 1
        started = time.perf_counter()
        try:
            status, payload = await asyncio.to_thread(fn, *args)
        finally:
            worked = (time.perf_counter() - started) * 1000
            _stats["in_flight"] -= 1
            counts["done"] += 1
            counts["wait_ms_total"] = round(counts["wait_ms_total"] + waited, 1)
            counts["wait_ms_max"] = round(max(counts["wait_ms_max"], waited), 1)
            counts["work_ms_total"] = round(counts["work_ms_total"] + worked, 1)
            counts["work_ms_max"] = round(max(counts["work_ms_max"], worked), 1)
            slot.release()
        if isinstance(payload, dict):
            payload = {**payload, "lane": lane, "lane_wait_ms": round(waited, 1), "lane_work_ms": round(worked, 1)}
        return status, payload


def stats() -> dict[str, Any]:
    """The process's own figures for the live-speed check (no request data)."""
    rss_mb = peak = None
    try:
        rss_mb = int(open("/proc/self/statm", encoding="ascii").read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError, AttributeError):
        pass
    try:
        import resource  # noqa: PLC0415  (Linux; absent on Windows)
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024      # kilobytes on Linux
    except ImportError:
        pass
    return {"cpu_s": round(time.process_time(), 3), "wall_s": round(time.monotonic(), 3),
            "rss_mb": round(rss_mb, 1) if rss_mb is not None else None, "rss_peak_mb": round(peak, 1) if peak is not None else None,
            "in_flight": _stats["in_flight"], "busy_refusals": _stats["busy_refusals"], "abandoned": _stats.get("abandoned", 0),
            "by_lane": _stats["by_lane"], "cpus": CPUS, "threads": THREADS,
            "lanes": {name: list(value) for name, value in LANES.items()},
            "deployment": os.environ.get("RAILWAY_DEPLOYMENT_ID"),
            "cpu_stat": cpu_facts().get("cpu_stat"),                     # cgroup throttling (nr_throttled...)
            "thread_settings": thread_settings(), "lower_upscale": LOWER_UPSCALE}


def build_app():
    api = FastAPI(title="ocr-reader (internal)", docs_url=None, redoc_url=None, openapi_url=None)
    lanes = Lanes()

    @api.on_event("startup")
    async def _load() -> None:
        engine()
        trained_strip.load()     # 19 Dec 2026: only when OCR_TRAINED_STRIP_MODEL and _SHA256 are set; never fails start
        restore_saved_indexes()

    @api.exception_handler(RequestValidationError)
    async def _rejected(_request, exc: RequestValidationError):
        # Field locations only: never values, never image data.
        fields = ",".join(".".join(str(p) for p in (e.get("loc") or [])) for e in exc.errors()[:5])
        log.warning("OCR_READ_REJECTED fields=%s", fields or "-")
        return JSONResponse({"error": "BAD_REQUEST", "fields": fields}, status_code=422)

    @api.get("/healthz")
    async def health():
        # 200 whenever the engine is loaded, whatever the key; the key state is in the body.
        loaded = engine() is not None
        body = {"ok": loaded, "key_configured": key_usable(os.environ.get("OCR_READER_SECRET")),
                "deployment": os.environ.get("RAILWAY_DEPLOYMENT_ID")}
        if os.environ.get("OCR_TRAINED_STRIP_MODEL", "").strip():
            body["trained_strip"] = trained_strip.status()   # 19 Dec 2026: only when configured; no data, no path
        return JSONResponse(body,
                            status_code=200 if loaded else 503)

    @api.post("/v1/timing")
    async def read_timing(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        """Diagnostic: time one photo's reads at several thread counts (key needed; one at a time)."""
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        try:
            body = json.loads(await request.body() or b"{}")
            image = decode(str(body.get("image_b64") or ""))
            threads = [int(t) for t in (body.get("threads") or [1, 2, 4, 0])][:5]
        except (ValueError, TypeError):
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        import asyncio  # noqa: PLC0415
        if _timing["busy"]:
            return JSONResponse({"error": "BUSY"}, status_code=409)
        _timing["busy"] = True
        try:
            return JSONResponse(await asyncio.to_thread(timing_probe, image, threads))
        finally:
            _timing["busy"] = False

    @api.get("/v1/stats")
    async def read_stats(x_ocr_reader_key: str | None = Header(default=None)):
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        return JSONResponse(stats())

    @api.post("/v1/read")
    async def read(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        raw = await request.body()
        if len(raw) > MAX_IMAGE_BYTES * 2:
            return JSONResponse({"error": "IMAGE_SIZE"}, status_code=413)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        if lane_of(body) == "shadow" and live_busy(lanes):
            return JSONResponse({"error": "BUSY_LIVE", "lane": "shadow"}, status_code=503)
        status, payload = await lanes.run(lane_of(body), handle_read, body, x_ocr_reader_key,
                                          os.environ.get("OCR_READER_SECRET"), gone=request.is_disconnected)
        return JSONResponse(payload, status_code=status)

    @api.post("/v1/pick")
    async def pick(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        raw = await request.body()
        if len(raw) > MAX_IMAGE_BYTES * 2:
            return JSONResponse({"error": "IMAGE_SIZE"}, status_code=413)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        status, payload = await lanes.run("pick", handle_pick, body, x_ocr_reader_key,
                                          os.environ.get("OCR_READER_SECRET"))
        return JSONResponse(payload, status_code=status)

    @api.post("/v1/features/build")
    async def features_build(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        """Fill the feature store for up to 500 reference picture URLs, in the background, one at a time,
        only while no scan read is in flight. One build at a time."""
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        urls = body.get("urls") if isinstance(body, dict) else None
        if not isinstance(urls, list) or not 0 < len(urls) <= 500 or not all(
                isinstance(u, str) and u.startswith("https://") for u in urls):
            return JSONResponse({"error": "BAD_URLS"}, status_code=400)
        import feature_cache  # noqa: PLC0415
        if feature_cache.store() is None:
            return JSONResponse({"error": "FEATURE_CACHE_OFF"}, status_code=409)
        if _build.get("thread") is not None and _build["thread"].is_alive():
            return JSONResponse({"error": "BUSY", "build": _build_status()}, status_code=409)
        import threading  # noqa: PLC0415
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import picture_pick  # noqa: PLC0415

        def work():
            began = time.perf_counter()
            _build.update(state="RUNNING", urls=len(urls), result=None)
            try:
                # Reads in flight in any lane (scan, pre-read, pick): a bulk build never slows a scan.
                result = picture_pick.build_features(urls, busy=lambda: _stats["in_flight"] > 0)
                _build.update(state="DONE", result=result, seconds=round(time.perf_counter() - began, 1))
            except Exception as exc:  # noqa: BLE001
                _build.update(state="FAILED", result={"error": type(exc).__name__})
        _build["thread"] = threading.Thread(target=work, name="feature-build", daemon=True)
        _build["thread"].start()
        return JSONResponse({"accepted": len(urls)}, status_code=202)

    galleries: dict[str, Any] = {"value": None}

    def gallery_store():
        if galleries["value"] is None:
            import feature_cache  # noqa: PLC0415
            import nearest  # noqa: PLC0415
            cache = feature_cache.store()
            if cache is None:
                return None
            galleries["value"] = nearest.Galleries(nearest.store_loader(cache), busy=lambda: live_busy(lanes),
                                                   save_dir=nearest.saved_dir())
        return galleries["value"]

    def restore_saved_indexes() -> None:
        """12 Dec 2026 (R7c live, part 1): the games a caller asked to keep are rebuilt after a restart, in the
        background, pausing while live reads run. Nothing saved (the default): nothing happens. Never raises."""
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            store = gallery_store()
            if store is None:
                return
            status, payload = store.restore()
            if payload.get("queued") or payload.get("error"):
                log.warning("NEAREST_INDEXES_RESTORE status=%s queued=%s error=%s", status,
                            ",".join(payload.get("queued") or []) or "-", payload.get("error") or "-")
        except Exception as exc:  # noqa: BLE001 - reads never depend on the indexes
            log.warning("NEAREST_INDEXES_RESTORE_FAILED type=%s", type(exc).__name__)

    api.state.restore_saved_indexes = restore_saved_indexes

    @api.post("/v1/features/index")
    async def features_index(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        """Build one game's nearest-picture index from the URLs given (in the background; read-only)."""
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import nearest  # noqa: PLC0415
        urls = nearest.valid_urls(body.get("urls") if isinstance(body, dict) else None)
        if urls is None:
            return JSONResponse({"error": "BAD_URLS"}, status_code=400)
        store = gallery_store()
        if store is None:
            return JSONResponse({"error": "FEATURE_CACHE_OFF"}, status_code=409)
        status, payload = store.start(str(body.get("name") or ""), urls)
        return JSONResponse(payload, status_code=status)

    @api.post("/v1/features/indexes")
    async def features_indexes(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        """Several games' indexes, built one after another in the background (12 Dec 2026, R7c live part 1).
        "persist": true keeps each game's picture list so the reader rebuilds it after a restart."""
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import nearest  # noqa: PLC0415
        items = nearest.valid_batch(body)
        if items is None:
            return JSONResponse({"error": "BAD_INDEXES"}, status_code=400)
        store = gallery_store()
        if store is None:
            return JSONResponse({"error": "FEATURE_CACHE_OFF"}, status_code=409)
        status, payload = store.start_many(items, persist=bool(body.get("persist")))
        return JSONResponse(payload, status_code=status)

    @api.get("/v1/features/index")
    async def features_index_status(x_ocr_reader_key: str | None = Header(default=None)):
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        store = gallery_store()
        return JSONResponse({"enabled": store is not None, "indexes": store.status() if store else {}})

    @api.post("/v1/features/nearest")
    async def features_nearest(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        raw = await request.body()
        if len(raw) > MAX_IMAGE_BYTES * 2:
            return JSONResponse({"error": "IMAGE_SIZE"}, status_code=413)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        if live_busy(lanes):
            return JSONResponse({"error": "BUSY_LIVE", "lane": "nearest"}, status_code=503)
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        status, payload = await lanes.run("nearest", handle_nearest, body, x_ocr_reader_key,
                                          os.environ.get("OCR_READER_SECRET"), gallery_store())
        return JSONResponse(payload, status_code=status)

    @api.get("/v1/features/status")
    async def features_status(x_ocr_reader_key: str | None = Header(default=None)):
        if not key_ok(x_ocr_reader_key, os.environ.get("OCR_READER_SECRET")):
            return JSONResponse({"error": "UNAUTHORISED"}, status_code=401)
        import feature_cache  # noqa: PLC0415
        cache = feature_cache.store()
        return JSONResponse({"enabled": cache is not None, "store": cache.stats() if cache else None,
                             "build": _build_status(), "reads_in_flight": _stats["in_flight"]})

    return api


_build: dict[str, Any] = {"state": "IDLE"}


def _build_status() -> dict[str, Any]:
    return {k: v for k, v in _build.items() if k != "thread"}


def self_test() -> dict[str, Any]:
    """No network: a guide-shaped photo with a printed number is read through the strip cut."""
    from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    photo = Image.new("RGB", (500, 700), (255, 255, 255))
    ImageDraw.Draw(photo).text((260, 600), "OP05-119", fill=(0, 0, 0), font=ImageFont.load_default(size=36))
    buffer = io.BytesIO()
    photo.save(buffer, format="JPEG", quality=92)
    body = {"image_b64": base64.b64encode(buffer.getvalue()).decode(), "cuts": [{"name": "strip", "fill": 1.0}]}
    key = "self-test-" + "k" * 40
    status, payload = handle_read(body, key, key)
    refused, _ = handle_read(body, "wrong", key)
    unset, _ = handle_read(body, key, None)
    template, _ = handle_read(body, "${{secret(48)}}", "${{secret(48)}}")
    text = " ".join((payload.get("reads") or {}).get("strip@1.0", {}).get("lines", []))
    # The digits must be read; O/0 in the prefix is the API's game-pattern job.
    ok = status == 200 and "0P05-119" in text.upper().replace("O", "0")
    picked = pick_self_test(key)
    ok = ok and picked.get("ok", False)
    # Section D: every strip variant cuts and reads (the contrast one needs OpenCV in the image).
    variants = {name: bool(read_image_scored(cut(photo, name, 1.0))[0] is not None) for name in STRIP_VARIANTS}
    ok = ok and all(variants.values())
    return {"mode": "SELF_TEST", "ok": bool(ok and refused == 401 and unset == 401 and template == 401),
            "pick": picked, "variants": variants,
            "status": status, "refused_template_key": template,
            "text": text, "refused_wrong_key": refused, "refused_no_key": unset}


def pick_self_test(key: str) -> dict[str, Any]:
    """No network: the pinned model loads, and a card is closer to its own picture than to another."""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import picture_pick  # noqa: PLC0415
    if picture_pick.embedder() is None:
        return {"ok": False, "error": "PICTURE_MODEL_UNAVAILABLE"}
    rng = np.random.default_rng(11)
    def card(seed_colour):
        image = Image.new("RGB", (630, 880), seed_colour)
        draw = ImageDraw.Draw(image)
        for _ in range(30):
            x, y = (int(v) for v in rng.integers(0, 560, 2))
            draw.ellipse([x, y, x + 70, y + 70], fill=tuple(int(c) for c in rng.integers(0, 255, 3)))
        return image
    own, other = card((240, 200, 40)), card((30, 60, 200))
    blobs = {}
    for name, image in (("https://ref.test/own.png", own), ("https://ref.test/other.png", other)):
        buffer = io.BytesIO(); image.save(buffer, "PNG"); blobs[name] = buffer.getvalue()
    photo = Image.new("RGB", (700, 1000), (90, 90, 90)); photo.paste(own.resize((602, 841)), (49, 79))
    buffer = io.BytesIO(); photo.save(buffer, "JPEG", quality=90)
    body = {"image_b64": base64.b64encode(buffer.getvalue()).decode(), "fill": 0.86,
            "reference_urls": list(blobs)}
    status, payload = handle_pick(body, key, key, pick_fn=lambda image, urls: picture_pick.pick(
        image, urls, fetch_fn=blobs.get))
    scores = {s["index"]: s for s in payload.get("scores") or []}
    ok = status == 200 and scores.get(0, {}).get("whole", 0) > scores.get(1, {}).get("whole", 1)
    return {"ok": bool(ok), "status": status, "scores": payload.get("scores"), "ms": payload.get("ms")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Internal free OCR reader")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    if args.self_test:
        report = self_test()
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 1
    import uvicorn  # noqa: PLC0415
    port = int(os.environ.get("PORT", "8080"))
    # 5 Dec 2026: bound to "::", asyncio sets IPV6_V6ONLY, so Railway's IPv4 health check was
    # refused while private networking (IPv6) would have worked. One dual-stack socket serves both.
    config = uvicorn.Config(build_app(), log_level="info", access_log=True)
    uvicorn.Server(config).run(sockets=[dual_stack_socket(port)])
    return 0


def dual_stack_socket(port: int):
    """A listening socket on every IPv6 and IPv4 address (IPV6_V6ONLY off); IPv4 only if IPv6 is absent."""
    import socket  # noqa: PLC0415
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("::", port))
    except OSError:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


if __name__ == "__main__":
    sys.exit(main())
