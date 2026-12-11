"""Card-relative name and number cuts (Plan 25, 11 Dec 2026, owner: "improve how it recognises the name and number").

The free reader cuts its name and number bands at fixed places in the photo; on a hand-held card, or one small in the
frame, they land on cardboard or fingers. Here the card's outline is found (the phone's own corner rule, ported in
recognition_card_crop.find_card_corners), the card is straightened at a resolution the recogniser can read, and the
bands are cut where each game prints them (static/card-boxes.json: ONE file, shared with the bench page's close-ups).
No outline found: None, and the caller keeps today's fixed cuts, so nothing gets worse.

Measurement only for now (the scan bench); nothing live uses it.
"""
from __future__ import annotations

import json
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


@dataclass(frozen=True)
class Straightened:
    card: Image.Image               # the card upright at CARD_OUT
    sides_found: int                # 0-4 sides found as real edges
    share_of_frame: float           # the card's area as a share of the photo


def straighten(photo: Image.Image, *, relaxed: bool = False) -> Straightened | None:
    """The card from the photo, upright at CARD_OUT; None when no outline is found (strict: all four sides)."""
    upright = ImageOps.exif_transpose(photo).convert("RGB")
    scale = min(1.0, ANALYSIS_LONG_EDGE / max(upright.size))
    small = upright.resize((max(1, round(upright.width * scale)), max(1, round(upright.height * scale))),
                           Image.Resampling.BILINEAR) if scale < 1 else upright
    corners, found = find_card_corners(np.asarray(small, dtype=np.float32), relaxed=relaxed)
    if corners is None:
        return None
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
    spec = table["games"].get(str(game or "")) if game else None
    if spec is None:
        any_game = table["any_game"]
        return {"name": [cut(card, b, "name") for b in any_game["name"]],
                "number": [cut(card, b, "number") for b in any_game["number"]]}
    numbers = [spec["number"]] + ([spec["number_older"]] if "number_older" in spec else [])
    return {"name": [cut(card, spec["name"], "name")], "number": [cut(card, b, "number") for b in numbers]}
