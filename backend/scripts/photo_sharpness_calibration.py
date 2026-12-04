"""Set the scanner's small-print sharpness limit from real kept scan photos.

Founder-only, read-only. The phone refuses a photo whose printed card number
is too smeared to read (``NUMBER_UNREADABLE``, scanner-flow.js
``fineDetailScore`` / ``PHOTO_CHECKS.numberDetailLimit``). That limit shipped
PROVISIONAL. This script measures it on photos sellers really sent:

* each kept scan photo (``tcg.recognition_scan_photos``, not deleted) is read
  server-side as bytes through the same private-storage reader the founder
  benchmark uses (``recognition_benchmark_api.read_kept_photo_bytes``); no
  link is made and nothing is written anywhere;
* the photo is scored here in Python with the same integer maths as the
  phone (``tests/test_photo_sharpness_calibration.py`` proves the two agree
  on the same pixels);
* the scan's own stored reading says whether the number could be read:
  ``ai_observation.card_number_confidence >= 0.8`` is "readable";
* it prints the limit that best separates readable from unreadable photos
  with at most 5% of readable photos refused, the confusion table, and how
  well the score separates the two groups at all (AUC; 0.5 = no better than
  chance, in which case do NOT turn the limit up).

It also reports how often the phone's corner finder would find the card on
these photos, by running the real ``findCardCorners`` from scanner-flow.js in
Node.js (not a port, so it cannot drift). A kept photo is the guide crop
without the margin the phone looks at, so read that rate together with the
``corners_found`` the phones themselves recorded, which is printed too.

Only counts and rounded numbers are printed: no photo, name, run or seller.

From production (needs the database URL and the object-storage settings the
API itself uses; the role must be able to read the two tables)::

    TCG_DATABASE_URL=... PYTHONPATH=backend \
        python backend/scripts/photo_sharpness_calibration.py --since 2026-12-01 --limit 500

Offline, from a private folder (never commit it) holding photos and a
``manifest.json`` list of ``{"file": "a.jpg", "card_number_confidence": 0.9}``::

    PYTHONPATH=backend python backend/scripts/photo_sharpness_calibration.py --folder /private/photos
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

from PIL import Image

# The same numbers as PHOTO_CHECKS in backend/app/static/scanner-flow.js.
DETAIL_TILES_ACROSS = 24
DETAIL_MIN_CONTRAST = 40
DETAIL_MIN_PRINT_SHARE = 8
DETAIL_MIN_TILES = 3
DETAIL_TILE_PERCENTILE = 0.75
DETAIL_REFERENCE_WIDTH = 750
NUMBER_STRIP = 0.12
STRIP_EDGE = 0.02
NAME_BAND = 0.20
MIN_SHORT_EDGE = 700
ANALYSIS_LONG_EDGE = 400

READABLE_CONFIDENCE = 0.8
MAX_FALSE_REFUSAL = 0.05
SCANNER_JS = Path(__file__).resolve().parents[1] / "app" / "static" / "scanner-flow.js"


def _round(value: float) -> int:
    """JavaScript Math.round (halves go up), not Python's banker's rounding."""
    return math.floor(value + 0.5)


def luma_bytes(rgb: bytes, pixels: int, channels: int = 3) -> bytes:
    """Integer luma per pixel, exactly as the phone computes it."""
    return bytes((rgb[i * channels] * 77 + rgb[i * channels + 1] * 150 + rgb[i * channels + 2] * 29) >> 8
                 for i in range(pixels))


def _spread(line: bytes, lag: int) -> list[int]:
    """Luma range within ``lag`` either side of each position."""
    return [max(window) - min(window) for window in (line[max(0, i - lag):i + lag + 1] for i in range(len(line)))]


def fine_detail_score(luma: bytes, width: int, height: int, rect: dict[str, float]) -> float | None:
    """Sharpness of the small print in ``rect``: 0 smeared, 1 pixel-sharp, None = nothing to judge.

    Mirror of ``fineDetailScore`` in scanner-flow.js (see the comment there).
    At every pixel on print, the luma step one pixel either side over the
    luma range a quarter-tile either side; per tile the sharpest 1 in 2·lag
    of those pixels; the 75th-percentile tile per direction; the worse
    direction is the score.
    """
    if width < 16 or height < 16 or len(luma) < width * height:
        return None
    x0, y0 = max(0, _round(rect["x"])), max(0, _round(rect["y"]))
    x1, y1 = min(width, _round(rect["x"] + rect["w"])), min(height, _round(rect["y"] + rect["h"]))
    tile = max(12, _round(width / DETAIL_TILES_ACROSS))
    lag = max(2, _round(tile / 4))
    w, h = x1 - x0, y1 - y0
    columns, rows = w // tile, h // tile
    if columns < 1 or rows < 1:
        return None
    across = [luma[(y0 + y) * width + x0:(y0 + y) * width + x1] for y in range(h)]
    down = [bytes(row[x] for row in across) for x in range(w)]
    worst: float | None = None
    for direction, lines in ((0, across), (1, down)):
        histogram = [[0] * 65 for _ in range(columns * rows)]
        on_print = [0] * (columns * rows)
        for index, line in enumerate(lines):
            spread = _spread(line, lag)
            for along in range(1, len(line) - 1):
                if spread[along] < DETAIL_MIN_CONTRAST:
                    continue
                column, row = ((index, along) if direction else (along, index))
                column, row = column // tile, row // tile
                if column >= columns or row >= rows:
                    continue
                at = row * columns + column
                histogram[at][abs(line[along + 1] - line[along - 1]) * 64 // spread[along]] += 1
                on_print[at] += 1
        scores = []
        for at, count in enumerate(on_print):
            if count * DETAIL_MIN_PRINT_SHARE < tile * tile:
                continue
            need = count - count // (2 * lag)
            seen = 0
            for value in range(65):
                seen += histogram[at][value]
                if seen >= need:
                    break
            scores.append(value / 64)
        if len(scores) < DETAIL_MIN_TILES:
            continue
        scores.sort()
        value = scores[math.floor(DETAIL_TILE_PERCENTILE * (len(scores) - 1))]
        worst = value if worst is None else min(worst, value)
    return worst


def detail_rects(width: float, height: float) -> dict[str, dict[str, float]]:
    """The number strip and name band of a card box that is the whole photo."""
    x, w = width * 0.04, width * 0.92
    return {
        "number": {"x": x, "w": w, "y": height * (1 - NUMBER_STRIP - STRIP_EDGE), "h": height * NUMBER_STRIP},
        "name": {"x": x, "w": w, "y": height * STRIP_EDGE, "h": height * (NAME_BAND - STRIP_EDGE)},
    }


def photo_scores(photo: bytes) -> dict[str, Any]:
    """``number_detail`` / ``name_detail`` of one sent photo, as the phone records them."""
    with Image.open(io.BytesIO(photo)) as opened:
        image = opened.convert("RGB")
    width, height = image.size
    result: dict[str, Any] = {"width": width, "height": height, "number_detail": None, "name_detail": None}
    for key, strip in detail_rects(width, height).items():
        top, bottom = max(0, _round(strip["y"])), min(height, _round(strip["y"] + strip["h"]))
        if bottom - top < 12:
            continue
        band = image.crop((0, top, width, bottom))
        score = fine_detail_score(luma_bytes(band.tobytes(), width * (bottom - top)), width, bottom - top,
                                  {"x": strip["x"], "y": 0, "w": strip["w"], "h": bottom - top})
        if score is not None:
            result[key + "_detail"] = score * width / DETAIL_REFERENCE_WIDTH
    return result


def separation(samples: Iterable[tuple[float | None, bool]]) -> float | None:
    """Chance that a readable photo scores above an unreadable one (AUC). None without both groups."""
    good = [score for score, readable in samples if readable and score is not None]
    bad = [score for score, readable in samples if not readable and score is not None]
    if not good or not bad:
        return None
    wins = sum((g > b) + 0.5 * (g == b) for g in good for b in bad)
    return wins / (len(good) * len(bad))


def choose_limit(samples: list[tuple[float | None, bool]], max_false_refusal: float = MAX_FALSE_REFUSAL) -> dict[str, Any]:
    """The limit (refuse when score < limit) that best separates the groups.

    ``samples`` are ``(score, readable)``; a ``None`` score cannot be judged
    and is never refused. Among limits refusing at most ``max_false_refusal``
    of readable photos, the one with the largest (unreadable refused share −
    readable refused share) wins; ties go to the lower limit.
    """
    readable_total = sum(1 for _, readable in samples if readable)
    unreadable_total = len(samples) - readable_total
    report: dict[str, Any] = {"photos": len(samples), "readable": readable_total, "unreadable": unreadable_total,
                              "not_judged": sum(1 for score, _ in samples if score is None),
                              "max_false_refusal": max_false_refusal, "auc": separation(samples), "limit": None}
    if not readable_total or not unreadable_total:
        report["note"] = "NEEDS_BOTH_GROUPS"
        return report
    scored = sorted({score for score, _ in samples if score is not None})
    best: tuple[float, float] | None = None
    for limit in [0.0, *scored, (scored[-1] + 0.001) if scored else 0.0]:
        false_refusals = sum(1 for score, readable in samples if readable and score is not None and score < limit)
        caught = sum(1 for score, readable in samples if not readable and score is not None and score < limit)
        if false_refusals / readable_total > max_false_refusal:
            continue
        gain = caught / unreadable_total - false_refusals / readable_total
        if best is None or gain > best[0]:
            best = (gain, limit)
    assert best is not None  # limit 0 refuses nothing
    limit = math.floor(best[1] * 1000) / 1000  # rounded down: never refuses more than measured
    refused_readable = sum(1 for score, readable in samples if readable and score is not None and score < limit)
    refused_unreadable = sum(1 for score, readable in samples if not readable and score is not None and score < limit)
    report.update({
        "limit": limit,
        "confusion": {
            "readable_sent": readable_total - refused_readable, "readable_refused": refused_readable,
            "unreadable_sent": unreadable_total - refused_unreadable, "unreadable_refused": refused_unreadable,
        },
        "false_refusal_rate": round(refused_readable / readable_total, 4),
        "unreadable_caught_rate": round(refused_unreadable / unreadable_total, 4),
    })
    if limit <= 0:
        report["note"] = "NO_LIMIT_HELPS"
    return report


# --- corner finding: the phone's own code, run in Node.js -------------------

NODE_CORNERS = r"""
const fs = require('node:fs');
const [scanner, folder] = process.argv.slice(1);
Object.assign(globalThis, {window: {}});
(0, eval)(fs.readFileSync(scanner, 'utf8'));
const S = globalThis.window.DropRateScanner;
let found = 0, total = 0;
for (const name of fs.readdirSync(folder)) {
  const match = name.match(/_(\d+)x(\d+)\.rgba$/);
  if (!match) continue;
  const pixels = new Uint8ClampedArray(fs.readFileSync(folder + '/' + name));
  total += 1;
  if (S.findCardCorners(pixels, Number(match[1]), Number(match[2]))) found += 1;
}
console.log(JSON.stringify({found, total}));
"""


def corner_report(photos: list[bytes], node: str | None = None) -> dict[str, Any]:
    """How many photos the phone's ``findCardCorners`` finds a card in (≤ 400 px copy, as on the phone)."""
    node = node or shutil.which("node")
    if not node:
        return {"note": "NODE_NOT_INSTALLED"}
    with tempfile.TemporaryDirectory() as folder:
        for index, photo in enumerate(photos):
            with Image.open(io.BytesIO(photo)) as opened:
                image = opened.convert("RGBA")
            reduce = min(1.0, ANALYSIS_LONG_EDGE / max(image.size))
            size = (max(1, _round(image.width * reduce)), max(1, _round(image.height * reduce)))
            small = image.resize(size, Image.Resampling.BOX) if reduce < 1 else image
            Path(folder, f"{index}_{size[0]}x{size[1]}.rgba").write_bytes(small.tobytes())
        try:
            done = subprocess.run([node, "-e", NODE_CORNERS, str(SCANNER_JS), folder],
                                  capture_output=True, text=True, timeout=600, check=True)
            return json.loads(done.stdout)
        except (subprocess.SubprocessError, ValueError, OSError):
            return {"note": "NODE_RUN_FAILED"}


# --- reading the photos -----------------------------------------------------

KEPT_SQL = """
select kept.object_key,kept.sha256,kept.size_bytes,
       r.ai_observation->>'card_number_confidence' as number_confidence,
       r.provider_evidence->'capture_quality'->'final'->>'corners_found' as corners_found
from tcg.recognition_scan_photos kept
join tcg.recognition_runs r
  on r.id=kept.run_id and r.owner_id=kept.owner_id and r.source_image_sha256=kept.sha256
where kept.deleted_at is null
  and r.ai_observation ? 'card_number_confidence'
  and r.created_at >= $1::timestamptz
  and ($2::text is null or r.system_code=$2)
order by r.created_at desc
limit $3
"""


def _confidence(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 <= number <= 1 else None


async def load_from_database(since: str, system: str | None, limit: int) -> list[dict[str, Any]]:
    import asyncpg

    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes

    dsn = os.getenv("TCG_DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("TCG_DATABASE_URL is required")
    connection = await asyncpg.connect(dsn=dsn, timeout=15, command_timeout=60, server_settings={
        "application_name": "drop-rate-photo-sharpness-calibration",
        "default_transaction_read_only": "on", "statement_timeout": "60000"})
    try:
        rows = await connection.fetch(KEPT_SQL, since, system, limit)
    finally:
        await connection.close()
    photos = []
    for row in rows:
        confidence = _confidence(row["number_confidence"])
        if confidence is None:
            continue
        try:
            data = await read_kept_photo_bytes(row["object_key"], row["sha256"], row["size_bytes"])
        except PhotoUnavailable:
            photos.append({"unavailable": True})
            continue
        photos.append({"photo": data, "confidence": confidence, "phone_corners": row["corners_found"]})
    return photos


def load_from_folder(folder: Path) -> list[dict[str, Any]]:
    photos = []
    for entry in json.loads((folder / "manifest.json").read_text()):
        confidence = _confidence(entry.get("card_number_confidence"))
        name = Path(str(entry.get("file", ""))).name
        if confidence is None or not name or not (folder / name).is_file():
            continue
        photos.append({"photo": (folder / name).read_bytes(), "confidence": confidence,
                       "phone_corners": entry.get("corners_found")})
    return photos


def build_report(photos: list[dict[str, Any]], *, corners: bool = True, node: str | None = None) -> dict[str, Any]:
    usable = [photo for photo in photos if photo.get("photo")]
    number, name, short_edges, unreadable_files = [], [], [], 0
    for photo in usable:
        try:
            scores = photo_scores(photo["photo"])
        except (OSError, ValueError):
            unreadable_files += 1
            continue
        readable = photo["confidence"] >= READABLE_CONFIDENCE
        number.append((scores["number_detail"], readable))
        name.append((scores["name_detail"], readable))
        short_edges.append(min(scores["width"], scores["height"]))
    phone = [str(photo.get("phone_corners")).lower() for photo in usable if photo.get("phone_corners") is not None]
    report: dict[str, Any] = {
        "photos_read": len(usable), "photos_unavailable": sum(1 for photo in photos if photo.get("unavailable")),
        "photos_not_decoded": unreadable_files, "readable_means_confidence_at_least": READABLE_CONFIDENCE,
        "number_detail": choose_limit(number), "name_detail": choose_limit(name),
        "short_edge_px": ({"min": min(short_edges), "median": statistics.median(short_edges), "max": max(short_edges),
                           "under_minimum": sum(1 for edge in short_edges if edge < MIN_SHORT_EDGE),
                           "minimum": MIN_SHORT_EDGE} if short_edges else None),
        "corners_recorded_by_phones": {"found": phone.count("true"), "not_found": phone.count("false")},
        "corners_on_kept_photos": corner_report([photo["photo"] for photo in usable], node) if corners else {"note": "SKIPPED"},
    }
    return report


def render(report: dict[str, Any]) -> str:
    lines = [json.dumps(report, indent=2, sort_keys=True), ""]
    chosen = report["number_detail"]
    if chosen.get("limit"):
        table = chosen["confusion"]
        lines += [
            f"Set PHOTO_CHECKS.numberDetailLimit to {chosen['limit']:.3f}",
            f"  readable photos:   {table['readable_sent']} sent, {table['readable_refused']} refused "
            f"({chosen['false_refusal_rate']:.1%}, cap {chosen['max_false_refusal']:.0%})",
            f"  unreadable photos: {table['unreadable_refused']} refused, {table['unreadable_sent']} sent "
            f"({chosen['unreadable_caught_rate']:.1%} caught)",
            f"  separation (AUC):  {chosen['auc']:.3f}  (0.5 = chance; below about 0.7 the score is a weak judge)",
        ]
    else:
        lines.append("No limit can be set from these photos: " + str(chosen.get("note") or "NO_LIMIT_HELPS")
                     + ". Leave numberDetailLimit as it is and say so.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--folder", type=Path, help="private folder with photos and manifest.json (offline)")
    parser.add_argument("--since", default="2026-12-01", help="kept photos of scans made on or after this date")
    parser.add_argument("--system", default=None, help="only this collectible system code")
    parser.add_argument("--limit", type=int, default=500, help="most photos to read (newest first)")
    parser.add_argument("--no-corners", action="store_true", help="skip the Node.js corner check")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 5000:
        parser.error("--limit must be between 1 and 5000")
    photos = (load_from_folder(args.folder) if args.folder
              else asyncio.run(load_from_database(args.since, args.system, args.limit)))
    print(render(build_report(photos, corners=not args.no_corners)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
