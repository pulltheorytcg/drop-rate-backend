"""Recipe "card-relative cuts" (Plan 25, 11 Dec 2026; owner: "improve how it recognises the name and number"). DEV ONLY.

Today's free reader cuts its number strip and name band at fixed places in the photo (the scanner's guide). Here the
card's outline is found and the card straightened (app.card_boxes, the phone's corner rule), then the name and number
are cut where the game prints them (static/card-boxes.json) and read by the same recogniser. Two variants:

    known_game  the true game's places: an upper bound (live, the game is not known before reading)
    any_game    every place at once (name top and bottom; the bottom strip and Fusion World's number place)

No outline found: today's cuts are kept (the variant equals today), so nothing gets worse. Each variant's texts go
through today's reader logic unchanged (number snap, name agreement, accept), so only the cuts differ.

Compared with the 7 Dec "rectified" try: that found corners on a handful of blurred One Piece misses and re-read the
same fixed bands on the rectified photo; this runs on every dev scan with per-game boxes at the printed places and
reports the outline find rate apart, so a miss is either "no outline" or "outline, still unread".
"""
from __future__ import annotations

import time
from collections import Counter
from typing import Any, Callable, Mapping, Sequence

VARIANTS = ("today", "known_game", "any_game", "fixed_name", "box_strip")
# fixed_name: today's box, the game's name place. box_strip (the lead, 11 Dec): when no corners are found but the box
# finder finds the card, the photo is reframed so that card sits exactly where the scanner's guide expects it, and
# TODAY's reader (its wide strip and name band, unchanged) reads the reframed photo; otherwise today's read stands.


def reframe_to_guide(photo, box: Mapping[str, float], fill: float):
    """The photo cropped (and turned by the box's small tilt) so that the found card is the guide's card box at this
    fill: centred, ``fill`` of the width, card-shaped. Areas outside the photo are black, as the box finder's turn."""
    from PIL import Image  # noqa: PLC0415
    upright = photo.convert("RGB")
    if box.get("degrees"):
        upright = upright.rotate(-box["degrees"], resample=Image.Resampling.BICUBIC, fillcolor=(0, 0, 0))
    left, top = box["x"] * upright.width, box["y"] * upright.height
    card_w = box["w"] * upright.width
    card_h = card_w * 88 / 63                 # the guide's own card shape (the box fits 63:88 within its limit)
    width = card_w / fill
    height = card_h * 1.2                     # room above and below; card_box centres the card vertically
    frame_left = left - (width - card_w) / 2
    frame_top = top - (height - card_h) / 2
    return upright.crop((round(frame_left), round(frame_top), round(frame_left + width), round(frame_top + height)))
SMALL_SHARE = 0.45          # the card covers under this share of the photo: "small in frame"


def read_cuts(read_fn: Callable, images: Sequence) -> str:
    """The recogniser's lines for each cut, joined as one text the reader logic already understands."""
    lines = []
    for image in images:
        got, _scores, _ms = read_fn(image)
        lines.extend(str(line) for line in got)
    return " | ".join(lines)


def text_outcome(strip_text: str, name_text: str, snapped: str | None, would_accept: bool, accepted_name: str | None,
                 reads: Sequence[str], truth: Mapping[str, Any], same_number, name_agrees) -> dict[str, Any]:
    """What one set of texts gives: the number read, the name matched, and the text-accepted first card."""
    number = truth.get("truth_number")
    first_right = bool(would_accept and same_number(snapped, number)
                       and (accepted_name is None or name_agrees(accepted_name, [truth.get("truth_name")])))
    return {"number_read": any(same_number(r, number) for r in reads), "snapped_right": bool(snapped and same_number(snapped, number)),
            "name_matched": bool(truth.get("truth_name") and name_agrees(f"{name_text} | {strip_text}", [truth["truth_name"]])),
            "accepted": bool(would_accept), "first_right": first_right, "first_wrong": bool(would_accept and not first_right)}


def _table(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"scans": len(rows)}
    for variant in VARIANTS:
        have = [r["card_relative"][variant] for r in rows if (r.get("card_relative") or {}).get(variant)]
        out[variant] = {k: sum(1 for h in have if h.get(k)) for k in
                        ("number_read", "snapped_right", "name_matched", "accepted", "first_right", "first_wrong")}
    return out


def _harm(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Where a variant did worse than today on the same scan. A wrong outline shows as: a number read that today did
    not read wrong (the cut landed elsewhere), a new wrong first card, or a right first card lost."""
    out: dict[str, Any] = {}
    for variant in VARIANTS[1:]:
        pairs = [(r["card_relative"]["today"], r["card_relative"][variant]) for r in rows
                 if (r.get("card_relative") or {}).get(variant)]
        out[variant] = {"new_wrong_first": sum(1 for t, v in pairs if v.get("first_wrong") and not t.get("first_wrong")),
                        "lost_right_first": sum(1 for t, v in pairs if t.get("first_right") and not v.get("first_right")),
                        "number_lost": sum(1 for t, v in pairs if t.get("number_read") and not v.get("number_read")),
                        "snapped_elsewhere": sum(1 for t, v in pairs if v.get("accepted") and not v.get("snapped_right")
                                                 and not (t.get("accepted") and not t.get("snapped_right")))}
    return out


def _ms(values: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return {"n": 0}
    return {"n": len(ordered), "p50": round(ordered[len(ordered) // 2], 1),
            "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 1)}


def report(rows: Sequence[Mapping[str, Any]], blurred: Callable[[Mapping[str, Any]], bool | None]) -> dict[str, Any]:
    """Dev rows: each variant against today, split by small-in-frame and blur; the outline find rate by game."""
    with_cr = [r for r in rows if r.get("card_relative")]
    outline = [r["card_relative"]["outline"] for r in with_cr]
    games = sorted({r.get("game") or "?" for r in with_cr})

    def small(r):
        o = r["card_relative"]["outline"]
        return bool(o.get("found") and (o.get("share") or 1) < SMALL_SHARE)
    return {
        "scans": len(with_cr),
        "outline": {"found_strict": sum(1 for o in outline if o.get("found")),
                    "found_relaxed": sum(1 for o in outline if o.get("found_relaxed")),
                    "by_method": dict(Counter(o.get("method") or "none" for o in outline)),
                    "by_game": {g: {"scans": sum(1 for r in with_cr if (r.get("game") or "?") == g),
                                    "found": sum(1 for r in with_cr if (r.get("game") or "?") == g
                                                 and r["card_relative"]["outline"].get("found"))} for g in games},
                    "share_of_frame": dict(Counter(("small" if (o.get("share") or 1) < SMALL_SHARE else "large")
                                                   for o in outline if o.get("found"))),
                    "note": "hand-held vs flat is not recorded on a scan; small-in-frame (card under "
                            f"{SMALL_SHARE:.0%} of the photo) is its measurable stand-in"},
        "all": _table(with_cr),
        "small_in_frame": _table([r for r in with_cr if small(r)]),
        "not_small": _table([r for r in with_cr if not small(r)]),
        "blurred": _table([r for r in with_cr if blurred(r)]),
        "sharp": _table([r for r in with_cr if blurred(r) is False]),
        "by_game": {g: _table([r for r in with_cr if (r.get("game") or "?") == g]) for g in games},
        # The lead, 11 Dec: the box finder was wrong on about 7 of 41 in the page check, so split by finder and count
        # where a variant did worse than today; a wrong outline must never become a wrong answer.
        "by_finder": {m: {**_table([r for r in with_cr if (r["card_relative"]["outline"].get("method") or "none") == m]),
                          "worse_than_today": _harm([r for r in with_cr
                                                     if (r["card_relative"]["outline"].get("method") or "none") == m])}
                      for m in ("corners", "box", "none")},
        "worse_than_today": _harm(with_cr),
        "added_ms": {v: _ms([r["card_relative"].get(f"{v}_ms") for r in with_cr]) for v in VARIANTS[1:]},
    }


class Timer:
    def __init__(self):
        self.began = time.perf_counter()

    def ms(self) -> float:
        return round((time.perf_counter() - self.began) * 1000, 1)
