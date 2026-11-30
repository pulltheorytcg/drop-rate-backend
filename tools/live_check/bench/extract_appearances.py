"""Propose "a card is being shown" spans for each capture folder (plan 21b section 6.1 step 1).

Walks a folder in time order, makes a 32x57 grey thumbnail of every frame, compares each
with the one before, and proposes spans where the picture is steady after a change.
This only PROPOSES. A person (or a first-pass labeller) confirms what each span shows.

Output: <bench>/spans/<folder>.csv with
    span_id, folder, first_frame, last_frame, start_ms, end_ms, frames, split
(first_frame / last_frame are frame numbers from the file names.)

How a span is found
1. d[i] = mean absolute difference between frame i and frame i-1 (0..255).
2. A steady run is a stretch of frames where every step is small (d <= steady) and no
   frame has drifted far from the run's first frame (<= drift). Live video is never
   perfectly still, so these are tolerances, not equality.
3. A run is kept when it lasts at least min_ms and has at least min_frames frames.
4. A kept run that looks like the previous kept span (<= same) and starts within
   max_gap_ms of it is the same thing shown again after a wobble: it extends that span
   instead of starting a new one. Otherwise it is a new span ("steady after a change").

Thresholds default to values tuned by eye on the 30 Nov footage and can be overridden.

Hand-made spans: a showing the proposer misses (never steady for a second) can be added in
<bench>/spans/<folder>.manual.csv with columns first_frame,last_frame,note (frame numbers
from the file names). They are merged in on every run with source = "manual"; one that
overlaps a proposed span is refused, so nothing is counted twice.
Thumbnails are cached in <bench>/_cache/ so re-runs are fast.

Usage:
    python extract_appearances.py                # all six folders
    python extract_appearances.py s5-pokemon-vintage --stats
Standard library and Pillow only.
"""
from __future__ import annotations

import argparse
import csv
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    SPAN_FIELDS, THUMB_SIZE, Frame, all_folders, bench_root, grey_thumb, hold_end, is_changed_only,
    list_frames, mean_abs_diff, private_dir, span_id, split_of,
)


@dataclass(frozen=True)
class Settings:
    steady: float = 10.0      # largest step between neighbouring frames inside a run
    drift: float = 20.0      # largest difference from the run's first frame
    same: float = 14.0       # a new run this close to the previous span continues it
    max_gap_ms: int = 3000    # ... if it starts within this long after it
    min_ms: int = 1000        # shortest span worth proposing
    min_frames: int = 3


def thumbs_for(frames: list[Frame], cache: Path | None) -> list[bytes]:
    """Thumbnails for frames, using a simple cache file of fixed-size records."""
    size = THUMB_SIZE[0] * THUMB_SIZE[1]
    cached: dict[str, bytes] = {}
    if cache and cache.exists():
        raw = cache.read_bytes()
        rec = 40 + size
        for off in range(0, len(raw) - rec + 1, rec):
            name = raw[off:off + 40].rstrip(b"\0").decode()
            cached[name] = raw[off + 40:off + rec]
    out, fresh = [], False
    for fr in frames:
        t = cached.get(fr.path.name)
        if t is None:
            t = grey_thumb(fr.path)
            cached[fr.path.name] = t
            fresh = True
        out.append(t)
    if cache and fresh:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"".join(n.encode().ljust(40, b"\0") + v for n, v in sorted(cached.items())))
    return out


def propose(frames: list[Frame], thumbs: list[bytes], s: Settings = Settings(),
            changed_only: bool = False) -> list[tuple[int, int]]:
    """Return spans as (first_index, last_index) into `frames` (time order).

    changed_only: the folder saved a picture only when it changed, so a picture lasts until
    the next one (common.hold_end) and one picture can be a whole steady run."""
    if len(frames) != len(thumbs):
        raise ValueError("frames and thumbnails differ in length")
    runs: list[tuple[int, int]] = []
    start = 0
    for i in range(1, len(frames) + 1):
        end_run = i == len(frames)
        if not end_run:
            step = mean_abs_diff(thumbs[i], thumbs[i - 1])
            drift = mean_abs_diff(thumbs[i], thumbs[start])
            end_run = step > s.steady or drift > s.drift
        if end_run:
            runs.append((start, i - 1))
            start = i
    spans: list[list[int]] = []
    for a, b in runs:
        min_frames = 1 if changed_only else s.min_frames
        if b - a + 1 < min_frames or hold_end(frames, b, changed_only) - frames[a].ms < s.min_ms:
            continue
        if spans:
            pa, pb = spans[-1]
            gap = frames[a].ms - hold_end(frames, pb, changed_only)
            if gap <= s.max_gap_ms and mean_abs_diff(thumbs[a], thumbs[pb]) <= s.same:
                spans[-1][1] = b
                continue
        spans.append([a, b])
    return [(a, b) for a, b in spans]


def step_stats(thumbs: list[bytes]) -> dict:
    d = [mean_abs_diff(thumbs[i], thumbs[i - 1]) for i in range(1, len(thumbs))]
    if not d:
        return {}
    q = statistics.quantiles(d, n=20)
    return {"steps": len(d), "median": round(statistics.median(d), 2),
            "p25": round(q[4], 2), "p75": round(q[14], 2), "p90": round(q[17], 2), "p95": round(q[18], 2)}


def read_manual(path: Path, frames: list[Frame]) -> list[tuple[int, int]]:
    """Hand-made spans as (first_index, last_index); refuses unknown frames or reversed ranges."""
    if not path.exists():
        return []
    index = {f.number: f.index for f in frames}
    out = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            a, b = int(row["first_frame"]), int(row["last_frame"])
            if a not in index or b not in index or index[b] <= index[a]:
                raise SystemExit(f"{path.name}: bad hand-made span {a}-{b}")
            out.append((index[a], index[b]))
    return out


def merge_manual(proposed: list[tuple[int, int]], manual: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    for ma, mb in manual:
        for pa, pb in proposed:
            if ma <= pb and pa <= mb:
                raise SystemExit(f"hand-made span {ma}-{mb} overlaps proposed span {pa}-{pb} (indices); trim it")
    merged = [(a, b, "proposed") for a, b in proposed] + [(a, b, "manual") for a, b in manual]
    return sorted(merged)


def write_spans(folder: str, frames: list[Frame], spans: list[tuple], out: Path,
                changed_only: bool = False) -> list[dict]:
    mid = (frames[0].ms + frames[-1].ms) // 2 if frames else 0
    rows = []
    for item in spans:
        a, b = item[0], item[1]
        source = item[2] if len(item) > 2 else "proposed"
        fa, fb = frames[a], frames[b]
        rows.append({
            "span_id": span_id(folder, fa.number), "folder": folder,
            "first_frame": fa.number, "last_frame": fb.number,
            "start_ms": fa.ms, "end_ms": hold_end(frames, b, changed_only), "frames": b - a + 1,
            "split": split_of(folder, fa.ms, mid), "source": source,
        })
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=SPAN_FIELDS)
        w.writeheader()
        w.writerows(rows)
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("folders", nargs="*", help="default: every capture folder, including daily ones")
    ap.add_argument("--bench", type=Path, default=None, help="private benchmark folder")
    ap.add_argument("--stats", action="store_true", help="print step statistics only")
    for f in Settings.__dataclass_fields__.values():
        ap.add_argument(f"--{f.name.replace('_', '-')}", type=type(f.default), default=f.default)
    args = ap.parse_args(argv)
    root = (args.bench or bench_root()).resolve()
    s = Settings(**{k: getattr(args, k) for k in Settings.__dataclass_fields__})
    out_dir = private_dir("spans", root=root)
    cache_dir = private_dir("_cache", root=root)
    total = 0
    for folder in args.folders or all_folders(root):
        changed_only = is_changed_only(folder, root)
        frames = list_frames(root / folder)
        if not frames:
            print(f"{folder}: no frames", file=sys.stderr)
            continue
        thumbs = thumbs_for(frames, cache_dir / f"{folder}.thumbs")
        if args.stats:
            print(folder, step_stats(thumbs))
            continue
        spans = merge_manual(propose(frames, thumbs, s, changed_only),
                             read_manual(out_dir / f"{folder}.manual.csv", frames))
        rows = write_spans(folder, frames, spans, out_dir / f"{folder}.csv", changed_only)
        covered = sum(r["end_ms"] - r["start_ms"] for r in rows) / 1000
        length = (frames[-1].ms - frames[0].ms) / 1000
        print(f"{folder}: {len(frames)} frames, {length:.0f}s, {len(rows)} spans covering {covered:.0f}s")
        total += len(rows)
    if not args.stats:
        print(f"total spans: {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
