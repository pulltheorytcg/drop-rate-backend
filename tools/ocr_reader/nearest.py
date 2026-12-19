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

12 Dec 2026 (R7c live, part 1): indexes that survive a restart.
    POST /v1/features/indexes  {"indexes": [{"name", "urls"}, ...], "persist": true}  several games, built one after
                               another in one background thread; a game already READY for the same pictures is kept.
With "persist", each game's picture list is saved beside the feature store (SAVED_DIR, one JSON file per game) and the
reader rebuilds the saved games when it starts (restore). Nothing is saved unless a caller asks, so a reader nobody
asked keeps no list and starts exactly as before. A status says how long its build stood aside for live reads
(paused_s) and whether it came from a saved list (restored).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

MAX_INDEXES = 6
MAX_ROWS = 160_000
MAX_K = 200
NAME_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
SAVED_SUFFIX = ".urls.json"


def saved_dir(environ: dict[str, str] | None = None) -> Path:
    """Where the persisted picture lists live: beside the feature store (OCR_FEATURE_DIR), on the same volume."""
    environ = os.environ if environ is None else environ
    return Path(environ.get("OCR_FEATURE_DIR", "/data/features")) / "nearest-indexes"


def clean_urls(urls: Sequence[Any]) -> list[str]:
    return sorted({u for u in urls if isinstance(u, str) and u.startswith("https://")})


def urls_digest(urls: Sequence[str]) -> str:
    """One short fingerprint of a picture list (sorted, de-duplicated): the same pictures give the same digest."""
    return hashlib.sha256("\n".join(urls).encode("utf-8")).hexdigest()[:16]


def name_ok(name: str) -> bool:
    return bool(name) and not set(name) - NAME_CHARS and len(name) <= 64


class Index:
    def __init__(self, name: str, urls: list[str]):
        self.name, self.urls = name, urls
        self.state, self.rows, self.missing, self.seconds = "BUILDING", 0, 0, None
        self.matrix: np.ndarray | None = None
        self.kept: list[str] = []
        self.digest = urls_digest(urls)
        self.paused_s = 0.0
        self.persisted = False
        self.restored = False

    def status(self) -> dict[str, Any]:
        megabytes = None if self.matrix is None else round(self.matrix.nbytes / 2**20, 1)
        return {"state": self.state, "urls": len(self.urls), "rows": self.rows, "missing": self.missing,
                "seconds": self.seconds, "megabytes": megabytes, "digest": self.digest,
                "paused_s": round(self.paused_s, 1), "persisted": self.persisted, "restored": self.restored}


class Galleries:
    """The game indexes. One build at a time, in a background thread."""

    def __init__(self, load_whole: Callable[[str], np.ndarray | None], busy: Callable[[], bool] = lambda: False,
                 save_dir: Path | None = None):
        self.load_whole, self.busy = load_whole, busy
        self.indexes: dict[str, Index] = {}
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.save_dir = save_dir

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {name: index.status() for name, index in self.indexes.items()}

    def start(self, name: str, urls: list[str], *, run_in_thread: bool = True) -> tuple[int, dict[str, Any]]:
        if not name_ok(name):
            return 400, {"error": "BAD_NAME"}
        clean = clean_urls(urls)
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

    def start_many(self, items: Sequence[tuple[str, Sequence[Any]]], *, persist: bool = False, restored: bool = False,
                   run_in_thread: bool = True) -> tuple[int, dict[str, Any]]:
        """Several games, built one after another in one background thread (12 Dec 2026, R7c live part 1).

        All or nothing at the door: a bad name or list, too many indexes or rows, or a build already running refuses
        the whole request and changes nothing. A game already READY for exactly the same pictures is kept as it is
        (no rebuild, no pause in its searches). With persist, each game's list is saved before its build starts, so
        a restart during a build still rebuilds it."""
        wanted: dict[str, list[str]] = {}
        for name, urls in items:
            if not name_ok(str(name)):
                return 400, {"error": "BAD_NAME", "index": str(name)[:64]}
            clean = clean_urls(urls)
            if not clean:
                return 400, {"error": "BAD_URLS", "index": name}
            wanted[str(name)] = clean
        if not wanted:
            return 400, {"error": "NO_INDEXES"}
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return 409, {"error": "BUSY"}
            kept = sorted(n for n, urls in wanted.items() if (i := self.indexes.get(n)) is not None
                          and i.state == "READY" and i.digest == urls_digest(urls))
            after = {n: len(i.urls) for n, i in self.indexes.items()} | {n: len(u) for n, u in wanted.items()}
            if len(after) > MAX_INDEXES:
                return 409, {"error": "TOO_MANY_INDEXES"}
            if sum(after.values()) > MAX_ROWS:
                return 409, {"error": "TOO_MANY_ROWS"}
            queue = []
            for name, urls in wanted.items():
                if name in kept:
                    self.indexes[name].persisted = self.indexes[name].persisted or persist
                    continue
                index = Index(name, urls)
                index.state, index.restored = "QUEUED", restored
                self.indexes[name] = index
                queue.append(index)
        if persist:
            for name, urls in wanted.items():
                if self.save(name, urls):
                    with self.lock:
                        if name in self.indexes:
                            self.indexes[name].persisted = True

        def work():
            for index in queue:
                with self.lock:
                    if self.indexes.get(index.name) is not index:
                        continue                    # replaced meanwhile
                    index.state = "BUILDING"
                self._build(index)
        if run_in_thread:
            self.thread = threading.Thread(target=work, name="index-queue", daemon=True)
            self.thread.start()
        else:
            work()
        return 202, {"queued": [i.name for i in queue], "kept": kept,
                     "accepted": {i.name: len(i.urls) for i in queue}, "persisted": bool(persist and self.save_dir)}

    def save(self, name: str, urls: Sequence[str]) -> bool:
        """The game's picture list on the volume (written to a temporary name, then renamed). False when not saved."""
        if self.save_dir is None:
            return False
        try:
            self.save_dir.mkdir(parents=True, exist_ok=True)
            final = self.save_dir / f"{name}{SAVED_SUFFIX}"
            temp = final.with_suffix(".tmp")
            temp.write_text(json.dumps({"name": name, "urls": list(urls), "digest": urls_digest(list(urls)),
                                        "saved_at": round(time.time())}), encoding="utf-8")
            os.replace(temp, final)
            return True
        except OSError:
            return False

    def saved(self) -> list[tuple[str, list[str]]]:
        """The saved games, by name; a damaged or foreign file is skipped."""
        if self.save_dir is None or not self.save_dir.is_dir():
            return []
        out = []
        for path in sorted(self.save_dir.glob(f"*{SAVED_SUFFIX}")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                name, urls = str(data.get("name") or ""), clean_urls(data.get("urls") or [])
            except (OSError, ValueError, AttributeError):
                continue
            if name_ok(name) and urls and path.name == f"{name}{SAVED_SUFFIX}":
                out.append((name, urls))
        return out

    def restore(self, *, run_in_thread: bool = True) -> tuple[int, dict[str, Any]]:
        """On start: rebuild every saved game (nothing saved: nothing happens)."""
        items = self.saved()
        if not items:
            return 200, {"restored": []}
        return self.start_many(items, restored=True, run_in_thread=run_in_thread)

    def _build(self, index: Index) -> None:
        began = time.perf_counter()
        vectors, kept, missing = [], [], 0
        try:
            for n, url in enumerate(index.urls):
                if self.busy():             # a live read is running: the build waits, never competes
                    paused = time.perf_counter()
                    while self.busy():
                        time.sleep(0.05)
                    index.paused_s += time.perf_counter() - paused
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

    def sims(self, vector: np.ndarray, urls: Sequence[Any]) -> dict[str, float | None]:
        """12 Dec 2026 (R7c live part 3): the photo's similarity to given library pictures (the shadow's text and union
        candidates), from the same stored float16 vectors the indexes hold; None for a picture not in the store."""
        query = np.asarray(vector, np.float32).reshape(-1)
        out: dict[str, float | None] = {}
        for url in dict.fromkeys(u for u in urls if isinstance(u, str)):
            whole = self.load_whole(url) if url.startswith("https://") else None
            out[url] = None if whole is None else round(float(np.asarray(whole, np.float16).astype(np.float32)
                                                              .reshape(-1) @ query), 4)
        return out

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


def valid_batch(raw: Any) -> list[tuple[str, list[str]]] | None:
    """{"indexes": [{"name": ..., "urls": [...]}, ...]} as (name, urls) pairs; None when malformed or too large."""
    items = raw.get("indexes") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not 0 < len(items) <= MAX_INDEXES:
        return None
    out, total = [], 0
    for item in items:
        urls = valid_urls(item.get("urls") if isinstance(item, dict) else None)
        if urls is None:
            return None
        total += len(urls)
        out.append((str(item.get("name") or ""), urls))
    return out if total <= MAX_ROWS else None


def valid_urls(raw: Any) -> list[str] | None:
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_ROWS or not all(isinstance(u, str) for u in raw):
        return None
    return raw

