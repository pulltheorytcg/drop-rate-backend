"""Card crop and glare-masked fingerprints, for measurement only (free-path benchmark, 4 Dec 2026).

Nothing here is used by live matching. It answers one question: do the scan
photo's fingerprints match the stored reference fingerprints better when they
are taken from the card itself (corners found, perspective straightened) and
with glare filled in, instead of from the whole uploaded photo?

* ``find_card_corners`` is a port of the phone's ``findCardCorners``
  (scanner-flow.js, photo checks pq2), run on a copy at most 400 px long.
  One relaxation, reported separately: the upload is already the scan guide's
  crop, so the card often fills it and a side shows no background outside its
  edge (the phone then finds no corners; on 4 Dec it straightened 0 of 109
  photos). ``card_crop`` therefore lets a side that was not found fall back to
  the frame's own border, and says how many sides were really found.
* ``fill_glare`` replaces clipped, colourless pixels (the phone's glare test:
  luma >= 248, chroma <= 24, slightly widened) with the average of the card
  pixels around them, so the fingerprint sees the card, not the reflection.
* ``grey_fingerprints`` is the production fingerprint
  (``recognition_images._fingerprints``: centre crops 1.0/0.92/0.84/0.76,
  each at 0 and 180 degrees, 16 x 16 difference hash) taken from a greyscale
  image, so only the input differs between variants.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from .recognition_images import _centre_crop, _dhash

ANALYSIS_LONG_EDGE = 400
CARD_OUT = (315, 440)               # 63 x 88 mm card, enough for a 17 x 16 hash
EDGE_STEP = 0.10
EDGE_INLIER_PX = 1.6
EDGE_INLIER_SHARE = 0.55
EDGE_MAX_SLOPE = 0.6
SIDE_SUPPORT = 0.6
MIN_CARD_AREA = 0.25
GLARE_LUMA = 248
GLARE_CHROMA = 24
GLARE_GROW = 2                      # px on the 400 px copy, scaled up
FILL_RADIUS_SHARE = 0.04            # neighbourhood for filling glare, share of the long edge
FRACTIONS = (1.0, 0.92, 0.84, 0.76)
# "Treat the guide crop as the card": trim this share off every side of the
# upload (the guide frame leaves a thin margin around the card), then the
# production fingerprint. No corner finding at all.
GUIDE_INSET = 0.04


@dataclass(frozen=True)
class Crop:
    image: Image.Image              # the card, upright, RGB
    sides_found: int                # 0-4 sides found as real edges
    corners: list[tuple[float, float]] | None


def _strength_lines(rgb: np.ndarray, vertical: bool, t: int, lo: int, hi: int) -> np.ndarray:
    """Edge strength across positions lo..hi on line t (|difference| two pixels either side, 0-1)."""
    if vertical:
        row = rgb[t]
        left, right = row[lo - 2:hi - 1], row[lo + 2:hi + 3]
    else:
        column = rgb[:, t]
        left, right = column[lo - 2:hi - 1], column[lo + 2:hi + 3]
    return np.abs(left - right).sum(axis=1) / 765.0


def _fit_edge_line(points: list[tuple[float, float]], sampled: int) -> dict[str, float] | None:
    n = len(points)
    needed = max(8, sampled * EDGE_INLIER_SHARE)
    if n < needed:
        return None
    pts = np.array(points, dtype=float)
    best = None
    for i in range(n):
        for offset in (n // 3, n // 2):
            a, b = pts[i], pts[(i + offset) % n]
            if a[0] == b[0]:
                continue
            slope = (b[1] - a[1]) / (b[0] - a[0])
            if abs(slope) > EDGE_MAX_SLOPE:
                continue
            intercept = a[1] - slope * a[0]
            inliers = int((np.abs(pts[:, 1] - (slope * pts[:, 0] + intercept)) <= EDGE_INLIER_PX).sum())
            if best is None or inliers > best[2]:
                best = (slope, intercept, inliers)
    if best is None or best[2] < needed:
        return None
    keep = np.abs(pts[:, 1] - (best[0] * pts[:, 0] + best[1])) <= EDGE_INLIER_PX
    t, p = pts[keep, 0], pts[keep, 1]
    m = len(t)
    denominator = m * (t * t).sum() - t.sum() ** 2
    if not denominator:
        return None
    slope = (m * (t * p).sum() - t.sum() * p.sum()) / denominator
    return {"slope": float(slope), "intercept": float((p.sum() - slope * t.sum()) / m), "share": best[2] / sampled}


def _side(rgb: np.ndarray, vertical: bool, outer_low: bool) -> dict[str, float] | None:
    height, width = rgb.shape[:2]
    along, across = (height, width) if vertical else (width, height)
    lo = 2 if outer_low else math.ceil(across * 0.55)
    hi = math.floor(across * 0.45) if outer_low else across - 3
    points, sampled = [], 0
    for t in range(math.floor(along * 0.25), math.ceil(along * 0.75) + 1, 2):
        if t >= along:
            break
        sampled += 1
        values = _strength_lines(rgb, vertical, t, lo, hi)
        peak = float(values.max()) if values.size else 0.0
        threshold = max(EDGE_STEP, peak * 0.25)
        order = range(len(values)) if outer_low else range(len(values) - 1, -1, -1)
        k = next((index for index in order if values[index] >= threshold), None)
        if k is None or (k if outer_low else len(values) - 1 - k) < 2:
            continue
        weight = total = 0.0
        step = 1 if outer_low else -1
        run = 0
        while run < 5 and 0 <= k < len(values) and values[k] >= threshold:
            weight += values[k]
            total += values[k] * (lo + k)
            k += step
            run += 1
        points.append((t + 0.5, total / weight + 0.5))
    return _fit_edge_line(points, sampled)


def _meet(upright: dict[str, float], level: dict[str, float]) -> tuple[float, float] | None:
    denominator = 1 - upright["slope"] * level["slope"]
    if abs(denominator) < 1e-6:
        return None
    x = (upright["slope"] * level["intercept"] + upright["intercept"]) / denominator
    return x, level["slope"] * x + level["intercept"]


def find_card_corners(rgb: np.ndarray, *, relaxed: bool = False) -> tuple[list[tuple[float, float]] | None, int]:
    """Corners (tl, tr, br, bl) on ``rgb`` (float array H x W x 3) and how many sides were real edges.

    Strict (``relaxed=False``) is the phone's rule: all four sides must be
    found. Relaxed lets a missing side be the frame border.
    """
    height, width = rgb.shape[:2]
    if width < 40 or height < 40:
        return None, 0
    sides = {"left": _side(rgb, True, True), "right": _side(rgb, True, False),
             "top": _side(rgb, False, True), "bottom": _side(rgb, False, False)}
    found = sum(1 for value in sides.values() if value)
    if found < 4 and not relaxed:
        return None, found
    border = {"left": {"slope": 0.0, "intercept": 0.0}, "right": {"slope": 0.0, "intercept": float(width)},
              "top": {"slope": 0.0, "intercept": 0.0}, "bottom": {"slope": 0.0, "intercept": float(height)}}
    lines = {name: value or border[name] for name, value in sides.items()}
    corners = [_meet(lines["left"], lines["top"]), _meet(lines["right"], lines["top"]),
               _meet(lines["right"], lines["bottom"]), _meet(lines["left"], lines["bottom"])]
    if any(c is None or c[0] < -1 or c[1] < -1 or c[0] > width + 1 or c[1] > height + 1 for c in corners):
        return None, found
    area = 0.5 * abs(sum(corners[i][0] * corners[(i + 1) % 4][1] - corners[(i + 1) % 4][0] * corners[i][1]
                         for i in range(4)))
    if area < MIN_CARD_AREA * width * height:
        return None, found
    return [(float(x), float(y)) for x, y in corners], found


def _perspective_coefficients(target: list[tuple[float, float]], source: list[tuple[float, float]]) -> list[float]:
    """PIL PERSPECTIVE data mapping output (target) points to input (source) points."""
    rows, values = [], []
    for (x, y), (u, v) in zip(target, source):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); values.append(u)
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y]); values.append(v)
    return [float(c) for c in np.linalg.solve(np.array(rows, float), np.array(values, float))]


def card_crop(image: Image.Image, *, relaxed: bool = True) -> Crop | None:
    """The card, straightened to CARD_OUT, or None when no card outline is found."""
    upright = ImageOps.exif_transpose(image).convert("RGB")
    scale = min(1.0, ANALYSIS_LONG_EDGE / max(upright.size))
    small = upright.resize((max(1, round(upright.width * scale)), max(1, round(upright.height * scale))),
                           Image.Resampling.BILINEAR) if scale < 1 else upright
    corners, found = find_card_corners(np.asarray(small, dtype=np.float32), relaxed=relaxed)
    if corners is None:
        return None
    full = [(x / scale, y / scale) for x, y in corners]
    out_w, out_h = CARD_OUT
    if (full[1][0] - full[0][0]) > (full[3][1] - full[0][1]):   # landscape outline: turn it upright
        full = full[1:] + full[:1]
    data = _perspective_coefficients([(0, 0), (out_w, 0), (out_w, out_h), (0, out_h)], full)
    card = upright.transform((out_w, out_h), Image.Transform.PERSPECTIVE, data, Image.Resampling.BILINEAR)
    return Crop(image=card, sides_found=found, corners=full)


def glare_mask(rgb: np.ndarray) -> np.ndarray:
    luma = rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114
    chroma = rgb.max(axis=2) - rgb.min(axis=2)
    mask = (luma >= GLARE_LUMA) & (chroma <= GLARE_CHROMA)
    grow = max(1, round(GLARE_GROW * max(rgb.shape[:2]) / ANALYSIS_LONG_EDGE))
    return _box_mean(mask.astype(np.float64), grow) > 0


def _box_mean(values: np.ndarray, radius: int) -> np.ndarray:
    padded = np.pad(values, radius + 1, mode="edge").astype(np.float64)
    integral = padded.cumsum(0).cumsum(1)
    size = 2 * radius + 1
    total = (integral[size:, size:] - integral[:-size, size:] - integral[size:, :-size] + integral[:-size, :-size])
    return total[: values.shape[0], : values.shape[1]]


def fill_glare(image: Image.Image) -> tuple[Image.Image, float]:
    """Greyscale card with glare pixels replaced by the mean of nearby non-glare pixels; and the glare share."""
    rgb = np.asarray(image.convert("RGB"), dtype=np.float32)
    grey = rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114
    mask = glare_mask(rgb)
    share = float(mask.mean())
    if not share:
        return image.convert("L"), 0.0
    keep = (~mask).astype(np.float64)
    radius = max(2, round(FILL_RADIUS_SHARE * max(grey.shape)))
    weight = _box_mean(keep, radius)
    filled_values = _box_mean(grey * keep, radius) / np.maximum(weight, 1e-6)
    fallback = float(grey[~mask].mean()) if (~mask).any() else 128.0
    filled_values = np.where(weight > 1e-3, filled_values, fallback)
    out = np.where(mask, filled_values, grey)
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8)), share


def grey_fingerprints(grey: Image.Image) -> tuple[int, ...]:
    """The production fingerprint set, taken from a greyscale image."""
    values: list[int] = []
    for fraction in FRACTIONS:
        crop = _centre_crop(grey, fraction)
        for angle in (0, 180):
            values.append(_dhash(crop.rotate(angle, expand=True) if angle else crop))
    return tuple(dict.fromkeys(values))


def variants(image: Image.Image) -> dict[str, Any]:
    """Fingerprints of one photo four ways: whole upload, glare-filled upload, card crop, glare-filled crop.

    ``timings_ms`` gives the time each way took (the crop's includes finding the card).
    """
    import time

    timings: dict[str, float] = {}
    clock = time.perf_counter
    upright = ImageOps.exif_transpose(image).convert("RGB")
    out: dict[str, Any] = {}
    began = clock()
    out["whole"] = grey_fingerprints(upright.convert("L"))
    timings["whole"] = clock() - began
    began = clock()
    filled, share = fill_glare(upright)
    out["whole_glare_filled"] = grey_fingerprints(filled)
    timings["whole_glare_filled"] = clock() - began
    out["glare_share"] = round(share, 4)
    began = clock()
    w, h = upright.size
    dx, dy = round(w * GUIDE_INSET), round(h * GUIDE_INSET)
    out["whole_inset"] = grey_fingerprints(upright.crop((dx, dy, w - dx, h - dy)).convert("L"))
    timings["whole_inset"] = clock() - began
    began = clock()
    strict = card_crop(upright, relaxed=False)
    crop = strict or card_crop(upright, relaxed=True)
    out["crop_found"] = "STRICT" if strict else ("RELAXED" if crop else "NONE")
    out["sides_found"] = crop.sides_found if crop else 0
    if crop is not None:
        out["crop"] = grey_fingerprints(crop.image.convert("L"))
        timings["crop"] = clock() - began
        began = clock()
        filled_crop, crop_share = fill_glare(crop.image)
        out["crop_glare_filled"] = grey_fingerprints(filled_crop)
        timings["crop_glare_filled"] = clock() - began + timings["crop"]
        out["crop_glare_share"] = round(crop_share, 4)
    out["timings_ms"] = {key: round(value * 1000, 1) for key, value in timings.items()}
    return out


# --- Alignment search (measurement only, 4 Dec 2026) ---
# The controlled experiment showed the 256-bit dHash loses ~75 bits to a 3% shift and 30-57 bits to
# a 2-4 degree tilt, while glare, sleeve haze and blur cost little. This searches a small grid of
# shifts and tilts so the benchmark can tell whether alignment alone closes the gap.
ALIGN_SHIFTS = (-0.03, -0.015, 0.0, 0.015, 0.03)       # share of the frame
ALIGN_ROTATIONS = (-3.0, -1.5, 0.0, 1.5, 3.0)          # degrees
ALIGN_FRACTIONS = (1.0, 0.92)
ALIGN_LONG_EDGE = 600


def alignment_grid() -> list[tuple[float, float, float]]:
    """(dx, dy, rotation) for every alignment tried, the unchanged photo first."""
    grid = [(dx, dy, rot) for rot in ALIGN_ROTATIONS for dy in ALIGN_SHIFTS for dx in ALIGN_SHIFTS]
    grid.sort(key=lambda a: (a != (0.0, 0.0, 0.0)))
    return grid


def alignment_base(image: Image.Image) -> Image.Image:
    """The photo upright, greyscale, at most ALIGN_LONG_EDGE long (hashing reduces to 17 x 16 anyway)."""
    grey = ImageOps.exif_transpose(image).convert("L")
    scale = min(1.0, ALIGN_LONG_EDGE / max(grey.size))
    if scale < 1:
        grey = grey.resize((round(grey.width * scale), round(grey.height * scale)), Image.Resampling.LANCZOS)
    return grey


def aligned_fingerprints(grey: Image.Image, dx: float, dy: float, rotation: float) -> tuple[int, ...]:
    """The fingerprint (centre crops 1.0 and 0.92, at 0 and 180 degrees) of the photo moved by (dx, dy)
    of its size and turned by ``rotation`` degrees, the uncovered edge filled with its mean grey."""
    width, height = grey.size
    fill = int(np.asarray(grey, dtype=np.float32).mean())
    turned = grey.rotate(rotation, resample=Image.Resampling.BILINEAR, fillcolor=fill) if rotation else grey
    moved = Image.new("L", (width, height), fill)
    moved.paste(turned, (round(-dx * width), round(-dy * height)))
    values: list[int] = []
    for fraction in ALIGN_FRACTIONS:
        crop = _centre_crop(moved, fraction)
        for angle in (0, 180):
            values.append(_dhash(crop.rotate(angle, expand=True) if angle else crop))
    return tuple(dict.fromkeys(values))
