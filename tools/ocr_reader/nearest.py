"""Nearest library pictures to a photo, over one game's whole gallery (9 Dec 2026, bench first-stage experiment).

Why: the scan bench (Plan 25 D2, run b23e9be) found the true printing missing from the gallery on 0 of 34 dev scans,
yet lost at the FIRST stage on 17. The quick index's fingerprint ranked it anywhere from 724 to 57,378, so the
picture vector never saw it. The reader already holds every library picture's DINOv2 whole vector in its feature
store (feature_cache.py), so it can rank a photo against a whole game in memory.

Read-only and internal: it never writes the store, never changes a scan read, and keeps no photo.
    POST /v1/features/index    {"name": "POKEMON_TCG", "urls": [...]}  build (in the background) one game's matrix
    GET  /v1/features/index    each index: state, rows, missing (URLs not in the store), seconds, megabytes
    POST /v1/features/nearest  {"index": name, "image_b64": ..., "fill": 0.86, "k": 20..200}: top-K URLs by cosine

Bounds: at most MAX_INDEXES indexes and MAX_ROWS rows in all (float16, 384 wide: about 0.75 KB a row); the build
reads the stored files directly (the live picture cache's memory is left alone) and pauses while any read is in
flight; a nearest call runs in its own lane with one slot and is refused at once while any live read runs.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

import numpy as np

MAX_INDEXES = 6
MAX_ROWS = 160_000
MAX_K = 200
NAME_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


class Index:
    def __init__(self, name: str, urls: list[str]):
        self.name, self.urls = name, urls
        self.state, self.rows, self.missing, self.seconds = "BUILDING", 0, 0, None
        self.matrix: np.ndarray | None = None
        self.kept: list[str] = []

    def status(self) -> dict[str, Any]:
        megabytes = None if self.matrix is None else round(self.matrix.nbytes / 2**20, 1)
        return {"state": self.state, "urls": len(self.urls), "rows": self.rows, "missing": self.missing,
                "seconds": self.seconds, "megabytes": megabytes}


class Galleries:
    """The game indexes. One build at a time, in a background thread."""

    def __init__(self, load_whole: Callable[[str], np.ndarray | None], busy: Callable[[], bool] = lambda: False):
        self.load_whole, self.busy = load_whole, busy
        self.indexes: dict[str, Index] = {}
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {name: index.status() for name, index in self.indexes.items()}

    def start(self, name: str, urls: list[str], *, run_in_thread: bool = True) -> tuple[int, dict[str, Any]]:
        if not name or set(name) - NAME_CHARS or len(name) > 64:
            return 400, {"error": "BAD_NAME"}
        clean = sorted({u for u in urls if isinstance(u, str) and u.startswith("https://")})
        if not clean:
            return 400, {"error": "BAD_URLS"}
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return 409, {"error": "BUSY"}
            others = {n: i for n, i in self.indexes.items() if n != name}
            if len(others) >= MAX_INDEXES:
                return 409, {"error": "TOO_MANY_INDEXES"}
            if sum(len(i.urls) for i in others.values()) + len(clean) > MAX_ROWS:
                return 409, {"error": "TOO_MANY_ROWS"}
            index = Index(name, clean)
            self.indexes[name] = index
        if run_in_thread:
            self.thread = threading.Thread(target=self._build, args=(index,), name=f"index-{name}", daemon=True)
            self.thread.start()
        else:
            self._build(index)
        return 202, {"accepted": len(clean), "index": name}

    def _build(self, index: Index) -> None:
        began = time.perf_counter()
        vectors, kept, missing = [], [], 0
        try:
            for n, url in enumerate(index.urls):
                while self.busy():          # a live read is running: the build waits, never competes
                    time.sleep(0.05)
                whole = self.load_whole(url)
                if whole is None:
                    missing += 1
                    continue
                vectors.append(np.asarray(whole, np.float16).reshape(-1))
                kept.append(url)
                if n % 1000 == 0:
                    index.rows, index.missing = len(kept), missing
            matrix = np.vstack(vectors) if vectors else np.zeros((0, 384), np.float16)
            with self.lock:
                index.matrix, index.kept, index.rows, index.missing = matrix, kept, len(kept), missing
                index.state, index.seconds = "READY", round(time.perf_counter() - began, 1)
        except Exception as exc:  # noqa: BLE001 - an index that failed says so; reads are never affected
            with self.lock:
                index.state, index.seconds = f"FAILED:{type(exc).__name__}", round(time.perf_counter() - began, 1)

    def nearest(self, name: str, vector: np.ndarray, k: int) -> tuple[int, dict[str, Any]]:
        with self.lock:
            index = self.indexes.get(name)
            matrix, kept = (index.matrix, index.kept) if index is not None else (None, [])
        if index is None:
            return 404, {"error": "NO_INDEX"}
        if matrix is None or index.state != "READY":
            return 409, {"error": "INDEX_NOT_READY", "state": index.state}
        k = max(1, min(int(k), MAX_K, len(kept)))
        began = time.perf_counter()
        sims = matrix.astype(np.float32) @ np.asarray(vector, np.float32).reshape(-1)
        top = np.argpartition(-sims, k - 1)[:k] if k < len(sims) else np.arange(len(sims))
        top = top[np.argsort(-sims[top])]
        return 200, {"index": name, "k": int(k), "rows": len(kept),
                     "search_ms": round((time.perf_counter() - began) * 1000, 1),
                     "nearest": [{"url": kept[i], "sim": round(float(sims[i]), 4)} for i in top]}


def store_loader(store) -> Callable[[str], np.ndarray | None]:
    """The whole vector of one stored picture, read from its file without touching the store's memory or counts."""
    def load(url: str) -> np.ndarray | None:
        try:
            with np.load(store.path(url)) as data:
                return data["whole"]
        except Exception:  # noqa: BLE001 - not stored (or unreadable): counted as missing
            return None
    return load


def valid_urls(raw: Any) -> list[str] | None:
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_ROWS or not all(isinstance(u, str) for u in raw):
        return None
    return raw

