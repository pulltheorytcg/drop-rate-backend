"""The picture as second signal (Plan 25 recall step 2, 6 Dec 2026), inside the internal reader service.

Once the free reader has a valid number, the API sends the photo and the reference pictures of the
cards carrying that number (usually 1 to 6). This compares the photo's card with each by DINOv2
ViT-S/14 (the same pinned ONNX model as the picture benchmark), on the whole card and on the art
region (the part that differs between versions), and returns the similarities. The API decides.

Reference pictures are fetched here: https only, a size cap and a time limit each, at most
MAX_REFERENCES. Nothing is stored.
"""
from __future__ import annotations

import hashlib
import io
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
# ORB feature matching as the second check (7 Dec 2026 replay: "distinct + ORB" was the only rule with
# no wrong accepts on the held-out scans). Same settings as the picture benchmark.
ORB_FEATURES = 1500
ORB_LONG_EDGE = 800
ORB_RATIO = 0.8

_session: dict[str, Any] = {}


def _cpu_limit() -> int:
    """The container's CPU limit (cgroup v2), else OCR_THREADS, else 1: never the host's core count."""
    try:
        return max(1, int(os.environ.get("OCR_THREADS", "") or 0)) if os.environ.get("OCR_THREADS") else _cgroup_cpus()
    except ValueError:
        return _cgroup_cpus()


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
                # 7 Dec 2026: the container's CPU limit, not the host's cores (os.cpu_count on Railway).
                options.intra_op_num_threads = max(1, min(4, _cpu_limit()))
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


def fetch(url: str, opener=urllib.request.urlopen) -> bytes | None:
    if not str(url).startswith("https://"):
        return None
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with opener(request, timeout=FETCH_TIMEOUT_S) as response:
            data = response.read(MAX_REFERENCE_BYTES + 1)
        return data if 0 < len(data) <= MAX_REFERENCE_BYTES else None
    except Exception:  # noqa: BLE001 - a missing picture is just left out
        return None


def pick(card, urls: list[str], *, model=None, embed_fn=embed, fetch_fn=fetch,
         orb_fn=None) -> dict[str, Any]:
    """Similarities of the photo's card to each reference picture: whole card and art region."""
    from PIL import Image  # noqa: PLC0415
    began = time.perf_counter()
    urls = [str(u) for u in urls[:MAX_REFERENCES]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        blobs = list(pool.map(fetch_fn, urls))
    fetched_ms = round((time.perf_counter() - began) * 1000, 1)
    # 7 Dec 2026 (Fable): where the picture time goes, for the live-speed check: downloads, the picture
    # model (DINOv2 embeddings) and ORB feature matching, each in ms.
    spent = {"embed": 0.0, "orb": 0.0}
    mark = time.perf_counter()
    whole_vec, art_vec = embed_fn(card, model), embed_fn(art_crop(card), model)
    spent["embed"] += time.perf_counter() - mark
    if orb_fn is None:
        photo_orb = orb_prepare(card)
        orb_fn = lambda picture: orb_inliers(orb_prepare(picture), photo_orb)  # noqa: E731
    scores = []
    for index, (url, blob) in enumerate(zip(urls, blobs)):
        if blob is None:
            scores.append({"index": index, "error": "NOT_FETCHED"})
            continue
        try:
            with Image.open(io.BytesIO(blob)) as raw:
                picture = raw.convert("RGB")
            mark = time.perf_counter()
            whole, art = float(embed_fn(picture, model) @ whole_vec), float(embed_fn(art_crop(picture), model) @ art_vec)
            spent["embed"] += time.perf_counter() - mark
            mark = time.perf_counter()
            orb = int(orb_fn(picture))
            spent["orb"] += time.perf_counter() - mark
            scores.append({"index": index, "whole": round(whole, 4), "art": round(art, 4), "orb": orb})
        except Exception:  # noqa: BLE001
            scores.append({"index": index, "error": "BAD_PICTURE"})
    return {"scores": scores, "ms_fetch": fetched_ms, "ms_embed": round(spent["embed"] * 1000, 1),
            "ms_orb": round(spent["orb"] * 1000, 1), "ms": round((time.perf_counter() - began) * 1000, 1)}
