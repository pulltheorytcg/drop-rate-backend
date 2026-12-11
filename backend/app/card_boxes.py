"""Card-relative name and number cuts (Plan 25, 11 Dec 2026, owner: "improve how it recognises the name and number").

The free reader cuts its name and number bands at fixed places in the photo; on a hand-held card, or one small in the
frame, they land on cardboard or fingers. Here the card's outline is found (the phone's own corner rule, ported in
recognition_card_crop.find_card_corners), the card is straightened at a resolution the recogniser can read, and the
bands are cut where each game prints them (static/card-boxes.json: ONE file, shared with the bench page's close-ups).
Two finders, in order: the phone's corner rule (four real sides; it finds nothing on hand-held photos, 24-J measured
0 of 36), then the bench page's box finder (find_card_box, a port of founder-scan-bench.js findCardBox: edge profiles
at five small tilts, the strongest card-shaped set of four edges). No outline from either: None, and the caller keeps
today's fixed cuts, so nothing gets worse.

Measurement only for now (the scan bench); nothing live uses it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from .recognition_card_crop import ANALYSIS_LONG_EDGE, _perspective_coefficients, find_card_corners

BOXES_FILE = Path(__file__).resolve().parent / "static" / "card-boxes.json"
CARD_OUT = (900, 1257)              # 63 x 88 mm at about 14 px/mm: the number line is about 70 px tall
TEXT_HEIGHT = {"name": 120, "number": 110}   # each cut is enlarged to this height for the recogniser


@lru_cache(maxsize=1)
def boxes() -> dict[str, Any]:
    return json.loads(BOXES_FILE.read_text(encoding="utf-8"))


def game_key(game: str | None) -> str | None:
    """The box file's key for a game name as rows carry it (ONE_PIECE_CARD, "One Piece", "Pokemon", ...)."""
    if not game:
        return None
    table = boxes()
    if str(game) in table["games"]:
        return str(game)
    normal = re.sub(r"[^0-9a-zà-ÿ]+", " ", str(game).lower()).strip()
    return table.get("aliases", {}).get(normal)


@dataclass(frozen=True)
class Straightened:
    card: Image.Image               # the card upright at CARD_OUT
    sides_found: int                # 0-4 sides found as real edges
    share_of_frame: float           # the card's area as a share of the photo
    method: str = "corners"         # "corners" (the phone's rule) or "box" (the bench page's box finder)


CARD_ASPECT = 63 / 88
BOX_HEIGHT = 360
BOX_TILTS = (0, -2, 2, -4, 4)
# Accept limits, in step with founder-scan-bench.js findCardBox (#1540 f9a7b0ff, 11 Dec 2026): the bar is no wrong
# close-ups; on 74 kept photos these accepted 28, all right (the old 0.035 / 3.5 let through ~7 wrong boxes).
BOX_ASPECT_LIMIT = 0.0105
BOX_WEAKEST_MIN = 5.5       # degrees, as the page's canvas.rotate (clockwise on screen)


def _peaks(values: np.ndarray, lo: int, hi: int) -> list[tuple[int, float]]:
    part = values[lo:hi + 1]
    median = max(1.0, float(np.sort(part)[len(part) // 2]))
    found = []
    for i in range(lo, hi + 1):
        window = values[max(lo, i - 5):min(hi, i + 5) + 1]
        if not (window > values[i]).any():
            found.append((i, float(values[i]) / median))
    return sorted(found, key=lambda p: -p[1])[:4]


def find_card_box(photo: Image.Image) -> dict[str, float] | None:
    """The card in a photo as an upright box at a small tilt (founder-scan-bench.js findCardBox, ported 11 Dec 2026):
    edge-strength profiles (only edges running along the line counted, over the middle 40% of the other axis), the
    top four peaks per side, the combination that best fits 63:88. None unless confident."""
    scale = BOX_HEIGHT / photo.height
    width = max(40, round(photo.width * scale))
    small = photo.convert("RGB").resize((width, BOX_HEIGHT), Image.Resampling.BILINEAR)
    H, W = BOX_HEIGHT, width
    best = None
    for degrees in BOX_TILTS:
        turned = small.rotate(-degrees, resample=Image.Resampling.BILINEAR, fillcolor=(0, 0, 0)) if degrees else small
        rgb = np.asarray(turned, dtype=np.float32)
        g = rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114
        gx = (g[:-2, 2:] + 2 * g[1:-1, 2:] + g[2:, 2:]) - (g[:-2, :-2] + 2 * g[1:-1, :-2] + g[2:, :-2])
        gy = (g[2:, :-2] + 2 * g[2:, 1:-1] + g[2:, 2:]) - (g[:-2, :-2] + 2 * g[:-2, 1:-1] + g[:-2, 2:])
        ax, ay = np.abs(gx), np.abs(gy)
        ys = np.arange(1, H - 1)[:, None]
        xs = np.arange(1, W - 1)[None, :]
        col_mask = (ax > ay * 1.5) & (ys > H * 0.3) & (ys < H * 0.7)
        row_mask = (ay > ax * 1.5) & (xs > W * 0.3) & (xs < W * 0.7)
        columns, rows = np.zeros(W), np.zeros(H)
        columns[1:W - 1] = (ax * col_mask).sum(axis=0)
        rows[1:H - 1] = (ay * row_mask).sum(axis=1)
        lefts = _peaks(columns, round(W * 0.01), round(W * 0.45))
        rights = _peaks(columns, round(W * 0.55), round(W * 0.99))
        tops = _peaks(rows, round(H * 0.01), round(H * 0.45))
        bottoms = _peaks(rows, round(H * 0.55), round(H * 0.99))
        for l_at, l_s in lefts:
            for r_at, r_s in rights:
                for t_at, t_s in tops:
                    for b_at, b_s in bottoms:
                        w, h = r_at - l_at, b_at - t_at
                        if w < W * 0.3 or h < H * 0.3:
                            continue
                        aspect, weakest = w / h, min(l_s, r_s, t_s, b_s)
                        weight = (np.exp(-(((aspect - CARD_ASPECT) / 0.025) ** 2)) * (l_s + r_s + t_s + b_s)
                                  * min(1.0, weakest / 3))
                        if best is None or weight > best["weight"]:
                            best = {"weight": float(weight), "aspect": aspect, "weakest": weakest, "degrees": degrees,
                                    "x": l_at / W, "y": t_at / H, "w": w / W, "h": h / H}
    if best is None or abs(best["aspect"] - CARD_ASPECT) > BOX_ASPECT_LIMIT or best["weakest"] < BOX_WEAKEST_MIN:
        return None
    return best


def straighten(photo: Image.Image, *, relaxed: bool = False, box_fallback: bool = True) -> Straightened | None:
    """The card from the photo, upright at CARD_OUT; None when no outline is found. The phone's corner rule first
    (strict: all four sides, unless relaxed), then the box finder."""
    upright = ImageOps.exif_transpose(photo).convert("RGB")
    scale = min(1.0, ANALYSIS_LONG_EDGE / max(upright.size))
    small = upright.resize((max(1, round(upright.width * scale)), max(1, round(upright.height * scale))),
                           Image.Resampling.BILINEAR) if scale < 1 else upright
    corners, found = find_card_corners(np.asarray(small, dtype=np.float32), relaxed=relaxed)
    if corners is None:
        box = find_card_box(upright) if box_fallback else None
        if box is None:
            return None
        turned = upright.rotate(-box["degrees"], resample=Image.Resampling.BICUBIC, fillcolor=(0, 0, 0)) \
            if box["degrees"] else upright
        left, top = box["x"] * upright.width, box["y"] * upright.height
        right, bottom = left + box["w"] * upright.width, top + box["h"] * upright.height
        card = turned.crop((round(left), round(top), round(right), round(bottom))).resize(CARD_OUT, Image.Resampling.BICUBIC)
        return Straightened(card=card, sides_found=4, share_of_frame=round(box["w"] * box["h"], 3), method="box")
    full = [(x / scale, y / scale) for x, y in corners]
    if (full[1][0] - full[0][0]) > (full[3][1] - full[0][1]):   # landscape outline: turn it upright
        full = full[1:] + full[:1]
    out_w, out_h = CARD_OUT
    data = _perspective_coefficients([(0, 0), (out_w, 0), (out_w, out_h), (0, out_h)], full)
    card = upright.transform((out_w, out_h), Image.Transform.PERSPECTIVE, data, Image.Resampling.BICUBIC)
    area = 0.5 * abs(sum(full[i][0] * full[(i + 1) % 4][1] - full[(i + 1) % 4][0] * full[i][1] for i in range(4)))
    return Straightened(card=card, sides_found=found, share_of_frame=round(area / (upright.width * upright.height), 3))


def cut(card: Image.Image, box: list[float], kind: str) -> Image.Image:
    """One band of the straightened card, enlarged so its text is a sensible height for the recogniser."""
    x, y, w, h = box
    left, top = round(card.width * max(0.0, x)), round(card.height * max(0.0, y))
    right, bottom = round(card.width * min(1.0, x + w)), round(card.height * min(1.0, y + h))
    band = card.crop((left, top, max(left + 1, right), max(top + 1, bottom)))
    factor = TEXT_HEIGHT[kind] / max(1, band.height)
    return band.resize((max(1, round(band.width * factor)), TEXT_HEIGHT[kind]), Image.Resampling.LANCZOS)


def cuts_for(card: Image.Image, game: str | None) -> dict[str, list[Image.Image]]:
    """The name and number cuts: the game's own places, or every place at once when the game is not known."""
    table = boxes()
    key = game_key(game)
    spec = table["games"].get(key) if key else None
    if spec is None:
        any_game = table["any_game"]
        return {"name": [cut(card, b, "name") for b in any_game["name"]],
                "number": [cut(card, b, "number") for b in any_game["number"]]}
    numbers = [spec["number"]] + ([spec["number_older"]] if "number_older" in spec else [])
    return {"name": [cut(card, spec["name"], "name")], "number": [cut(card, b, "number") for b in numbers]}
