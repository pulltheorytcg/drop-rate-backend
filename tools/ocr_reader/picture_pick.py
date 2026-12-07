"""The picture as second signal (Plan 25 recall step 2, 6 Dec 2026), inside the internal reader service.

Once the free reader has a valid number, the API sends the photo and the reference pictures of the
cards carrying that number (usually 1 to 6). This compares the photo's card with each by DINOv2
ViT-S/14 (the same pinned ONNX model as the picture benchmark), on the whole card and on the art
region (the part that differs between versions), and returns the similarities. The API decides.

Reference pictures are fetched here: https only, a size cap and a time limit each, at most
MAX_REFERENCES. With OCR_FEATURE_CACHE on, reference features come from the reader's volume
(feature_cache.py) and only missing pictures are fetched.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

MODEL_PATH = Path(os.environ.get("OCR_PICTURE_MODEL", "/opt/models/dinov2-small.onnx"))
MODEL_SHA256 = "f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a"
EMBED_SIZE = 224
IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], np.float32)
ART_BOX = (0.08, 0.10, 0.92, 0.55)       # below the name, above the rules text (as the benchmark)
MAX_REFERENCES = 12
MAX_REFERENCE_BYTES = 6 * 1024 * 1024
FETCH_TIMEOUT_S = 6.0
USER_AGENT = "DropRate-reader/1.0 (internal)"
# Picture-cache fill, 7 Dec 2026: en.onepiece-cardgame.com answers in ~1 s and sends 70-240 KB/s, so a
# 2.8 MB card took 11.5 s and timed out at 6 s (never stored), and one download at a time made 0.4
# pictures a second. The bulk build (never a scan) downloads a few at once, waits longer, retries once;
# pictures are still embedded one at a time.
def _build_fetches(default: int = 3) -> int:
    """OCR_FEATURE_BUILD_FETCHES, 1-6; a malformed value logs a warning and keeps 3 (7 Dec 2026: a typo
    never stops the reader starting)."""
    raw = os.environ.get("OCR_FEATURE_BUILD_FETCHES", "").strip()
    if not raw:
        return default
    if raw.isdigit():
        return max(1, min(6, int(raw)))
    logging.getLogger("ocr_reader.picture").warning("SETTING_INVALID_FALLBACK name=OCR_FEATURE_BUILD_FETCHES fallback=%s", default)
    return default


BUILD_FETCHES = _build_fetches()
BUILD_FETCH_TIMEOUT_S = 20.0
BUILD_RETRY_PAUSE_S = 1.0
TRIM_EVERY = 200                  # hand freed heap back to the system every so many pictures (Linux)
# ORB feature matching as the second check (7 Dec 2026 replay: "distinct + ORB" was the only rule with
# no wrong accepts on the held-out scans). Same settings as the picture benchmark.
ORB_FEATURES = 1500
ORB_LONG_EDGE = 800
ORB_RATIO = 0.8

log = logging.getLogger("ocr_reader.picture")
_session: dict[str, Any] = {}


def _cpu_limit() -> int:
    """The container's CPU limit (cgroup v2), else OCR_THREADS, else 1: never the host's core count."""
    try:
        return max(1, int(os.environ.get("OCR_THREADS", "") or 0)) if os.environ.get("OCR_THREADS") else _cgroup_cpus()
    except ValueError:
        return _cgroup_cpus()


def _pick_threads() -> int:
    try:
        return max(1, min(16, int(os.environ.get("OCR_PICK_THREADS", "") or 2)))
    except ValueError:
        return 2


def _cgroup_cpus() -> int:
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max", encoding="ascii").read().split()[:2]
        return max(1, int(int(quota) / int(period))) if quota != "max" else max(1, min(4, os.cpu_count() or 1))
    except (OSError, ValueError):
        return 1


def embedder():
    """The pinned model, loaded once (None when it is missing or not the pinned file)."""
    if "model" not in _session:
        _session["model"] = None
        try:
            if MODEL_PATH.exists() and hashlib.sha256(MODEL_PATH.read_bytes()).hexdigest() == MODEL_SHA256:
                import onnxruntime as ort  # noqa: PLC0415
                options = ort.SessionOptions()
                # 7 Dec 2026: an explicit count, never the host's 48 cores (CFS throttling); it runs beside
                # the OCR sessions, so 2 by default (OCR_PICK_THREADS), never more than the CPU limit.
                options.intra_op_num_threads = max(1, min(_pick_threads(), _cpu_limit()))
                options.inter_op_num_threads = 1
                session = ort.InferenceSession(str(MODEL_PATH), options, providers=["CPUExecutionProvider"])
                _session["model"] = (session, session.get_inputs()[0].name)
        except Exception:  # noqa: BLE001 - no picture signal; reading still works
            _session["model"] = None
    return _session["model"]


def embed(image, model=None) -> np.ndarray:
    session, name = model or embedder()
    rgb = image.convert("RGB").resize((EMBED_SIZE, EMBED_SIZE))
    array = (np.asarray(rgb, np.float32) / 255.0 - IMAGENET_MEAN) / IMAGENET_STD
    out = session.run(None, {name: array.transpose(2, 0, 1)[None].astype(np.float32)})[0]
    vector = (out[0, 0] if out.ndim == 3 else out[0]).astype(np.float32)
    return vector / (np.linalg.norm(vector) or 1.0)


def art_crop(image):
    width, height = image.size
    left, top, right, bottom = ART_BOX
    return image.crop((round(width * left), round(height * top), round(width * right), round(height * bottom)))


def orb_prepare(image):
    import cv2  # noqa: PLC0415 - the reader image has OpenCV (headless)
    grey = np.asarray(image.convert("L"))
    scale = ORB_LONG_EDGE / max(grey.shape)
    if scale < 1:
        grey = cv2.resize(grey, (round(grey.shape[1] * scale), round(grey.shape[0] * scale)),
                          interpolation=cv2.INTER_AREA)
    keypoints, descriptors = cv2.ORB_create(ORB_FEATURES).detectAndCompute(grey, None)
    return keypoints, descriptors


def orb_inliers(reference, photo) -> int:
    """Inliers of the RANSAC homography mapping the reference picture onto the photo (0 when none)."""
    import cv2  # noqa: PLC0415
    ref_kp, ref_desc = reference
    photo_kp, photo_desc = photo
    if ref_desc is None or photo_desc is None or len(ref_kp) < 8 or len(photo_kp) < 8:
        return 0
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(ref_desc, photo_desc, k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < ORB_RATIO * p[1].distance]
    if len(good) < 8:
        return 0
    src = np.float32([ref_kp[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([photo_kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    _, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    return int(mask.sum()) if mask is not None else 0


def fetch(url: str, opener=urllib.request.urlopen, timeout: float = FETCH_TIMEOUT_S) -> bytes | None:
    if not str(url).startswith("https://"):
        return None
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with opener(request, timeout=timeout) as response:
            data = response.read(MAX_REFERENCE_BYTES + 1)
        return data if 0 < len(data) <= MAX_REFERENCE_BYTES else None
    except Exception:  # noqa: BLE001 - a missing picture is just left out
        return None


def reference_features(picture, model=None, embed_fn=embed) -> tuple[np.ndarray, np.ndarray, Any, Any]:
    """One reference picture's features: whole and art vectors, ORB keypoints and descriptors."""
    keypoints, descriptors = orb_prepare(picture)
    return embed_fn(picture, model), embed_fn(art_crop(picture), model), keypoints, descriptors


def pick(card, urls: list[str], *, model=None, embed_fn=embed, fetch_fn=fetch,
         orb_fn=None, cache=None) -> dict[str, Any]:
    """Similarities of the photo's card to each reference picture: whole card and art region.

    7 Dec 2026 (feature cache): with OCR_FEATURE_CACHE on, a reference whose features are on the volume
    is not downloaded at all; one that is not is downloaded as before (PICK_CACHE_MISS) and stored."""
    from PIL import Image  # noqa: PLC0415
    import feature_cache  # noqa: PLC0415 - same folder
    began = time.perf_counter()
    urls = [str(u) for u in urls[:MAX_REFERENCES]]
    store = cache if cache is not None else feature_cache.store()
    entries = [store.get(url) if store is not None else None for url in urls]
    missing = [index for index, entry in enumerate(entries) if entry is None]
    blobs: dict[int, bytes | None] = {}
    if missing:
        with ThreadPoolExecutor(max_workers=4) as pool:
            blobs = dict(zip(missing, pool.map(fetch_fn, [urls[index] for index in missing])))
    if store is not None and missing:
        log.warning("PICK_CACHE_MISS references=%s of=%s", len(missing), len(urls))
    fetched_ms = round((time.perf_counter() - began) * 1000, 1)
    # 7 Dec 2026 (Fable): where the picture time goes, for the live-speed check: downloads, the picture
    # model (DINOv2 embeddings) and ORB feature matching, each in ms.
    spent = {"embed": 0.0, "orb": 0.0}
    mark = time.perf_counter()
    whole_vec, art_vec = embed_fn(card, model), embed_fn(art_crop(card), model)
    spent["embed"] += time.perf_counter() - mark
    photo_orb: list = []

    def photo_features():
        if not photo_orb:
            photo_orb.append(orb_prepare(card))
        return photo_orb[0]
    scores = []
    for index, url in enumerate(urls):
        entry = entries[index]
        try:
            if entry is not None:
                whole, art = float(entry["whole"] @ whole_vec), float(entry["art"] @ art_vec)
                mark = time.perf_counter()
                orb = int(orb_inliers(feature_cache.orb_reference(entry), photo_features()))
                spent["orb"] += time.perf_counter() - mark
                scores.append({"index": index, "whole": round(whole, 4), "art": round(art, 4), "orb": orb, "cached": True})
                continue
            blob = blobs.get(index)
            if blob is None:
                scores.append({"index": index, "error": "NOT_FETCHED"})
                continue
            with Image.open(io.BytesIO(blob)) as raw:
                picture = raw.convert("RGB")
            mark = time.perf_counter()
            if store is not None and orb_fn is None:
                ref_whole, ref_art, keypoints, descriptors = reference_features(picture, model, embed_fn)
                spent["embed"] += time.perf_counter() - mark
                mark = time.perf_counter()
                orb = int(orb_inliers((keypoints, descriptors), photo_features()))
                spent["orb"] += time.perf_counter() - mark
                try:
                    store.put(url, ref_whole, ref_art, keypoints, descriptors)    # the store tops itself up
                except OSError as exc:
                    log.warning("PICK_CACHE_NOT_STORED type=%s", type(exc).__name__)
            else:
                ref_whole, ref_art = embed_fn(picture, model), embed_fn(art_crop(picture), model)
                spent["embed"] += time.perf_counter() - mark
                mark = time.perf_counter()
                orb = int(orb_fn(picture)) if orb_fn is not None else int(orb_inliers(orb_prepare(picture), photo_features()))
                spent["orb"] += time.perf_counter() - mark
            scores.append({"index": index, "whole": round(float(ref_whole @ whole_vec), 4),
                           "art": round(float(ref_art @ art_vec), 4), "orb": orb})
        except Exception:  # noqa: BLE001
            scores.append({"index": index, "error": "BAD_PICTURE"})
    return {"scores": scores, "ms_fetch": fetched_ms, "ms_embed": round(spent["embed"] * 1000, 1),
            "ms_orb": round(spent["orb"] * 1000, 1), "ms": round((time.perf_counter() - began) * 1000, 1),
            "cache_hits": len(urls) - len(missing) if store is not None else None,
            "cache_misses": len(missing) if store is not None else None}


def build_fetch(url: str, opener=urllib.request.urlopen, sleep=time.sleep) -> bytes | None:
    """A bulk-build download: the longer timeout, and one retry after a pause."""
    for attempt in range(2):
        data = fetch(url, opener, BUILD_FETCH_TIMEOUT_S)
        if data is not None or not str(url).startswith("https://"):
            return data
        if attempt == 0:
            sleep(BUILD_RETRY_PAUSE_S)
    return None


def trim_heap() -> bool:
    """glibc's malloc_trim: decoded multi-megabyte pictures leave freed heap the process keeps."""
    try:
        import ctypes  # noqa: PLC0415
        return bool(ctypes.CDLL("libc.so.6").malloc_trim(0))
    except Exception:  # noqa: BLE001 - not Linux/glibc: nothing to do
        return False


def build_features(urls: list[str], *, model=None, embed_fn=embed, fetch_fn=build_fetch, cache=None,
                   busy=lambda: False, pause_s: float = 0.5, fetches: int = BUILD_FETCHES,
                   trim=trim_heap) -> dict[str, int]:
    """Fill the store for these pictures, skipping those already stored: ``fetches`` downloads at a
    time, embedded one at a time; waits while ``busy()`` (a scan read is in flight), so building never
    slows a seller's scan."""
    from PIL import Image  # noqa: PLC0415
    import feature_cache  # noqa: PLC0415
    store = cache if cache is not None else feature_cache.store()
    out = {"stored": 0, "already": 0, "not_fetched": 0, "bad": 0}
    if store is None:
        return {**out, "off": 1}
    fetches = max(1, int(fetches))
    pending = list(urls)
    with ThreadPoolExecutor(max_workers=fetches) as pool:
        while pending:
            while busy():
                time.sleep(pause_s)
            if store.full():                          # 7 Dec 2026: stop cleanly at the disk limit
                out["stopped"] = "DISK_FULL"
                break
            batch, pending = pending[:fetches], pending[fetches:]
            todo = []
            for url in batch:
                if store.has(url):
                    out["already"] += 1
                else:
                    todo.append(url)
            for url, blob in zip(todo, pool.map(fetch_fn, todo)):
                if blob is None:
                    out["not_fetched"] += 1
                    continue
                while busy():
                    time.sleep(pause_s)
                try:
                    with Image.open(io.BytesIO(blob)) as raw:
                        picture = raw.convert("RGB")
                    store.put(url, *reference_features(picture, model, embed_fn))
                    out["stored"] += 1
                    if out["stored"] % TRIM_EVERY == 0:
                        trim()
                except feature_cache.StoreFull:
                    out["stopped"] = "DISK_FULL"
                    pending = []
                    break
                except Exception:  # noqa: BLE001
                    out["bad"] += 1
                del blob
    return out
