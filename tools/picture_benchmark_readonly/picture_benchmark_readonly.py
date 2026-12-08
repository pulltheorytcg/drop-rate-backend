"""READ-ONLY one-off benchmark: can the picture alone name the card? (Plan 25, 4 Dec 2026)

This is NOT a production worker. It never writes card, stock, price or listing
data, and it has no option that does. It runs as a separate, stopped-between-
runs Railway job built from ``Dockerfile.picture-benchmark``; the live API
image and its memory are untouched (lead's decision, 4 Dec).

What it measures, on the kept scan photos whose card is known (the seller's
label-policy answer, else a confident AI number), by class (ordinary,
holo/foil, alternate art/parallel):

1. a small open embedding model (DINOv2 ViT-S/14, ONNX, onnxruntime on CPU):
   rank of the true card number in a fixed gallery;
2. ORB keypoints + RANSAC homography (OpenCV) re-ranking the embedding's top
   ten card numbers;
3. a diagnostic for five photos: the homography that maps the reference onto
   the photo, as shift, fill, rotation and keystone, to show the true size of
   real-capture misalignment.
4. run 3 (5 Dec): the collector number read free from the number strip cut
   out of the scanner's guide crop (not an outline finder), upscaled, read by
   RapidOCR under the game's set-code pattern, then snapped to the valid
   numbers of the name read on the card; exact, valid-after-snap and ms, by
   photo size (tonight's 2048 px captures apart) and by the truth's source.

The whole-card gradient hash was measured by #1311 (2 of 31) and is not
repeated here; its nearest wrong cards are put into the gallery as hard
negatives.

Gallery: every printing (all languages, all parallels) of each photo's true
card number, the hash index's ten nearest wrong card numbers per photo, and a
fixed random sample of the same games' reference pictures (seeded). Ranks are
against that gallery, not all 59k pictures, and the report says so.

Data access: kept photos only through ``tcg.benchmark_kept_photos`` (platform
admin + the TCG_BENCHMARK_PHOTO_OWNER_IDS allow-list; the function records its
own audit event); everything else in read-only snapshots. Reference pictures
are read from their public image URLs, as the picture indexer does. Output is
aggregate JSON on stdout. No photo key, run id or image URL is logged.

Usage:
    python picture_benchmark_readonly.py --self-test       # no database: checks the libraries work
    python picture_benchmark_readonly.py [--random-gallery 1500] [--limit 200]
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import math
import os
import random
import re
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

import numpy as np

log = logging.getLogger("picture_benchmark_readonly")

MODEL_PATH = Path(os.environ.get("TCG_PICTURE_BENCHMARK_MODEL", "/opt/models/dinov2-small.onnx"))
MODEL_SHA256 = "f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a"
EMBED_SIZE = 224
IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], np.float32)
ORB_FEATURES = 1500
ORB_LONG_EDGE = 800
ORB_RATIO = 0.8
ORB_MIN_INLIERS = 12          # fewer inliers than this is "no match"
PRINTING_SURE_INLIERS = 25    # the printing inferred from ORB within the known number
SHORTLIST_GROUPS = 10
MAX_ORB_REFERENCES = 80
HARD_NEGATIVE_GROUPS = 10
DIAGNOSTIC_PHOTOS = 5
RANDOM_SEED = 20261204
FETCH_TIMEOUT = 15.0
FETCH_CONCURRENCY = 4
USER_AGENT = "DropRate-picture-benchmark/1 (read-only)"
CLASSES = ("ordinary", "holo_foil", "alt_art_parallel")
CARD_SIZE = (630, 880)          # the card warped upright (63 x 88 mm at 10 px/mm)
CARD_MIN_AREA = 0.20            # a found card covers at least this share of the photo
CARD_ASPECT = (0.60, 0.84)      # width / height of a standard card, with slack
NUMBER_STRIP = 0.14             # bottom share of the card where collector numbers are printed
NAME_BAND = 0.20                # top share of the card (most names)
OCR_ENGINES = ("rapidocr",)     # run 2: Tesseract read 1 of 71 numbers; dropped (lead, 5 Dec)
# Run 3 (5 Dec): the photo sent is the scanner's guide crop (5:7, card-shaped), so the
# card is cut from it directly, centred, at a few fills, instead of hunting an outline
# (which found 5 of 71). Run 2's homography: the card filled 67-76% of the photo width.
GUIDE_FILLS = (1.0, 0.86, 0.72)
GUIDE_STRIP = (0.80, 1.03)      # the number band, as shares of the card's height (a little below the card too)
STRIP_UPSCALE = 2.5
SNAP_MAX_DISTANCE = 2
LARGE_PHOTO_EDGE = 2000
# Run 4 (5 Dec): large photos read worse than small (51% vs 69%). Two tests: where the
# number's text box really sits (from the whole-photo read), and the 0.86 strip scaled to
# a fixed width instead of a fixed factor (RapidOCR's detector shrinks inputs over ~2000 px).
FIXED_STRIP_WIDTH = 1600         # tonight's (4 Dec evening) captures are 1463 x 2048; older ones 1071 px wide

# Rarities printed with foil or holo treatment (One Piece and Pokemon spellings in tcg.reference_cards).
FOIL_RARITIES = {"superrare", "secretrare", "leader", "special", "sr", "sec", "l", "sp card", "spカード",
                 "treasurerare", "tr"}
FOIL_WORDS = ("holo", "ultra", "secret", "illustration", "hyper", "double rare", "shiny", "radiant", "amazing",
              "ace spec", "prism", "rainbow", "gold")

# Every statement this job sends is a read, except the allow-listed photo function (which audits itself).
READ_SQL = {
    "own_owners": "select m.owner_id from tcg.owner_memberships m where m.user_id=$1 and m.active",
    "photos": "select * from tcg.benchmark_kept_photos($1::uuid[])",
    "references": ("select system_code, provider, language, provider_id, card_number, name, rarity, finish, "
                   "image_url from tcg.reference_cards where image_url like 'https://%' "
                   "and system_code = any($1::text[])"),
    # The exact printing a seller chose, where the catalogue row is mapped to a library printing.
    "labels": ("select f.run_id, cp.name as label_name, cp.variant as label_variant, "
               "coalesce(array_agg(m.provider_id) filter (where m.provider_id is not null), '{}') as label_printings "
               "from (select distinct on (run_id) run_id, selected_catalogue_id from tcg.recognition_feedback "
               "where run_id = any($1::uuid[]) and selected_catalogue_id is not null "
               "order by run_id, created_at desc, id desc) f "
               "join tcg.catalogue_products cp on cp.id = f.selected_catalogue_id "
               "left join tcg.provider_catalogue_mappings m on m.catalogue_id = cp.id "
               "group by f.run_id, cp.name, cp.variant"),
}


def statements_are_reads(statements: Iterable[str]) -> bool:
    """True when every statement is a plain select (the job's own guard, also tested)."""
    banned = ("insert", "update", "delete", "merge", "truncate", "alter", "drop", "create", "grant", "copy")
    for sql in statements:
        words = sql.strip().lower().replace("(", " ").split()
        if not words or words[0] != "select" or any(word in banned for word in words):
            return False
    return True


# --- Pure parts (numpy only; tested in the normal test suite) ---

def is_parallel(row: Mapping[str, Any]) -> bool:
    """A parallel or alternate-art printing: One Piece '_p' ids, or the rarity/name says so."""
    provider_id = str(row.get("provider_id") or "").lower()
    words = " ".join(str(row.get(k) or "") for k in ("rarity", "finish", "name")).lower()
    return "_p" in provider_id or "parallel" in words or "alternate art" in words or "alt art" in words


def is_foil(row: Mapping[str, Any]) -> bool:
    rarity = str(row.get("rarity") or "").strip().lower()
    finish = str(row.get("finish") or "").strip().lower()
    return rarity in FOIL_RARITIES or any(word in rarity or word in finish for word in FOIL_WORDS)


def photo_class(base_rows: Sequence[Mapping[str, Any]], inferred: Mapping[str, Any] | None) -> str:
    """Class of a photo: the printing ORB found within the known number when sure, else the base printing."""
    if inferred is not None:
        if is_parallel(inferred):
            return "alt_art_parallel"
        return "holo_foil" if is_foil(inferred) else "ordinary"
    base = [r for r in base_rows if not is_parallel(r)] or list(base_rows)
    return "holo_foil" if any(is_foil(r) for r in base) else "ordinary"


def group_rank(scores: Mapping[int, float], true_group: int) -> int | None:
    """1-based rank of the true group by descending score (ties count against it); None if absent."""
    if true_group not in scores:
        return None
    mine = scores[true_group]
    return 1 + sum(1 for group, score in scores.items() if group != true_group and score >= mine)


# Collector numbers as printed: OP05-119, EB01-003, P-041, FB05-039, BT18-051, 078/066, SV5a 078/066, ST22-005.
_NUMBER = re.compile(r"\b(?:[A-Z]{1,4}\d{0,2}[A-Z]?-\d{2,3}[A-Z]?|P-\d{3}|\d{1,3}\s*/\s*\d{2,3})\b")
_OCR_FIXES = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "|": "1"})


def extract_numbers(text: str) -> list[str]:
    """Collector-number-shaped tokens in OCR text, in order, each once (also with O/0 and I/1 swapped in digits)."""
    found: list[str] = []
    cleaned = re.sub(r"[\u2010-\u2015\u2212]", "-", str(text or "")).upper()
    for match in _NUMBER.finditer(cleaned):
        token = re.sub(r"\s+", "", match.group(0))
        if token not in found:
            found.append(token)
    # Digits misread as letters after the hyphen ("OP05-1I9"): repair only the part after the hyphen.
    for match in re.finditer(r"\b([A-Z]{1,4}\d{0,2}[A-Z]?)-([0-9OIl|]{2,3})\b", cleaned):
        token = match.group(1) + "-" + match.group(2).translate(_OCR_FIXES)
        if token not in found:
            found.append(token)
    return found


# Characters OCR confuses, mapped into the class the position needs.
_TO_DIGIT = str.maketrans({"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "|": "1", "!": "1", "T": "7",
                           "Z": "2", "S": "5", "B": "8", "G": "6", "A": "4"})
_TO_LETTER = str.maketrans({"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G", "4": "A"})
_LOOSE_PREFIXED = re.compile(r"([A-Z0-9|!]{1,6})\s*[-\u2010-\u2015\u2212~=_]\s*([A-Z0-9|!]{2,4})")
_LOOSE_FRACTION = re.compile(r"([0-9OIlSBZ|]{1,3})\s*/\s*([0-9OIlSBZ|]{2,3})")


def number_shapes(numbers: Iterable[str]) -> dict[str, Any]:
    """A game's valid collector numbers as reading rules: set prefixes and their suffix lengths."""
    prefixes: dict[str, set[int]] = defaultdict(set)
    fractions = False
    for number in numbers:
        text = str(number or "").upper().strip()
        prefixed = re.fullmatch(r"([A-Z]{1,5}[0-9]{0,3}[A-Z]?)-([0-9]{2,4})[A-Z]?", text)
        if prefixed:
            prefixes[prefixed.group(1)].add(len(prefixed.group(2)))
        elif re.fullmatch(r"[0-9]{1,3}/[0-9]{2,3}", text):
            fractions = True
    return {"prefixes": {k: sorted(v) for k, v in prefixes.items()}, "fractions": fractions}


def _prefix_fits(raw: str, prefix: str) -> bool:
    """``raw`` reads as ``prefix`` once each character is put in the class (letter/digit) the prefix needs."""
    if len(raw) != len(prefix):
        return False
    for got, want in zip(raw, prefix):
        fixed = got.translate(_TO_DIGIT) if want.isdigit() else got.translate(_TO_LETTER)
        if fixed != want:
            return False
    return True


def restricted_numbers(text: str, shapes: Mapping[str, Any]) -> list[str]:
    """Collector numbers read under the game's set-code pattern: only real set prefixes, digits forced after the hyphen."""
    cleaned = str(text or "").upper().replace("\u2212", "-")
    found: list[str] = []
    prefixes = shapes.get("prefixes") or {}
    for match in _LOOSE_PREFIXED.finditer(cleaned):
        raw_prefix, raw_suffix = match.group(1), match.group(2)
        suffix = raw_suffix.translate(_TO_DIGIT)
        if not suffix.isdigit():
            continue
        # The prefix may carry stray characters in front ("XOP05"): try its endings too.
        for start in range(len(raw_prefix)):
            tail = raw_prefix[start:]
            fits = [p for p in prefixes if _prefix_fits(tail, p)]
            if fits:
                for prefix in fits:
                    for length in prefixes[prefix]:
                        if len(suffix) >= length:
                            token = f"{prefix}-{suffix[:length]}"
                            if token not in found:
                                found.append(token)
                break
    if shapes.get("fractions"):
        for match in _LOOSE_FRACTION.finditer(cleaned):
            left, right = match.group(1).translate(_TO_DIGIT), match.group(2).translate(_TO_DIGIT)
            if left.isdigit() and right.isdigit():
                token = f"{left}/{right}"
                if token not in found:
                    found.append(token)
    return found


def _edit_distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def _bare(number: str) -> str:
    return re.sub(r"[^0-9A-Z/]", "", str(number or "").upper())


def names_in_text(text: str, names_to_numbers: Mapping[str, set[str]]) -> list[str]:
    """Catalogue names (name keys) that appear in OCR text: the longest few, to keep short names from matching noise."""
    haystack = name_key(text)
    hits = [key for key in names_to_numbers
            if len(key) >= (2 if not key.isascii() else 4) and key in haystack]
    return sorted(hits, key=len, reverse=True)[:3]


def snap_number(reads: Sequence[str], valid: Iterable[str]) -> tuple[str | None, int | None]:
    """The valid number nearest to any read (edit distance, at most SNAP_MAX_DISTANCE); None when tied or too far."""
    best: dict[str, int] = {}
    valid = list(dict.fromkeys(str(v) for v in valid if v))
    for read in reads:
        for number in valid:
            distance = _edit_distance(_bare(read), _bare(number))
            if distance <= SNAP_MAX_DISTANCE and distance < best.get(number, 99):
                best[number] = distance
    if not best:
        return None, None
    low = min(best.values())
    winners = [n for n, d in best.items() if d == low]
    return (winners[0], low) if len(winners) == 1 else (None, low)


def guide_card(image, fill: float):
    """The card as the scanner's guide crop frames it: centred, ``fill`` of the photo's width, card-shaped."""
    width, height = image.size
    card_w = width * fill
    card_h = min(height, card_w * 88 / 63)
    left, top = (width - card_w) / 2, (height - card_h) / 2
    return image.crop((round(left), round(top), round(left + card_w), round(top + card_h)))


def guide_strip(image, fill: float):
    """The collector-number band of the guide-framed card, upscaled for reading."""
    from PIL import Image  # noqa: PLC0415
    width, height = image.size
    card_w = width * fill
    card_h = min(height, card_w * 88 / 63)
    left, top = (width - card_w) / 2, (height - card_h) / 2
    band = image.crop((round(left), round(top + card_h * GUIDE_STRIP[0]),
                       round(left + card_w), round(min(height, top + card_h * GUIDE_STRIP[1]))))
    return band.resize((round(band.width * STRIP_UPSCALE), round(band.height * STRIP_UPSCALE)), Image.LANCZOS)


def guide_strip_fixed(image, fill: float, width: int = FIXED_STRIP_WIDTH):
    """The same number band as ``guide_strip``, resized to a fixed width whatever the photo size."""
    from PIL import Image  # noqa: PLC0415
    band = guide_strip(image, fill)
    return band.resize((width, max(1, round(band.height * width / band.width))), Image.LANCZOS)


def number_box(boxes: Sequence[tuple[Any, str]], size: tuple[int, int], is_right) -> dict[str, float] | None:
    """Where the true number's text box sits in the photo: centre and height as shares, height in px."""
    width, height = size
    for box, text in boxes:
        if not any(is_right(n) for n in extract_numbers(text)):
            continue
        ys = [float(point[1]) for point in box]
        xs = [float(point[0]) for point in box]
        return {"y": round((min(ys) + max(ys)) / 2 / height, 3), "x": round((min(xs) + max(xs)) / 2 / width, 3),
                "h_share": round((max(ys) - min(ys)) / height, 4), "h_px": round(max(ys) - min(ys), 1)}
    return None


def position_summary(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Run 4: the number box's position and the fixed-width strip, large vs small photos."""
    def quantiles(values):
        values = sorted(values)
        if not values:
            return None
        pick = lambda q: values[min(len(values) - 1, max(0, math.ceil(q * len(values)) - 1))]  # noqa: E731
        return {"p10": pick(0.1), "p50": statistics.median(values), "p90": pick(0.9)}
    out: dict[str, Any] = {}
    for label, rows in (("large_photos", [r for r in results if (r.get("photo_long_edge") or 0) >= LARGE_PHOTO_EDGE]),
                        ("small_photos", [r for r in results if (r.get("photo_long_edge") or 0) < LARGE_PHOTO_EDGE])):
        located = [r["number_box"] for r in rows if r.get("number_box")]
        reader = [r.get("number_reader") or {} for r in rows]
        out[label] = {
            "photos": len(rows), "number_box_found": len(located),
            "y_centre": quantiles([b["y"] for b in located]), "x_centre": quantiles([b["x"] for b in located]),
            "height_px": quantiles([b["h_px"] for b in located]),
            "inside_strip_0.86": sum(1 for b in located if b.get("inside_strip")),
            "fixed_width_exact": sum(1 for r in reader if r.get("fixed_width_exact")),
            "factor_exact_0.86": sum(1 for r in reader if 0.86 in (r.get("fills_exact") or [])),
        }
    return out


def name_key(value: object) -> str:
    return re.sub(r"[^0-9a-z\u3040-\u30ff\u3400-\u9fff]", "", str(value or "").casefold())


def name_found(text: str, names: Iterable[str]) -> bool:
    """The card's name (any printing of its number) appears in the OCR text, ignoring spacing and punctuation."""
    haystack = name_key(text)
    # Kana and kanji names are short ("ナミ"); Latin ones need three characters to mean anything.
    return any(len(key) >= (2 if not key.isascii() else 3) and key in haystack for key in (name_key(n) for n in names))


def within_number_pick(scores: Mapping[str, float]) -> str | None:
    """The printing with the best score among the true number's printings (provider ids)."""
    return max(scores, key=lambda k: (scores[k], k)) if scores else None


def homography_geometry(h: np.ndarray, ref_size: tuple[int, int], photo_size: tuple[int, int]) -> dict[str, float]:
    """Where the reference card lands in the photo, as plain numbers.

    shift_x/shift_y: card centre's offset from the photo centre, as a share of the photo's width/height;
    fill_w/fill_h: card width/height as a share of the photo's; rotation_deg: tilt of the card's top edge;
    keystone_tb: top edge / bottom edge length; keystone_lr: left edge / right edge length (1.0 = square).
    """
    rw, rh = ref_size
    pw, ph = photo_size
    corners = np.array([[0, 0, 1], [rw, 0, 1], [rw, rh, 1], [0, rh, 1]], np.float64).T
    mapped = np.asarray(h, np.float64) @ corners
    pts = (mapped[:2] / mapped[2]).T            # TL, TR, BR, BL
    tl, tr, br, bl = pts
    centre = pts.mean(axis=0)
    top, bottom = np.linalg.norm(tr - tl), np.linalg.norm(br - bl)
    left, right = np.linalg.norm(bl - tl), np.linalg.norm(br - tr)
    return {
        "shift_x": round(float(centre[0] / pw - 0.5), 4), "shift_y": round(float(centre[1] / ph - 0.5), 4),
        "fill_w": round(float((top + bottom) / 2 / pw), 4), "fill_h": round(float((left + right) / 2 / ph), 4),
        "rotation_deg": round(math.degrees(math.atan2(float(tr[1] - tl[1]), float(tr[0] - tl[0]))), 2),
        "keystone_tb": round(float(top / bottom), 4) if bottom else None,
        "keystone_lr": round(float(left / right), 4) if right else None,
    }


def summarise(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Right-first and top-3 per method, overall and per class."""
    def block(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {"photos": len(rows)}
        for method in ("embedding", "orb_rerank", "embedding_crop", "orb_rerank_crop"):
            ranks = [r.get(method + "_rank") for r in rows]
            out[method] = {"right_first": sum(1 for k in ranks if k == 1),
                           "top_three": sum(1 for k in ranks if k is not None and k <= 3),
                           "top_five": sum(1 for k in ranks if k is not None and k <= 5),
                           "share_right_first": round(sum(1 for k in ranks if k == 1) / len(rows), 3) if rows else None}
        times = [r["embed_ms"] for r in rows if r.get("embed_ms") is not None]
        orb = [r["orb_ms"] for r in rows if r.get("orb_ms") is not None]
        out["embed_ms_p50"] = statistics.median(times) if times else None
        out["orb_ms_p50"] = statistics.median(orb) if orb else None
        return out

    by_class = {name: block([r for r in results if r["class"] == name]) for name in CLASSES}
    return {"total": block(results), "by_class": by_class,
            "class_from_orb_printing": sum(1 for r in results if r.get("class_source") == "ORB_PRINTING"),
            "card_crop": {"found": sum(1 for r in results if r.get("crop_found")), "photos": len(results)},
            "within_number": within_number_summary(results), "ocr": ocr_summary(results)}


def within_number_summary(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Choosing the printing among the true number's printings: exact (seller's mapped printing), kind, agreement."""
    several = [r for r in results if r.get("printings_in_number", 0) >= 2]
    exact = [r for r in several if r.get("label_printings")]
    kind = [r for r in several if r.get("label_parallel") is not None]
    sure = [r for r in several if r.get("orb_sure_printing")]
    def share(n, d):
        return round(n / d, 3) if d else None
    return {
        "photos_with_several_printings": len(several),
        "printings_per_number_p50": statistics.median([r["printings_in_number"] for r in several]) if several else None,
        "exact_truth_photos": len(exact),
        "embedding_exact": sum(1 for r in exact if r.get("embed_printing") in r["label_printings"]),
        "orb_exact": sum(1 for r in exact if r.get("orb_printing") in r["label_printings"]),
        "kind_truth_photos": len(kind),
        "embedding_kind": sum(1 for r in kind if r.get("embed_printing_parallel") == r["label_parallel"]),
        "orb_kind": sum(1 for r in kind if r.get("orb_printing_parallel") == r["label_parallel"]),
        "orb_sure_photos": len(sure),
        "embedding_agrees_with_orb_sure": sum(1 for r in sure if r.get("embed_printing") == r["orb_sure_printing"]),
        "share_embedding_agrees": share(sum(1 for r in sure if r.get("embed_printing") == r["orb_sure_printing"]), len(sure)),
    }


def ocr_summary(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Free OCR of the collector number (number strip, then whole card) and the name, per engine."""
    out: dict[str, Any] = {}
    for engine in OCR_ENGINES:
        rows = [r for r in results if (r.get("ocr") or {}).get(engine) is not None]
        def count(key):
            return sum(1 for r in rows if r["ocr"][engine].get(key))
        times = [r["ocr"][engine]["ms"] for r in rows if r["ocr"][engine].get("ms") is not None]
        out[engine] = {"photos": len(rows), "number_exact_strip": count("number_strip"),
                       "number_exact_card": count("number_card"), "number_exact_either": count("number_either"),
                       "name_found": count("name_found"),
                       "share_number_exact": round(count("number_either") / len(rows), 3) if rows else None,
                       "ms_p50": statistics.median(times) if times else None,
                       "ms_p90": sorted(times)[max(0, math.ceil(0.9 * len(times)) - 1)] if times else None}
    return out


NUMBER_READER_KEYS = ("raw_exact", "restricted_exact", "snapped_right", "snapped_wrong", "name_found", "no_read")


def number_reader_summary(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Run 3: the number read from the guide-cut strip, all photos, by photo size and by where the truth came from."""
    def block(rows):
        rows = [r["number_reader"] for r in rows if r.get("number_reader")]
        if not rows:
            return {"photos": 0}
        out: dict[str, Any] = {"photos": len(rows)}
        for key in NUMBER_READER_KEYS:
            out[key] = sum(1 for r in rows if r.get(key))
        out["share_restricted_exact"] = round(out["restricted_exact"] / len(rows), 3)
        out["share_valid_after_snap"] = round(out["snapped_right"] / len(rows), 3)
        for fill in GUIDE_FILLS:
            out[f"restricted_exact_fill_{fill}"] = sum(1 for r in rows if fill in (r.get("fills_exact") or []))
        times = [r["ms"] for r in rows if r.get("ms") is not None]
        out["ms_p50"] = statistics.median(times) if times else None
        out["ms_p90"] = sorted(times)[max(0, math.ceil(0.9 * len(times)) - 1)] if times else None
        return out
    large = [r for r in results if (r.get("photo_long_edge") or 0) >= LARGE_PHOTO_EDGE]
    small = [r for r in results if (r.get("photo_long_edge") or 0) < LARGE_PHOTO_EDGE]
    return {"all": block(results), "large_photos": block(large), "small_photos": block(small),
            "seller_answer": block([r for r in results if r.get("known_from") == "SELLER_ANSWER"]),
            "ai_confident": block([r for r in results if r.get("known_from") == "AI_CONFIDENT"])}


def gallery_rows(references: Sequence[Mapping[str, Any]], true_groups: set[int], hard_groups: set[int],
                 random_count: int, group_of_row) -> list[Mapping[str, Any]]:
    """True printings, hash-nearest wrong cards, then a seeded random sample; each picture once."""
    chosen: dict[str, Mapping[str, Any]] = {}
    others = []
    for row in references:
        group = group_of_row(row)
        if group in true_groups or group in hard_groups:
            chosen.setdefault(str(row["image_url"]), row)
        else:
            others.append(row)
    rng = random.Random(RANDOM_SEED)
    others.sort(key=lambda r: (str(r["system_code"]), str(r["provider"]), str(r["language"]), str(r["provider_id"])))
    for row in rng.sample(others, min(random_count, len(others))):
        chosen.setdefault(str(row["image_url"]), row)
    return list(chosen.values())


# --- Heavy parts (OpenCV and onnxruntime, imported only here) ---

def _cv2():
    import cv2  # noqa: PLC0415 - only the benchmark image has OpenCV
    return cv2


class Embedder:
    def __init__(self, path: Path = MODEL_PATH):
        import hashlib  # noqa: PLC0415
        import onnxruntime as ort  # noqa: PLC0415 - only the benchmark image has onnxruntime
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != MODEL_SHA256:
            raise RuntimeError("The embedding model file is not the pinned one.")
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, (os.cpu_count() or 2) - 1)
        self.session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name

    def embed(self, image) -> np.ndarray:
        rgb = image.convert("RGB").resize((EMBED_SIZE, EMBED_SIZE))
        array = (np.asarray(rgb, np.float32) / 255.0 - IMAGENET_MEAN) / IMAGENET_STD
        tensor = array.transpose(2, 0, 1)[None].astype(np.float32)
        out = self.session.run(None, {self.input: tensor})[0]
        vector = out[0, 0] if out.ndim == 3 else out[0]      # CLS token of last_hidden_state
        vector = vector.astype(np.float32)
        return vector / (np.linalg.norm(vector) or 1.0)


def orb_prepare(image) -> tuple[Any, Any, tuple[int, int]]:
    cv2 = _cv2()
    grey = np.asarray(image.convert("L"))
    scale = ORB_LONG_EDGE / max(grey.shape)
    if scale < 1:
        grey = cv2.resize(grey, (round(grey.shape[1] * scale), round(grey.shape[0] * scale)),
                          interpolation=cv2.INTER_AREA)
    keypoints, descriptors = cv2.ORB_create(ORB_FEATURES).detectAndCompute(grey, None)
    return keypoints, descriptors, (grey.shape[1], grey.shape[0])


def orb_match(reference, photo) -> tuple[int, np.ndarray | None]:
    """Inliers of the RANSAC homography mapping reference onto photo (0 when none), and the homography."""
    cv2 = _cv2()
    ref_kp, ref_desc, _ = reference
    photo_kp, photo_desc, _ = photo
    if ref_desc is None or photo_desc is None or len(ref_kp) < 8 or len(photo_kp) < 8:
        return 0, None
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(ref_desc, photo_desc, k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < ORB_RATIO * p[1].distance]
    if len(good) < 8:
        return 0, None
    src = np.float32([ref_kp[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([photo_kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    h, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    if h is None or mask is None:
        return 0, None
    return int(mask.sum()), h


def find_card(image):
    """The card warped upright (PIL image, CARD_SIZE), or None when no card-shaped outline is found."""
    from PIL import Image  # noqa: PLC0415
    cv2 = _cv2()
    rgb = np.asarray(image.convert("RGB"))
    scale = 1000 / max(rgb.shape[:2])
    small = cv2.resize(rgb, (round(rgb.shape[1] * scale), round(rgb.shape[0] * scale)), interpolation=cv2.INTER_AREA)
    grey = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), (5, 5), 0)
    edges = cv2.dilate(cv2.Canny(grey, 40, 120), np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    area = small.shape[0] * small.shape[1]
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
        if cv2.contourArea(contour) < CARD_MIN_AREA * area:
            break
        quad = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
        if len(quad) != 4:
            continue
        pts = quad.reshape(4, 2).astype(np.float32) / scale
        order = np.zeros((4, 2), np.float32)            # TL, TR, BR, BL
        sums, diffs = pts.sum(axis=1), np.diff(pts, axis=1).ravel()
        order[0], order[2] = pts[np.argmin(sums)], pts[np.argmax(sums)]
        order[1], order[3] = pts[np.argmin(diffs)], pts[np.argmax(diffs)]
        width = (np.linalg.norm(order[1] - order[0]) + np.linalg.norm(order[2] - order[3])) / 2
        height = (np.linalg.norm(order[3] - order[0]) + np.linalg.norm(order[2] - order[1])) / 2
        if not height or not CARD_ASPECT[0] <= width / height <= CARD_ASPECT[1]:
            continue
        target = np.float32([[0, 0], [CARD_SIZE[0], 0], [CARD_SIZE[0], CARD_SIZE[1]], [0, CARD_SIZE[1]]])
        warped = cv2.warpPerspective(rgb, cv2.getPerspectiveTransform(order, target), CARD_SIZE)
        return Image.fromarray(warped)
    return None


def number_strip(card):
    """The bottom band of an upright card, where the collector number is printed."""
    width, height = card.size
    return card.crop((0, round(height * (1 - NUMBER_STRIP)), width, height))


class Readers:
    """The two free OCR engines, each optional (None when it cannot load)."""

    def __init__(self):
        self.tesseract = None
        self.rapid = None
        self.last_boxes: list[tuple[Any, str]] = []   # run 4: the text boxes of the last RapidOCR read
        try:
            import pytesseract  # noqa: PLC0415 - only the benchmark image has it
            pytesseract.get_tesseract_version()
            self.tesseract = pytesseract
        except Exception:  # noqa: BLE001
            log.warning("OCR_ENGINE_UNAVAILABLE engine=tesseract")
        try:
            from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415 - PP-OCRv4 det + rec, ONNX
            # Same detector setting as the reader service (OCR_DET_LIMIT_SIDE_LEN / OCR_DET_LIMIT_TYPE),
            # so a run measures what the service does; "min" + 736 measures the old default.
            side = os.environ.get("OCR_DET_LIMIT_SIDE_LEN", "960").strip()
            kind = os.environ.get("OCR_DET_LIMIT_TYPE", "max").strip().lower()
            self.rapid = RapidOCR(det_limit_side_len=int(side) if side.isdigit() else 960,
                                  det_limit_type=kind if kind in {"max", "min"} else "max")
            log.warning("RAPIDOCR_DETECTOR side=%s type=%s", side, kind)
        except Exception:  # noqa: BLE001
            log.warning("OCR_ENGINE_UNAVAILABLE engine=rapidocr")

    def read(self, engine: str, image, *, strip: bool) -> tuple[str, float] | None:
        """(text, ms) for one image, or None when the engine is unavailable."""
        began = time.perf_counter()
        if engine == "tesseract":
            if self.tesseract is None:
                return None
            grey = image.convert("L")
            if strip:
                grey = grey.resize((grey.width * 2, grey.height * 2))
            config = "--psm 6" if strip else "--psm 11"
            text = self.tesseract.image_to_string(grey, config=config)
        else:
            if self.rapid is None:
                return None
            result, _ = self.rapid(np.asarray(image.convert("RGB")))
            self.last_boxes = [(line[0], str(line[1])) for line in (result or [])]
            text = " | ".join(str(line[1]) for line in (result or []))
        return text, (time.perf_counter() - began) * 1000


def self_test() -> dict[str, Any]:
    """No database: the pinned model loads and embeds; ORB recovers a known shift, tilt and keystone."""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    cv2 = _cv2()
    rng = np.random.default_rng(7)
    card = Image.fromarray(rng.integers(0, 255, (88 * 6, 63 * 6, 3), dtype=np.uint8)).convert("RGB")
    draw = ImageDraw.Draw(card)
    for _ in range(40):
        x, y = rng.integers(0, 330), rng.integers(0, 480)
        draw.rectangle([x, y, x + rng.integers(10, 60), y + rng.integers(10, 60)], fill=tuple(rng.integers(0, 255, 3).tolist()))
    w, h = card.size
    photo_size = (int(w * 1.15), int(h * 1.15))
    target = np.float32([[40, 30], [w + 30, 50], [w + 20, h + 40], [30, h + 25]])
    matrix = cv2.getPerspectiveTransform(np.float32([[0, 0], [w, 0], [w, h], [0, h]]), target)
    warped = Image.fromarray(cv2.warpPerspective(np.asarray(card), matrix, photo_size))
    inliers, found = orb_match(orb_prepare(card), orb_prepare(warped))
    geometry = homography_geometry(found, (w, h), photo_size) if found is not None else None
    expected = homography_geometry(matrix, (w, h), photo_size)
    embedder = Embedder()
    same = float(embedder.embed(card) @ embedder.embed(warped))
    other = float(embedder.embed(card) @ embedder.embed(Image.fromarray(rng.integers(0, 255, (528, 378, 3), dtype=np.uint8))))
    # The card finder: a plain card on a darker table, slightly turned.
    table = Image.new("RGB", (900, 1200), (60, 70, 80))
    plain = Image.new("RGB", (630, 880), (235, 230, 220))
    ImageDraw.Draw(plain).rectangle([20, 20, 610, 860], outline=(20, 20, 20), width=12)
    table.paste(plain.rotate(4, expand=True, fillcolor=(60, 70, 80)), (120, 140))
    crop = find_card(table)
    # Both OCR engines on a printed collector number.
    from PIL import ImageFont  # noqa: PLC0415
    printed = Image.new("RGB", (630, 124), (255, 255, 255))
    ImageDraw.Draw(printed).text((330, 30), "OP05-119", fill=(0, 0, 0), font=ImageFont.load_default(size=52))
    readers = Readers()
    reads = {engine: readers.read(engine, printed, strip=True) for engine in OCR_ENGINES}
    numbers = {engine: (extract_numbers(found[0]) if found else None) for engine, found in reads.items()}
    ocr_ok = any(found and "OP05-119" in found for found in numbers.values())
    # Run 3: the same number printed near the bottom of a guide-shaped photo, read from the guide strip.
    framed = Image.new("RGB", (500, 700), (255, 255, 255))
    ImageDraw.Draw(framed).text((260, 600), "OPO5-1I9", fill=(0, 0, 0), font=ImageFont.load_default(size=36))
    strip_read = readers.read("rapidocr", guide_strip(framed, 1.0), strip=True)
    guide_numbers = restricted_numbers(strip_read[0], number_shapes(["OP05-119", "OP05-001"])) if strip_read else []
    ocr_ok = ocr_ok and "OP05-119" in guide_numbers
    ok = (inliers >= ORB_MIN_INLIERS and geometry is not None
          and abs(geometry["rotation_deg"] - expected["rotation_deg"]) < 1.5 and same > other
          and crop is not None and ocr_ok)
    return {"mode": "SELF_TEST", "ok": bool(ok), "orb_inliers": inliers, "found": geometry, "expected": expected,
            "embedding_same_card": round(same, 3), "embedding_other": round(other, 3),
            "card_found": crop is not None, "ocr_numbers": numbers, "guide_strip_numbers": guide_numbers,
            "ocr_ms": {engine: (round(found[1], 1) if found else None) for engine, found in reads.items()}}


# --- The run (database, storage, outside picture reads) ---

_FETCH_OUTCOMES: dict[str, str] = {}   # url -> "HTTP_<status>" / exception type, for failures only


def fetch_failures_by_host(urls: Iterable[str], outcomes: Mapping[str, str]) -> dict[str, dict[str, int]]:
    """Failed reference-picture fetches counted by host and by what went wrong (no URLs are reported)."""
    out: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for url in urls:
        host = url.split("://", 1)[-1].split("/", 1)[0]
        out[host][outcomes.get(url, "UNKNOWN")] += 1
    return {host: dict(reasons) for host, reasons in out.items()}


async def _fetch_pictures(urls: Sequence[str]) -> dict[str, bytes]:
    import httpx  # noqa: PLC0415
    out: dict[str, bytes] = {}
    gate = asyncio.Semaphore(FETCH_CONCURRENCY)
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, headers={"User-Agent": USER_AGENT},
                                 follow_redirects=True) as client:
        async def one(url: str) -> None:
            async with gate:
                try:
                    response = await client.get(url)
                    if response.status_code == 200 and response.content:
                        out[url] = response.content
                    else:
                        _FETCH_OUTCOMES[url] = f"HTTP_{response.status_code}"
                except httpx.HTTPError as exc:
                    _FETCH_OUTCOMES[url] = type(exc).__name__
        await asyncio.gather(*(one(url) for url in urls))
    return out


async def run(random_gallery: int, limit: int) -> dict[str, Any]:
    from PIL import Image  # noqa: PLC0415
    from app import recognition_quick_index as quick_index  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import (  # noqa: PLC0415
        allowed_owner_ids, known_group, nearest_groups, policy_label)
    from app.settings import get_settings  # noqa: PLC0415

    assert statements_are_reads([READ_SQL["own_owners"], READ_SQL["references"], READ_SQL["labels"]])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor = UUID(actor_text)
    settings = get_settings()
    started = time.perf_counter()
    pool = await create_pool(settings, min_size=1, max_size=2, context="picture_benchmark_readonly",
                             application_name="picture-benchmark-readonly")
    request_id = f"picture-benchmark-readonly:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(READ_SQL["own_owners"], actor)}
        owners = sorted(allowed_owner_ids(own, settings))
        async with user_connection(pool, actor, request_id) as connection:   # the function audits itself
            photos = [policy_label(dict(r)) for r in
                      await connection.fetch(READ_SQL["photos"], [UUID(o) for o in owners])]

        known = [(row, known_group(row)) for row in photos]
        known = [(row, group, source) for row, (group, source) in known if group is not None][:limit]
        labels: dict[str, dict] = {}
        try:
            async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                for label in await connection.fetch(READ_SQL["labels"], [row["run_id"] for row, _, _ in known]):
                    labels[str(label["run_id"])] = dict(label)
        except Exception as exc:  # noqa: BLE001 - the printing truth is optional; the rest still runs
            log.warning("PRINTING_LABELS_UNAVAILABLE type=%s", type(exc).__name__)
        systems = sorted(({str(row.get("label_system") or "") for row, _, src in known if src == "SELLER_ANSWER"}
                          | _ai_systems(known)) - {""})
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            references = [dict(r) for r in await connection.fetch(READ_SQL["references"], systems)]

        # Run 3: each game's valid numbers (reading rules) and the numbers each name carries (for the snap).
        numbers_by_system: dict[str, set[str]] = defaultdict(set)
        names_by_system: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for ref in references:
            number = str(ref.get("card_number") or "").strip()
            if number:
                numbers_by_system[str(ref["system_code"])].add(number)
                key = name_key(ref.get("name"))
                if key:
                    names_by_system[str(ref["system_code"])][key].add(number)
        shapes_by_system = {system: number_shapes(numbers) for system, numbers in numbers_by_system.items()}

        async def fetch_page(after_updated_at, after_id, page_limit):
            async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                return await connection.fetch(quick_index.PAGE_SQL, after_updated_at, after_id,
                                              min(int(page_limit), quick_index.PAGE_ROWS))
        index, why = await quick_index.STORE.get(
            fetch_page, max_rows=getattr(settings, "recognition_quick_index_max_rows", quick_index.DEFAULT_MAX_ROWS),
            wait_seconds=60.0)

        def group_of_row(row: Mapping[str, Any]) -> int:
            return quick_index.card_group(row["system_code"], row["card_number"], "")

        photo_bytes: list[tuple[dict, int, str, bytes]] = []
        failures: dict[str, int] = defaultdict(int)
        hard: set[int] = set()
        for row, group, source in known:
            try:
                data = await read_kept_photo_bytes(row["object_key"], row["sha256"], row["size_bytes"])
            except PhotoUnavailable as exc:
                failures[str(exc)] += 1
                continue
            photo_bytes.append((row, group, source, data))
            stored = row.get("source_fingerprints")
            stored = json.loads(stored) if isinstance(stored, str) else stored
            hashes = tuple(int(str(v), 16) for v in (stored or []) if str(v).strip())
            if index is not None and hashes:
                hard |= {g for g, _ in nearest_groups(index, hashes, limit=HARD_NEGATIVE_GROUPS + 1) if g != group}

        true_groups = {group for _, group, _, _ in photo_bytes}
        gallery = gallery_rows(references, true_groups, hard, random_gallery, group_of_row)
        pictures = await _fetch_pictures([str(r["image_url"]) for r in gallery])
        if len(pictures) < len(gallery):
            failures["REFERENCE_PICTURE_NOT_FETCHED"] += len(gallery) - len(pictures)
            # Run 3 lost 1,201 (run 2: 5); the stored links all loaded afterwards. Which host, and how.
            failures["NOT_FETCHED_BY_HOST"] = fetch_failures_by_host(
                [str(r["image_url"]) for r in gallery if str(r["image_url"]) not in pictures], _FETCH_OUTCOMES)
        gallery = [r for r in gallery if str(r["image_url"]) in pictures]

        embedder = Embedder()
        Image.MAX_IMAGE_PIXELS = 40_000_000
        vectors, groups, kept_rows = [], [], []
        orb_cache: dict[str, Any] = {}
        for row in gallery:
            try:
                with Image.open(io.BytesIO(pictures[str(row["image_url"])])) as image:
                    image.load()
                    vectors.append(embedder.embed(image))
            except Exception:  # noqa: BLE001 - one bad picture must not stop the run
                failures["REFERENCE_PICTURE_UNREADABLE"] += 1
                continue
            groups.append(group_of_row(row))
            kept_rows.append(row)
        matrix = np.stack(vectors) if vectors else np.zeros((0, 384), np.float32)
        group_array = np.array(groups, dtype=object)
        by_group: dict[int, list[int]] = defaultdict(list)
        for position, group in enumerate(groups):
            by_group[group].append(position)

        def orb_reference(position: int):
            url = str(kept_rows[position]["image_url"])
            if url not in orb_cache:
                with Image.open(io.BytesIO(pictures[url])) as image:
                    image.load()
                    orb_cache[url] = orb_prepare(image)
            return orb_cache[url]

        def ranks_for(vector, photo_orb):
            similarity = matrix @ vector if len(matrix) else np.zeros(0)
            embed_scores: dict[int, float] = {}
            for position, score in enumerate(similarity):
                g = group_array[position]
                embed_scores[g] = max(embed_scores.get(g, -1.0), float(score))
            shortlist = sorted(embed_scores, key=embed_scores.get, reverse=True)[:SHORTLIST_GROUPS]
            began = time.perf_counter()
            orb_scores: dict[int, float] = {}
            checked = 0
            for g in shortlist:
                best = 0
                for position in by_group[g]:
                    if checked >= MAX_ORB_REFERENCES:
                        break
                    checked += 1
                    inliers, _ = orb_match(orb_reference(position), photo_orb)
                    best = max(best, inliers if inliers >= ORB_MIN_INLIERS else 0)
                # Ties on ORB fall back to the embedding order (tiny tie-breaker).
                orb_scores[g] = best + embed_scores[g] * 1e-3
            return similarity, embed_scores, orb_scores, round((time.perf_counter() - began) * 1000, 1)

        from app.recognition_games import SYSTEM_BY_GAME  # noqa: PLC0415
        readers = Readers()
        results, diagnostics = [], []
        for row, group, source, data in photo_bytes:
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                began = time.perf_counter()
                vector = embedder.embed(image)
                embed_ms = round((time.perf_counter() - began) * 1000, 1)
                photo_orb = orb_prepare(image)
                photo_size = photo_orb[2]
                card = find_card(image)
                photo = image.copy()
            similarity, embed_scores, orb_scores, orb_ms = ranks_for(vector, photo_orb)
            # (1) the same, on the card cut out of the photo (the uncropped result when no card is found)
            if card is not None:
                card_vector = embedder.embed(card)
                similarity_crop, embed_crop, orb_crop, _ = ranks_for(card_vector, orb_prepare(card))
            else:
                similarity_crop, embed_crop, orb_crop = similarity, embed_scores, orb_scores
            # The printing within the known number, from ORB, used for the class and the diagnostic.
            inferred, inferred_inliers, inferred_h, inferred_pos = None, 0, None, None
            orb_by_printing: dict[str, float] = {}
            for position in by_group.get(group, []):
                inliers, h = orb_match(orb_reference(position), photo_orb)
                printing = str(kept_rows[position]["provider_id"])
                orb_by_printing[printing] = max(orb_by_printing.get(printing, 0), inliers)
                if inliers > inferred_inliers:
                    inferred, inferred_inliers, inferred_h, inferred_pos = kept_rows[position], inliers, h, position
            sure = inferred if inferred_inliers >= PRINTING_SURE_INLIERS else None
            base_rows = [kept_rows[p] for p in by_group.get(group, [])]
            # (2) choosing the printing among the true number's printings
            embed_by_printing: dict[str, float] = {}
            for position in by_group.get(group, []):
                printing = str(kept_rows[position]["provider_id"])
                embed_by_printing[printing] = max(embed_by_printing.get(printing, -1.0), float(similarity_crop[position]))
            by_id = {str(r["provider_id"]): r for r in base_rows}
            embed_printing, orb_printing = within_number_pick(embed_by_printing), within_number_pick(orb_by_printing)
            label = labels.get(str(row["run_id"])) or {}
            label_printings = [str(p) for p in (label.get("label_printings") or []) if str(p) in by_id]
            label_parallel = (is_parallel({"name": f"{label.get('label_name') or ''} {label.get('label_variant') or ''}"})
                              if label else None)
            # (3) free OCR of the number strip and the whole card, and the name
            system = str(row.get("label_system") or SYSTEM_BY_GAME.get(str(row.get("ai_game") or "")) or "")
            names = {str(r.get("name") or "") for r in base_rows}
            upright = card if card is not None else photo
            ocr: dict[str, Any] = {}
            card_read = None
            card_boxes: list = []
            for engine in OCR_ENGINES:
                strip_read = readers.read(engine, number_strip(upright), strip=True)
                card_read = readers.read(engine, upright, strip=False)
                card_boxes = list(readers.last_boxes)
                if strip_read is None or card_read is None:
                    ocr[engine] = None
                    continue
                def hit(text):
                    return any(quick_index.card_group(system, number, "") == group for number in extract_numbers(text))
                ocr[engine] = {"number_strip": hit(strip_read[0]), "number_card": hit(card_read[0]),
                               "number_either": hit(strip_read[0]) or hit(card_read[0]),
                               "name_found": name_found(card_read[0], names),
                               "ms": round(strip_read[1], 1), "ms_card": round(card_read[1], 1)}
            # (4) run 3: the number strip cut from the guide frame, upscaled, read under the game's pattern,
            # then snapped to the valid numbers of the name read on the card.
            def right(number):
                return quick_index.card_group(system, number, "") == group
            card_text = card_read[0] if (ocr.get("rapidocr") and card_read is not None) else ""
            raw, restricted, fills_exact, reader_ms = [], [], [], 0.0
            shapes = shapes_by_system.get(system, {"prefixes": {}, "fractions": False})
            for fill in GUIDE_FILLS:
                strip_text = readers.read("rapidocr", guide_strip(photo, fill), strip=True)
                if strip_text is None:
                    continue
                reader_ms += strip_text[1]
                found_raw = extract_numbers(strip_text[0])
                found = restricted_numbers(strip_text[0], shapes)
                raw += [n for n in found_raw if n not in raw]
                restricted += [n for n in found if n not in restricted]
                if any(right(n) for n in found):
                    fills_exact.append(fill)
            fixed_read = readers.read("rapidocr", guide_strip_fixed(photo, 0.86), strip=True)
            fixed_exact = bool(fixed_read and any(right(n) for n in restricted_numbers(fixed_read[0], shapes)))
            located = None
            if card is None and ocr.get("rapidocr"):
                # The whole-photo read above ran on the photo itself: its boxes are in photo space.
                located = number_box(card_boxes, photo.size, right)
                if located is not None:
                    w, h = photo.size
                    card_h = min(h, w * 0.86 * 88 / 63)
                    top = (h - card_h) / 2
                    band = (top + card_h * GUIDE_STRIP[0], top + card_h * GUIDE_STRIP[1])
                    located["inside_strip"] = band[0] <= located["y"] * h <= band[1]
            read_names = names_in_text(card_text, names_by_system.get(system, {}))
            valid = set().union(*(names_by_system[system][k] for k in read_names)) if read_names else set()
            snapped, distance = snap_number(restricted or raw, valid) if valid else (None, None)
            if snapped is None and valid and len(valid) == 1 and not (restricted or raw):
                snapped, distance = next(iter(valid)), None          # the name alone names one number
            number_reader = {
                "raw_exact": any(right(n) for n in raw), "restricted_exact": any(right(n) for n in restricted),
                "snapped_right": bool(snapped and right(snapped)), "snapped_wrong": bool(snapped and not right(snapped)),
                "snap_distance": distance, "name_found": bool(read_names), "no_read": not (raw or restricted),
                "fills_exact": fills_exact, "ms": round(reader_ms, 1), "fixed_width_exact": fixed_exact}
            results.append({
                "number_reader": number_reader, "photo_long_edge": max(photo.size), "number_box": located,
                "class": photo_class(base_rows, sure), "class_source": "ORB_PRINTING" if sure else "BASE_PRINTING",
                "known_from": source, "true_in_gallery": group in embed_scores,
                "embedding_rank": group_rank(embed_scores, group),
                "orb_rerank_rank": group_rank(orb_scores, group) if group in orb_scores else None,
                "embedding_crop_rank": group_rank(embed_crop, group),
                "orb_rerank_crop_rank": group_rank(orb_crop, group) if group in orb_crop else None,
                "crop_found": card is not None,
                "embed_ms": embed_ms, "orb_ms": orb_ms,
                "printings_in_number": len(by_id),
                "embed_printing": embed_printing, "orb_printing": orb_printing,
                "embed_printing_parallel": is_parallel(by_id[embed_printing]) if embed_printing in by_id else None,
                "orb_printing_parallel": is_parallel(by_id[orb_printing]) if orb_printing in by_id else None,
                "orb_sure_printing": str(sure["provider_id"]) if sure is not None else None,
                "label_printings": label_printings, "label_parallel": label_parallel,
                "ocr": ocr,
            })
            if sure is not None and inferred_h is not None and len(diagnostics) < DIAGNOSTIC_PHOTOS:
                ref_size = orb_reference(inferred_pos)[2]
                diagnostics.append({"photo": len(diagnostics) + 1, "class": results[-1]["class"],
                                    "inliers": inferred_inliers,
                                    **homography_geometry(inferred_h, ref_size, photo_size)})
        return {
            "mode": "PICTURE_BENCHMARK_READ_ONLY", "kept_photos": len(photos), "photos_with_known_card": len(known),
            "photos_read": len(photo_bytes), "gallery_pictures": len(kept_rows),
            "gallery_card_numbers": len(by_group), "gallery_rule": {
                "true_card_numbers": len(true_groups), "hash_nearest_wrong_card_numbers": len(hard),
                "random_sample": random_gallery, "seed": RANDOM_SEED,
                "note": "Ranks are against this gallery, not all 59k pictures; the full library is harder."},
            "picture_index": "ready" if index is not None else why,
            "summary": summarise(results), "number_reader": number_reader_summary(results),
            "number_position": position_summary(results),
            "number_reader_rule": {"fills": GUIDE_FILLS, "strip": GUIDE_STRIP, "upscale": STRIP_UPSCALE,
                                   "snap_max_distance": SNAP_MAX_DISTANCE, "large_photo_edge": LARGE_PHOTO_EDGE,
                                   "note": "Truth is the seller's answer, else the reader's number at 0.85+ confidence."},
            "homography_diagnostic": diagnostics,
            "failures": dict(failures), "wall_clock_s": round(time.perf_counter() - started, 1),
            "model": {"name": "DINOv2 ViT-S/14 (onnx-community/dinov2-small, fp32)", "sha256": MODEL_SHA256},
            "ocr_engines": {"rapidocr": "RapidOCR 1.4.4 (PP-OCRv4 det + rec, ONNX, CPU)"},
            "printing_labels": len(labels),
            "note": "Read-only. No AI call. Wrote nothing except the photo function's own audit event.",
        }
    finally:
        await pool.close()


def _ai_systems(known: Sequence[tuple[Mapping[str, Any], int, str]]) -> set[str]:
    from app.recognition_games import SYSTEM_BY_GAME  # noqa: PLC0415
    return {SYSTEM_BY_GAME[str(row.get("ai_game"))] for row, _, source in known
            if source == "AI_CONFIDENT" and str(row.get("ai_game")) in SYSTEM_BY_GAME}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="READ-ONLY picture benchmark (embedding + ORB). Writes nothing.")
    parser.add_argument("--self-test", action="store_true", help="check the libraries and model; no database")
    parser.add_argument("--random-gallery", type=int, default=1500, help="random reference pictures in the gallery")
    parser.add_argument("--limit", type=int, default=200, help="most photos with a known card to measure")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO (the reference pictures); the job logs no URLs.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.self_test:
        report = self_test()
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "EVENT_LABELS":
        # 5 Dec 2026: read-only dry run of the event label on each One Piece "Promotion card" picture.
        import event_labels_dryrun  # noqa: PLC0415 - same folder
        report = asyncio.run(event_labels_dryrun.run())
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "VERSION_ART_REPLAY":
        # 6 Dec 2026: read-only replay of choosing the version of a card number by picture (Plan 25 (f)).
        import version_art_replay  # noqa: PLC0415 - same folder
        report = asyncio.run(version_art_replay.run(max(1, min(args.limit, version_art_replay.MAX_RUNS))))
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "OP_LOOK":
        # 7 Dec 2026 (Fable): One Piece misses and hits on current-size photos; three number routes; one private zip.
        import op_look  # noqa: PLC0415 - same folder
        report = asyncio.run(op_look.run())
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "CAPTURE_MEASURES":
        # 7 Dec 2026 (Fable step A): sharpness, tilt and card size on every current-size scan, hits vs misses.
        import capture_measures  # noqa: PLC0415 - same folder
        report = asyncio.run(capture_measures.run())
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "LIMITS_REPLAY":
        # 7 Dec 2026 (Fable S2/S3): one-digit neighbours of fraction reads; what limits the name band.
        import limits_replay  # noqa: PLC0415 - same folder
        report = asyncio.run(limits_replay.run())
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "NAME_PLACE":
        # 8 Dec 2026: where names and numbers sit on the card; a band per game; wider number cuts.
        import name_place  # noqa: PLC0415 - same folder
        report = asyncio.run(name_place.run())
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "JP_NAMES":
        # 7 Dec 2026: Japanese card names read with RapidOCR's Japanese recogniser, today's beside it.
        import jp_names  # noqa: PLC0415 - same folder
        report = asyncio.run(jp_names.run())
    elif os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "RECALL_REPLAY":
        # 6 Dec 2026: read-only recall replay of the free reader on every scan with an answer (Plan 25, step 0).
        import recall_replay  # noqa: PLC0415 - same folder
        report = asyncio.run(recall_replay.run())
    else:
        report = asyncio.run(run(max(0, min(args.random_gallery, 20000)), max(1, min(args.limit, 500))))
    print(json.dumps(report, ensure_ascii=False, default=str))
    return 0 if report.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
