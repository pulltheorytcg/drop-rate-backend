"""Bench recipes R2-R6 (Fable, 8 Dec 2026): picture first, then confirm. Pure parts; scan_bench.py runs them.

R2 picture shortlist + closed-set text: the picture proposes the top K candidates; each is scored by how well ALL the
   text read on the card agrees with that candidate's own number, name and set; the top one is accepted only above a
   floor AND ahead of the best candidate with a DIFFERENT number by a margin, else silent. Card level first.
R3 R2 + a strict geometric check (ORB inliers) of the chosen candidate against its one stock picture.
R4 the printing by picture margin once the card is fixed (only at the margin dev shows 0 wrong), else version tiles.
R5 today's free reader first, R2/R3 where it is silent.
R6 the paid answer checked: flagged when our picture or our number read disagrees with it (shown as "check this").
Floors, margins and K are fitted on DEV only; the chosen recipe is scored once on TEST.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

# 12 Dec 2026 (R7c live part 2): the decision code scored in test scoring 2 now lives in ONE module,
# backend/app/r7c.py, imported here and by the live app, so the two can never drift.
from app.r7c import (  # noqa: E402,F401 - re-exported under the bench's own names
    TO_DIGIT,
    LOOKALIKE,
    WEIGHTS,
    DIGITISH,
    PREFIXED,
    FRACTION,
    STANDALONE,
    _to_digits,
    _canon_prefix,
    _number_parts,
    _strip_zeros,
    digit_distance,
    _score,
    number_agreement,
    _letters,
    _subsequence_miss,
    _letters_cached,
    _token_found,
    _windows_worth_matching,
    name_agreement,
    set_agreement,
    agreement,
    card_key,
    number_key,
    r2_decide,
)

FLOORS = tuple(round(0.30 + 0.05 * i, 2) for i in range(14))          # 0.30 .. 0.95
MARGINS = tuple(round(0.05 * i, 2) for i in range(7))                 # 0 .. 0.30
KS = (5, 10, 20)


def fit(rows: Sequence[Mapping[str, Any]], decide, grid: Iterable[tuple], right) -> dict[str, Any]:
    """The grid point with the most right answers and 0 wrong on these rows (dev); ties to the earlier point."""
    best = None
    for point in grid:
        right_n = wrong_n = 0
        for row in rows:
            chosen = decide(row, *point)
            if chosen is None:
                continue
            if right(row, chosen):
                right_n += 1
            else:
                wrong_n += 1
        if wrong_n == 0 and (best is None or right_n > best["right"]):
            best = {"point": point, "right": right_n, "wrong": 0}
    return best or {"point": None, "right": 0, "wrong": 0}


def score_once(rows: Sequence[Mapping[str, Any]], decide, point: tuple, right) -> dict[str, int]:
    out = {"scans": len(rows), "answered": 0, "right": 0, "wrong": 0}
    for row in rows:
        chosen = decide(row, *point) if point is not None else None
        if chosen is None:
            continue
        out["answered"] += 1
        out["right" if right(row, chosen) else "wrong"] += 1
    return out


def checker_for_one_piece(chosen: Mapping[str, Any]) -> str:
    """Which check carried the confirmation (for the One Piece breakdown)."""
    a = chosen["agreement"]
    parts = {"number": WEIGHTS["number"] * a["number"], "name": WEIGHTS["name"] * a["name"], "set": WEIGHTS["set"] * a["set"]}
    return max(parts, key=parts.get) if any(parts.values()) else "none"


def cross_validate(rows: Sequence[Mapping[str, Any]], decide, grid: Iterable[tuple], right, fold_of) -> dict[str, Any]:
    """Dev results as cross-validated RANGES (Fable, 8 Dec): for each dev fold, the point fitted on the other folds is
    scored on that fold. Returns each fold's held-out right / wrong / answered, their totals and ranges, and how often
    the folds chose the same point (a point that moves from fold to fold is not a finding)."""
    grid = list(grid)
    folds = sorted({fold_of(r) for r in rows})
    per_fold, points = [], []
    for fold in folds:
        train = [r for r in rows if fold_of(r) != fold]
        held = [r for r in rows if fold_of(r) == fold]
        point = fit(train, decide, grid, right)["point"]
        points.append(point)
        per_fold.append({"fold": fold, "point": point, **score_once(held, decide, point, right)})
    total = {k: sum(f[k] for f in per_fold) for k in ("scans", "answered", "right", "wrong")}
    spread = {k: [min((f[k] for f in per_fold), default=0), max((f[k] for f in per_fold), default=0)]
              for k in ("right", "wrong")}
    return {"folds": per_fold, "total_held_out": total, "range_per_fold": spread,
            "same_point_in_every_fold": len({tuple(p) if p else None for p in points}) == 1}
