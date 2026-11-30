"""Shared helpers for the Live Check benchmark (plan 21 WP-A, plan 21b section 6.1).

Standard library and Pillow only.
"""
from __future__ import annotations

import csv
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from paths import bench_root, private_dir  # noqa: E402,F401

# The capture folders of 30 Nov 2026, in the order the plans list them
# (trial and s1-s5 about 17:20-18:35 UK; s6-s11 about 19:50-20:46 UK).
FOLDERS = (
    "trial-uk-singles-20261130",
    "s1-pokemon-singles-pokepharoh",
    "s2-pokemon-slabs-randhits",
    "s3-pokemon-japanese-tcgjoejapan",
    "s4-onepiece-singles-aartoo",
    "s5-pokemon-vintage",
    "s6-onepiece-singles-jamieb",
    "s7-onepiece-singles-resolvetcg",
    "s8-pokemon-slabs-primeslabs",
    "s9-pokemon-fast-singles-kays",
    "s10-pokemon-singles-nade",
    "s11-onepiece-singles-mappychappy",
)

# Plan 21b section 6.1 step 3. Tuning: s1, s2, s5, s7, s8, s10, s11 and the first half of s4.
# Held back (never looked at while tuning): s3, trial, s6, s9, second half of s4.
# s6 rather than s11 is held back: s11 is a collector showcase, not an auction, and the final
# score should be measured on real auctions (decided 30 Nov when labelling showed it).
TUNING_FOLDERS = {"s1-pokemon-singles-pokepharoh", "s2-pokemon-slabs-randhits", "s5-pokemon-vintage",
                  "s7-onepiece-singles-resolvetcg", "s11-onepiece-singles-mappychappy",
                  "s8-pokemon-slabs-primeslabs", "s10-pokemon-singles-nade"}
HELDOUT_FOLDERS = {"s3-pokemon-japanese-tcgjoejapan", "trial-uk-singles-20261130",
                   "s6-onepiece-singles-jamieb", "s9-pokemon-fast-singles-kays"}
SPLIT_FOLDER = "s4-onepiece-singles-aartoo"  # first half tuning, second half held back

# What is shown (21b 6.1 step 2) and the tag list.
SHOWN = ("card_front", "card_back", "slab", "several_cards", "not_a_card", "nothing")
TAGS = ("sleeve", "toploader", "sticker", "marker", "glare", "blur", "partial", "small",
        "on_stand", "japanese", "chinese")
GAME_BY_FOLDER = {
    "s4-onepiece-singles-aartoo": "ONE_PIECE",
    "s6-onepiece-singles-jamieb": "ONE_PIECE",
    "s7-onepiece-singles-resolvetcg": "ONE_PIECE",
    "s11-onepiece-singles-mappychappy": "ONE_PIECE",
}

FRAME_RE = re.compile(r"^f(\d+)_(\d+)\.jpg$", re.IGNORECASE)

# Daily capture folders (from 1 Dec 2026, capture_snippet_v2.js) are named d<YYYYMMDD>-<name> and
# save a picture only when it changed (or every 3 s). In them a gap between pictures means
# "the picture did not change": each picture lasts until the next one, at most MAX_HOLD_MS.
# Any folder can also opt in with an empty file named CHANGED_ONLY.
DAILY_RE = re.compile(r"^d\d{8}-[A-Za-z0-9_-]+$")
MAX_HOLD_MS = 3500
THUMB_SIZE = (32, 57)  # 21b 6.1 step 1: 32x57 grey thumbnail (portrait 9:16)


@dataclass(frozen=True)
class Frame:
    index: int      # position in time order within the folder
    number: int     # frame number from the file name
    ms: int         # milliseconds from the start of the capture, from the file name
    path: Path


def list_frames(folder: Path) -> list[Frame]:
    """Frames in time order. Files not named f<number>_<ms>.jpg are ignored."""
    found = []
    if not Path(folder).is_dir():
        return []
    for path in Path(folder).iterdir():
        m = FRAME_RE.match(path.name)
        if m:
            found.append((int(m.group(2)), int(m.group(1)), path))
    found.sort()
    return [Frame(i, n, ms, p) for i, (ms, n, p) in enumerate(found)]


def all_folders(root: Path) -> tuple[str, ...]:
    """The fixed capture folders plus any daily-capture folders found in the benchmark folder."""
    root = Path(root)
    daily = sorted(p.name for p in root.iterdir() if p.is_dir() and DAILY_RE.match(p.name)) if root.is_dir() else []
    return FOLDERS + tuple(d for d in daily if d not in FOLDERS)


def is_changed_only(folder: str, root: Path | None = None) -> bool:
    if DAILY_RE.match(folder):
        return True
    return root is not None and (Path(root) / folder / "CHANGED_ONLY").exists()


def hold_end(frames: list[Frame], i: int, changed_only: bool) -> int:
    """Until when picture i is what the screen shows. Evenly spaced capture: its own time."""
    if not changed_only or i + 1 >= len(frames):
        return frames[i].ms
    return min(frames[i + 1].ms - 1, frames[i].ms + MAX_HOLD_MS)


def frame_name(number: int, ms: int) -> str:
    return f"f{number:06d}_{ms:09d}.jpg"


def grey_thumb(path: Path, size: tuple[int, int] = THUMB_SIZE) -> bytes:
    """32x57 grey thumbnail as raw bytes (one byte per pixel)."""
    from PIL import Image

    with Image.open(path) as im:
        im.draft("L", (size[0] * 2, size[1] * 2))  # fast JPEG decode at reduced scale
        return im.convert("L").resize(size, Image.BILINEAR).tobytes()


def mean_abs_diff(a: bytes, b: bytes) -> float:
    """Mean absolute difference of two equal-length grey thumbnails, 0..255."""
    if len(a) != len(b) or not a:
        raise ValueError("thumbnails differ in size")
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def split_of(folder: str, start_ms: int, folder_mid_ms: int | None) -> str:
    """'tuning' or 'heldout' for a span, per 21b 6.1 step 3."""
    if folder in TUNING_FOLDERS:
        return "tuning"
    if folder in HELDOUT_FOLDERS:
        return "heldout"
    if folder == SPLIT_FOLDER:
        if folder_mid_ms is None:
            raise ValueError("the split folder needs its midpoint")
        return "tuning" if start_ms < folder_mid_ms else "heldout"
    return "heldout"  # anything new (for example the owner's phone clips) is held back


def span_id(folder: str, first_frame: int) -> str:
    return f"{folder}:{first_frame}"


SPAN_FIELDS = ["span_id", "folder", "first_frame", "last_frame", "start_ms", "end_ms",
               "frames", "split", "source"]


def read_spans(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for row in rows:
        for key in ("first_frame", "last_frame", "start_ms", "end_ms", "frames"):
            row[key] = int(row[key])
    return rows


def read_jsonl(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def latest_labels(rows: list[dict]) -> dict[str, dict]:
    """The labels file is append-only; the last entry for a span wins."""
    out: dict[str, dict] = {}
    for row in rows:
        if row.get("span_id"):
            out[row["span_id"]] = row
    return out
