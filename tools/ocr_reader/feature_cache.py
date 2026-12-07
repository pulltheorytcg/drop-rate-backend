"""Reference picture features kept on the reader's volume, so a picture pick downloads nothing (7 Dec 2026).

Fable's condition for ever switching the paid reader off: whole free read p95 <= 3 s at a seller's pace.
The live-speed check showed the picture step's time is mostly downloading reference pictures. So each
library picture's features are computed once and kept on the reader's volume:

    <OCR_FEATURE_DIR>/<sha1(url)[:2]>/<sha1(url)>.npz
        whole, art   DINOv2 ViT-S/14 vectors (float16, normalised), exactly what picture_pick.embed gives
        pts          ORB keypoint positions (float32, N x 2), at the replay-validated settings (1500 features)
        desc         ORB descriptors (uint8, N x 32)

One file per picture (about 55 KB; about 3.7 GB for the 68k library pictures) on a ~5 GB volume mounted
at /data. Recently used entries also stay in memory (an LRU of MEMORY_ENTRIES).

Switched by OCR_FEATURE_CACHE=on (default off: everything is as before). With it on, a picture that is
not in the store is downloaded as before, logged as PICK_CACHE_MISS, and stored (so the store tops itself
up); POST /v1/features/build fills it in bulk from a list of URLs, one picture at a time, and only while
no scan read is in flight. A volume means the reader runs as ONE replica (it already does: its lanes and
counters are per process).
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

log = logging.getLogger("ocr_reader.features")

MEMORY_ENTRIES = 4000            # about 220 MB at most in memory; the rest is read from the volume (~1 ms)
FORMAT = 1


class Point(NamedTuple):
    """What picture_pick.orb_inliers reads from a keypoint: its position."""
    pt: tuple[float, float]


def enabled(environ: dict[str, str] | None = None) -> bool:
    environ = os.environ if environ is None else environ
    return str(environ.get("OCR_FEATURE_CACHE", "")).strip().lower() in {"1", "on", "true", "yes"}


def directory(environ: dict[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    return Path(environ.get("OCR_FEATURE_DIR", "/data/features"))


def key(url: str) -> str:
    return hashlib.sha1(str(url).encode("utf-8")).hexdigest()


class FeatureStore:
    def __init__(self, root: Path, memory_entries: int = MEMORY_ENTRIES):
        self.root = Path(root)
        self.memory: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.memory_entries = memory_entries
        self.lock = threading.Lock()
        self.counts = {"hits": 0, "misses": 0, "stored": 0, "errors": 0}

    def path(self, url: str) -> Path:
        name = key(url)
        return self.root / name[:2] / f"{name}.npz"

    def has(self, url: str) -> bool:
        return key(url) in self.memory or self.path(url).exists()

    def get(self, url: str) -> dict[str, Any] | None:
        """The stored features, or None (a miss)."""
        name = key(url)
        with self.lock:
            if name in self.memory:
                self.memory.move_to_end(name)
                self.counts["hits"] += 1
                return self.memory[name]
        path = self.path(url)
        try:
            with np.load(path) as data:
                if int(data["format"]) != FORMAT:
                    raise ValueError("FORMAT")
                entry = {"whole": data["whole"].astype(np.float32), "art": data["art"].astype(np.float32),
                         "pts": data["pts"], "desc": data["desc"] if data["desc"].size else None}
        except FileNotFoundError:
            with self.lock:
                self.counts["misses"] += 1
            return None
        except Exception:  # noqa: BLE001 - a bad file is a miss, and is rebuilt
            with self.lock:
                self.counts["errors"] += 1
            return None
        self._remember(name, entry)
        with self.lock:
            self.counts["hits"] += 1
        return entry

    def put(self, url: str, whole: np.ndarray, art: np.ndarray, keypoints: Any, descriptors: Any) -> None:
        """Store one picture's features (atomic: written to a temporary file, then renamed)."""
        pts = np.float32([kp.pt for kp in (keypoints or [])]).reshape(-1, 2)
        desc = descriptors if descriptors is not None else np.zeros((0, 32), np.uint8)
        path = self.path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        buffer = io.BytesIO()
        np.savez_compressed(buffer, format=np.int16(FORMAT), whole=np.asarray(whole, np.float16),
                            art=np.asarray(art, np.float16), pts=pts, desc=np.asarray(desc, np.uint8))
        temporary = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_bytes(buffer.getvalue())
        os.replace(temporary, path)
        self._remember(key(url), {"whole": np.asarray(whole, np.float32), "art": np.asarray(art, np.float32),
                                  "pts": pts, "desc": descriptors})
        with self.lock:
            self.counts["stored"] += 1

    def _remember(self, name: str, entry: dict[str, Any]) -> None:
        with self.lock:
            self.memory[name] = entry
            self.memory.move_to_end(name)
            while len(self.memory) > self.memory_entries:
                self.memory.popitem(last=False)

    def stats(self) -> dict[str, Any]:
        with self.lock:
            return {**self.counts, "in_memory": len(self.memory), "root": str(self.root)}


_store: dict[str, FeatureStore | None] = {}


def store() -> FeatureStore | None:
    """The process's store when OCR_FEATURE_CACHE is on (None when off or the directory is unusable)."""
    if "store" not in _store:
        _store["store"] = None
        if enabled():
            try:
                root = directory()
                root.mkdir(parents=True, exist_ok=True)
                _store["store"] = FeatureStore(root)
            except OSError as exc:
                log.warning("PICK_CACHE_UNAVAILABLE type=%s", type(exc).__name__)
    return _store["store"]


def orb_reference(entry: dict[str, Any]) -> tuple[list[Point], Any]:
    """The stored ORB features in the shape picture_pick.orb_inliers takes for a reference picture."""
    return [Point((float(x), float(y))) for x, y in entry["pts"]], entry["desc"]
