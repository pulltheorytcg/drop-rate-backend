"""Keep the reader's feature volume small (11 Dec 2026, reader disk report options 1 and 2).

The feature store (feature_cache.py) only ever adds files. At 4.01 of 5 GB it is close to the 90% line where it stops
storing. Two founder-run jobs, each with a dry run first, run in the background one file at a time and pause while any
scan read is in flight:

* compact: files written before 7 Dec 14:00 hold ORB keypoint positions as float32; they are rewritten with float16
  positions, exactly as every newer file. Before a file is rewritten, the match is replayed with both precisions
  (picture_pick.orb_inliers, the reader's own match: the reference against a fixed synthetic view of itself, a
  homography plus seeded sub-pixel noise, with the same descriptors). A file whose inlier count would change is left as
  it is and counted. The vectors and descriptors are copied unchanged.
* prune: removes the files of pictures that are not in the keep list the API sends (the sha1 keys of every library
  picture URL). Refused, removing nothing, when the keep list is implausibly short or more files would go than the
  caller allowed (max_remove, which the dry run tells it). A file removed by mistake is only a slower scan: the next
  pick that needs it downloads and stores it again.

Both report the volume's bytes used before and after, and the bytes of the files they touched.
"""
from __future__ import annotations

import io
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

MIN_KEEP_KEYS = 10_000           # the library has about 72k pictures: a shorter keep list is a bad list
TMP_STALE_S = 3600.0             # a write's temporary file older than this was left by a crash
PAUSE_S = 0.5
REPLAY_NOISE_PX = 0.3
# A fixed synthetic view: 3 degrees, 0.92 scale, a small shift (well inside RANSAC's 5 px threshold behaviour).
_ANGLE, _SCALE, _SHIFT = np.deg2rad(3.0), 0.92, np.float32([17.0, -9.0])


def files(root: Path) -> Iterable[Path]:
    for sub in sorted(Path(root).iterdir()) if Path(root).is_dir() else ():
        if sub.is_dir() and len(sub.name) == 2:
            yield from sorted(sub.glob("*.npz"))


def _wait(busy: Callable[[], bool], pause_s: float) -> None:
    while busy():
        time.sleep(pause_s)


def synthetic_view(pts: np.ndarray, seed: int) -> np.ndarray:
    rotation = _SCALE * np.float32([[np.cos(_ANGLE), -np.sin(_ANGLE)], [np.sin(_ANGLE), np.cos(_ANGLE)]])
    noise = np.random.default_rng(seed).normal(0.0, REPLAY_NOISE_PX, pts.shape).astype(np.float32)
    return (pts.astype(np.float32) @ rotation.T + _SHIFT + noise).astype(np.float32)


def replay(pts32: np.ndarray, desc: np.ndarray | None, seed: int, orb_fn: Callable | None = None) -> tuple[int, int]:
    """Inliers of the reader's match with float32 and with float16 reference positions (same synthetic photo)."""
    import feature_cache  # noqa: PLC0415
    if orb_fn is None:
        import picture_pick  # noqa: PLC0415
        orb_fn = picture_pick.orb_inliers
    if desc is None or not len(pts32):
        return 0, 0
    photo = ([feature_cache.Point((float(x), float(y))) for x, y in synthetic_view(pts32, seed)], desc)
    as16 = pts32.astype(np.float16).astype(np.float32)
    ref32 = ([feature_cache.Point((float(x), float(y))) for x, y in pts32], desc)
    ref16 = ([feature_cache.Point((float(x), float(y))) for x, y in as16], desc)
    return orb_fn(ref32, photo), orb_fn(ref16, photo)


def _encoded(arrays: dict[str, np.ndarray]) -> bytes:
    buffer = io.BytesIO()
    np.savez_compressed(buffer, **arrays)
    return buffer.getvalue()


def compact(store, *, dry_run: bool = True, busy: Callable[[], bool] = lambda: False, pause_s: float = PAUSE_S,
            orb_fn: Callable | None = None, limit: int | None = None) -> dict[str, Any]:
    """Rewrite float32-position files with float16 positions, after the match replay agrees (see the module note)."""
    out = {"dry_run": dry_run, "files": 0, "float32_files": 0, "rewritten": 0, "kept_replay_differs": 0,
           "unreadable": 0, "bytes_before": 0, "bytes_after": 0, "replay_checked": 0, "max_position_error_px": 0.0,
           "disk_before": store.disk(fresh=True)}
    for path in files(store.root):
        out["files"] += 1
        try:
            with np.load(path) as data:
                arrays = {name: data[name] for name in data.files}
        except Exception:  # noqa: BLE001 - a damaged file is a miss for the reader already; left alone
            out["unreadable"] += 1
            continue
        if arrays.get("pts") is None or arrays["pts"].dtype != np.float32:
            continue
        if limit is not None and out["float32_files"] >= limit:
            break
        out["float32_files"] += 1
        _wait(busy, pause_s)
        pts32 = arrays["pts"].reshape(-1, 2)
        if len(pts32):
            error = float(np.abs(pts32.astype(np.float16).astype(np.float32) - pts32).max())
            out["max_position_error_px"] = max(out["max_position_error_px"], round(error, 4))
        desc = arrays.get("desc")
        inliers32, inliers16 = replay(pts32, desc if desc is not None and desc.size else None,
                                      int(path.stem[:8], 16), orb_fn)
        out["replay_checked"] += 1
        if inliers32 != inliers16:
            out["kept_replay_differs"] += 1
            continue
        blob = _encoded({**arrays, "pts": pts32.astype(np.float16)})
        before = path.stat().st_size
        out["bytes_before"] += before
        out["bytes_after"] += len(blob)
        if dry_run:
            continue
        temporary = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_bytes(blob)
        os.replace(temporary, path)
        with store.lock:
            store.memory.pop(path.stem, None)
        out["rewritten"] += 1
    out["bytes_saved"] = out["bytes_before"] - out["bytes_after"]
    out["disk_after"] = store.disk(fresh=True)
    return out


def prune(store, keep_keys: Iterable[str], *, dry_run: bool = True, max_remove: int = 0,
          busy: Callable[[], bool] = lambda: False, pause_s: float = PAUSE_S, now: float | None = None) -> dict[str, Any]:
    """Remove the files of pictures not in keep_keys (sha1 of each library picture URL), and stale temporary files."""
    keep = {str(k).lower() for k in keep_keys}
    out = {"dry_run": dry_run, "keep_keys": len(keep), "files": 0, "to_remove": 0, "bytes_to_remove": 0, "removed": 0,
           "stale_tmp": 0, "disk_before": store.disk(fresh=True)}
    if len(keep) < MIN_KEEP_KEYS:
        return {**out, "refused": f"KEEP_LIST_TOO_SHORT (under {MIN_KEEP_KEYS})"}
    doomed = []
    for path in files(store.root):
        out["files"] += 1
        if path.stem.lower() not in keep:
            doomed.append(path)
            out["bytes_to_remove"] += path.stat().st_size
    out["to_remove"] = len(doomed)
    now = time.time() if now is None else now
    stale = [p for sub in (Path(store.root).iterdir() if Path(store.root).is_dir() else ()) if sub.is_dir()
             for p in sub.glob("*.tmp") if now - p.stat().st_mtime > TMP_STALE_S]
    out["stale_tmp"] = len(stale)
    if dry_run:
        out["disk_after"] = out["disk_before"]
        return out
    if len(doomed) > max_remove:
        return {**out, "refused": f"MORE_THAN_MAX_REMOVE ({len(doomed)} > {max_remove}); nothing removed"}
    for path in doomed + stale:
        _wait(busy, pause_s)
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        if path.suffix == ".npz":
            out["removed"] += 1
            with store.lock:
                store.memory.pop(path.stem, None)
    out["disk_after"] = store.disk(fresh=True)
    return out
