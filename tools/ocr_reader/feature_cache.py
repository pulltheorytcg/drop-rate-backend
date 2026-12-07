"""Reference picture features kept on the reader's volume, so a picture pick downloads nothing (7 Dec 2026).

Fable's condition for ever switching the paid reader off: whole free read p95 <= 3 s at a seller's pace.
The live-speed check showed the picture step's time is mostly downloading reference pictures. So each
library picture's features are computed once and kept on the reader's volume:

    <OCR_FEATURE_DIR>/<sha1(url)[:2]>/<sha1(url)>.npz
        whole, art   DINOv2 ViT-S/14 vectors (float16, normalised), exactly what picture_pick.embed gives
        pts          ORB keypoint positions (float16, N x 2; float32 in files written before 7 Dec 14:00), at
                     the replay-validated settings (1500 features). The pictures are at most 800 px on the long
                     edge (picture_pick.ORB_LONG_EDGE), where float16 is exact to 0.5 px, against RANSAC's 5 px.
        desc         ORB descriptors (uint8, N x 32)

One file per picture (about 55 KB; about 3.7 GB for the 68k library pictures) on the 5,000 MB volume
mounted at /data (Railway's plan maximum). Recently used entries also stay in memory (an LRU of MEMORY_ENTRIES).

What is stored: only features computed from the library's own reference pictures (the image URLs of
tcg.reference_cards that the API sends). A seller's photo is never stored: its features are computed in
memory for the one pick and dropped. No picture file is kept, only the numbers above.

Switched by OCR_FEATURE_CACHE=on (default off: everything is as before). An empty, missing, unmounted
or unwritable volume, or a damaged file, falls back to the download, never to an error. With it on, a picture that is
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

# 7 Dec 2026: the volume is 5,000 MB (Railway's plan maximum). The store stops writing at FULL_SHARE of
# it (OCR_FEATURE_MAX_SHARE): a bulk build stops cleanly (DISK_FULL), and a scan-time miss is still
# downloaded and scored, just not stored (PICK_CACHE_NOT_STORED). Nothing already stored is removed.
def _full_share(default: float = 0.90) -> float:
    """OCR_FEATURE_MAX_SHARE between 0.10 and 0.99; anything else (malformed, out of range) logs a
    warning and keeps 0.90, so a typo never stops the reader starting (7 Dec 2026)."""
    raw = os.environ.get("OCR_FEATURE_MAX_SHARE", "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if 0.10 <= value <= 0.99:
        return value
    logging.getLogger("ocr_reader").warning("SETTING_INVALID_FALLBACK name=OCR_FEATURE_MAX_SHARE fallback=%s", default)
    return default


FULL_SHARE = _full_share()
DISK_CHECK_S = 30.0


class StoreFull(OSError):
    """The volume is at FULL_SHARE: nothing more is written."""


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
        self.counts = {"hits": 0, "misses": 0, "stored": 0, "errors": 0, "not_stored_full": 0}
        self._disk: dict[str, Any] = {"at": 0.0, "usage": None}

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
                         "pts": data["pts"].astype(np.float32), "desc": data["desc"] if data["desc"].size else None}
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

    def disk(self, fresh: bool = False) -> dict[str, Any]:
        """The volume's bytes used / total (checked at most every DISK_CHECK_S seconds)."""
        import shutil  # noqa: PLC0415
        import time  # noqa: PLC0415
        now = time.monotonic()
        if fresh or self._disk["usage"] is None or now - self._disk["at"] > DISK_CHECK_S:
            try:
                usage = shutil.disk_usage(self.root)
                self._disk = {"at": now, "usage": {"used_bytes": usage.used, "total_bytes": usage.total,
                                                   "free_bytes": usage.free}}
            except OSError:
                self._disk = {"at": now, "usage": {"used_bytes": None, "total_bytes": None, "free_bytes": None}}
        usage = dict(self._disk["usage"])
        total = usage.get("total_bytes") or 0
        usage["used_share"] = round(usage["used_bytes"] / total, 3) if total and usage.get("used_bytes") is not None else None
        usage["full_at_share"] = FULL_SHARE
        return usage

    def full(self) -> bool:
        share = self.disk().get("used_share")
        return share is not None and share >= FULL_SHARE

    def put(self, url: str, whole: np.ndarray, art: np.ndarray, keypoints: Any, descriptors: Any) -> None:
        """Store one picture's features (atomic: written to a temporary file in the same directory, then
        renamed over the final name, so a reader sees the old file, no file, or the whole new one; never a
        part). Refused with StoreFull at FULL_SHARE of the volume."""
        if self.full():
            with self.lock:
                self.counts["not_stored_full"] += 1
            raise StoreFull(28, "feature store at its disk limit")
        pts = np.float32([kp.pt for kp in (keypoints or [])]).reshape(-1, 2)
        desc = descriptors if descriptors is not None else np.zeros((0, 32), np.uint8)
        path = self.path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        buffer = io.BytesIO()
        np.savez_compressed(buffer, format=np.int16(FORMAT), whole=np.asarray(whole, np.float16),
                            art=np.asarray(art, np.float16), pts=pts.astype(np.float16), desc=np.asarray(desc, np.uint8))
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
        disk = self.disk(fresh=True)
        with self.lock:
            return {**self.counts, "in_memory": len(self.memory), "root": str(self.root), "disk": disk,
                    "full": disk.get("used_share") is not None and disk["used_share"] >= FULL_SHARE}


_store: dict[str, FeatureStore | None] = {}


def usable_root(root: Path) -> Path | None:
    """The feature directory when its volume is there and writable, else None (then every pick
    downloads, exactly as without the cache). The volume's mount point (the directory's parent, /data)
    must already exist: it is never created, so an unmounted volume is never mistaken for one."""
    root = Path(root)
    if not root.parent.is_dir():
        log.warning("PICK_CACHE_UNAVAILABLE reason=no_volume path=%s", root.parent)
        return None
    try:
        root.mkdir(exist_ok=True)
        probe = root / f".write-check-{os.getpid()}"
        probe.write_bytes(b"ok")
        probe.unlink()
    except OSError as exc:
        log.warning("PICK_CACHE_UNAVAILABLE reason=not_writable type=%s", type(exc).__name__)
        return None
    return root


def store() -> FeatureStore | None:
    """The process's store when OCR_FEATURE_CACHE is on and its volume is usable (None otherwise)."""
    if "store" not in _store:
        _store["store"] = None
        if enabled():
            root = usable_root(directory())
            if root is not None:
                _store["store"] = FeatureStore(root)
    return _store["store"]


def orb_reference(entry: dict[str, Any]) -> tuple[list[Point], Any]:
    """The stored ORB features in the shape picture_pick.orb_inliers takes for a reference picture."""
    return [Point((float(x), float(y))) for x, y in entry["pts"]], entry["desc"]
