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

import re
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Iterable, Mapping, Sequence

# OCR confusions between letters and digits, and between digits that look alike on small print.
TO_DIGIT = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1", "i": "1", "S": "5",
                          "s": "5", "B": "8", "Z": "2", "z": "2", "G": "6", "g": "9"})
LOOKALIKE = {frozenset("08"), frozenset("68"), frozenset("38"), frozenset("56"), frozenset("17"), frozenset("49")}
WEIGHTS = {"number": 0.5, "name": 0.35, "set": 0.15}
FLOORS = tuple(round(0.30 + 0.05 * i, 2) for i in range(14))          # 0.30 .. 0.95
MARGINS = tuple(round(0.05 * i, 2) for i in range(7))                 # 0 .. 0.30
KS = (5, 10, 20)


DIGITISH = "0-9OoDQIl|SsBZzGg"
PREFIXED = re.compile(r"([A-Za-z0-9]{1,5})\s*[-‐–—]\s*([" + DIGITISH + r"]{1,4})")
FRACTION = re.compile(r"(?<![A-Za-z0-9])([" + DIGITISH + r"]{1,4})\s*/\s*([" + DIGITISH + r"]{1,4})")
STANDALONE = re.compile(r"(?<![A-Za-z0-9])([" + DIGITISH + r"]{3})(?![A-Za-z0-9])")


def _to_digits(text: str) -> str:
    return str(text or "").translate(TO_DIGIT)


def _canon_prefix(text: str) -> str:
    """A set prefix with letter/digit confusions folded the same way on both sides (BT18 = 8T18, OP06 = 0P06)."""
    return str(text or "").translate(TO_DIGIT).upper().translate(TO_DIGIT)


def _number_parts(number: object) -> tuple[str, str]:
    """("OP06", "119") / ("", "211/197") / ("BT18", "043")."""
    text = str(number or "").upper().replace(" ", "")
    if "-" in text:
        prefix, _, rest = text.partition("-")
        return prefix, rest
    return "", text


def _strip_zeros(text: str) -> str:
    return re.sub(r"\d+", lambda m: str(int(m.group(0))), text)


def digit_distance(a: str, b: str) -> float:
    """Edit distance on digits padded to one length; a look-alike swap (0/8, 6/8, 3/8, 5/6, 1/7, 4/9) costs half."""
    width = max(len(a), len(b))
    a, b = a.zfill(width), b.zfill(width)
    return sum(0.0 if x == y else 0.5 if frozenset((x, y)) in LOOKALIKE else 1.0 for x, y in zip(a, b))


def _score(distance: float) -> float:
    return 1.0 if distance == 0 else 0.8 if distance <= 0.5 else 0.6 if distance <= 1 else 0.0


def number_agreement(text: str, number: object) -> tuple[float, str]:
    """How well the read text agrees with a candidate's collector number: exact (1.0), one look-alike digit (0.8),
    one digit (0.6), the last three digits on their own (0.5), the set prefix alone (0.25), nothing (0)."""
    prefix, rest = _number_parts(number)
    if not rest:
        return 0.0, "candidate has no number"
    text = str(text or "")
    best, why = 0.0, "number not read"
    if prefix:
        want = re.sub(r"\D", "", rest)
        for match in PREFIXED.finditer(text):
            if _canon_prefix(match.group(1)) != _canon_prefix(prefix):
                continue
            score = _score(digit_distance(_to_digits(match.group(2)), want))
            if score > best:
                best, why = score, f"read {match.group(0).strip()}"
    elif "/" in rest:
        left, total = rest.split("/", 1)
        for match in FRACTION.finditer(text):
            if _to_digits(match.group(2)).lstrip("0") != total.lstrip("0"):
                continue
            score = _score(digit_distance(_to_digits(match.group(1)).lstrip("0"), left.lstrip("0")))
            if score > best:
                best, why = score, f"read {match.group(0).strip()}"
    else:
        for match in STANDALONE.finditer(text):
            if _to_digits(match.group(1)).lstrip("0") == rest.lstrip("0"):
                best, why = 1.0, f"read {match.group(1)}"
    digits = re.sub(r"\D", "", rest.split("/")[0])[-3:]
    if best < 0.5 and len(digits) == 3 and any(_to_digits(m.group(1)) == digits for m in STANDALONE.finditer(text)):
        best, why = 0.5, f"last digits {digits} read"
    if best < 0.25 and prefix and len(prefix) >= 3 and _canon_prefix(prefix) in _canon_prefix(text):
        best, why = 0.25, f"set prefix {prefix} read"
    return best, why


def _letters(text: str) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _subsequence_miss(needle: str, hay: str) -> int:
    """How many letters of ``hay`` are missing to read ``needle`` in order (dropped letters)."""
    j = 0
    for ch in hay:
        if j < len(needle) and needle[j] == ch:
            j += 1
    return len(needle) - j


@lru_cache(maxsize=64)
def _letters_cached(text: str) -> str:
    return _letters(text)


@lru_cache(maxsize=20000)
def _token_found(token: str, hay: str) -> float:
    """One name word against the read letters: 1 (read), 0.5 (close), 0 (not read). Cached: card names share words
    across printings and languages, and one read is scored against hundreds of candidates (11 Dec 2026)."""
    if token in hay:
        return 1.0
    window = max(len(token) + 2, 1)
    best = 0.0
    for start in _windows_worth_matching(token, hay, window):
        ratio = SequenceMatcher(None, token, hay[start:start + window]).ratio()
        if ratio > best:
            best = ratio
        if best >= 0.95:
            break
    return 1.0 if best >= 0.85 else 0.5 if best >= 0.75 else 0.0


def _windows_worth_matching(token: str, hay: str, window: int):
    """The window starts whose letters could reach a 0.75 match with the token. Shared letters (a multiset count kept
    as the window slides) bound SequenceMatcher.ratio() from above, exactly as its quick_ratio() does, and only ratios
    of 0.75 and over change the result: skipping the rest gives identical answers, fast on a long whole-card read
    (11 Dec 2026: the agreement scoring took p95 4 s per scan)."""
    from collections import Counter  # noqa: PLC0415
    need = Counter(token)
    last = max(1, len(hay) - len(token) + 1)
    have: Counter = Counter()
    shared = 0
    right = 0                       # the window is hay[start:right]
    for start in range(last):
        end = min(len(hay), start + window)
        while right < end:
            ch = hay[right]
            have[ch] += 1
            if have[ch] <= need.get(ch, 0):
                shared += 1
            right += 1
        if 2.0 * shared / (len(token) + (end - start)) >= 0.75:
            yield start
        ch = hay[start] if start < len(hay) else None
        if ch is not None and start < right:
            if have[ch] <= need.get(ch, 0):
                shared -= 1
            have[ch] -= 1


def name_agreement(text: str, name: object) -> tuple[float, str]:
    """Token overlap of the candidate's name with the read text, tolerant of dropped letters (a read like
    "MijorinNorthGalaxyWarror" agrees with "Mijorin, North Galaxy Warrior"). Compared in the name's own script."""
    tokens = [t for t in re.split(r"[^\w]+", str(name or "").casefold()) if len(t) >= 3]
    if not tokens:
        whole = _letters(name)
        return (1.0, "short name read") if whole and whole in _letters(text) else (0.0, "short name not read")
    hay = _letters_cached(text)
    if not hay:
        return 0.0, "no text"
    found = 0.0
    for token in tokens:
        found += _token_found(token, hay)
    whole = _letters(name)
    if whole and len(whole) >= 8:
        start = hay.find(whole[0])
        while start != -1:          # only starts at the name's first letter can match (same as testing every start)
            if _subsequence_miss(whole, hay[start:start + len(whole) + 4]) <= max(1, len(whole) // 10):
                return 1.0, "name read with a few letters dropped"
            start = hay.find(whole[0], start + 1)
    score = found / len(tokens)
    return round(score, 3), f"{found:g} of {len(tokens)} name words read"


def set_agreement(text: str, number: object, set_id: object) -> tuple[float, str]:
    """The candidate's set code, or its set total, printed and read."""
    view = re.sub(r"[^A-Z0-9/ ]", " ", str(text or "").upper())
    code = re.sub(r"[^A-Z0-9]", "", str(set_id or "").upper())
    if code and len(code) >= 2 and re.search(rf"(?<![A-Z0-9]){re.escape(code)}(?![A-Z0-9])", view.replace(" ", " ")):
        return 1.0, f"set code {code} read"
    rest = _number_parts(number)[1]
    if "/" in rest:
        total = rest.split("/")[1].lstrip("0")
        if total and re.search(rf"/0*{total}(?!\d)", re.sub(r"[ ]", "", _to_digits(str(text or "")).upper())):
            return 1.0, f"set total /{total} read"
    return 0.0, "set not read"


def agreement(text: str, candidate: Mapping[str, Any], memo: dict | None = None) -> dict[str, Any]:
    """memo: one dict per read text, so printings sharing a number, name or set are scored once (same answers)."""
    def cached(kind, key, compute):
        if memo is None:
            return compute()
        slot = (kind, key)
        if slot not in memo:
            memo[slot] = compute()
        return memo[slot]
    number, name, set_id = candidate.get("number"), candidate.get("name"), candidate.get("set_id")
    n, why_n = cached("number", str(number), lambda: number_agreement(text, number))
    m, why_m = cached("name", str(name), lambda: name_agreement(text, name))
    s, why_s = cached("set", (str(number), str(set_id)), lambda: set_agreement(text, number, set_id))
    total = WEIGHTS["number"] * n + WEIGHTS["name"] * m + WEIGHTS["set"] * s
    return {"score": round(total, 4), "number": n, "name": m, "set": s,
            "why": {"number": why_n, "name": why_m, "set": why_s}}


def card_key(candidate: Mapping[str, Any]) -> str:
    """A card (not a printing): its number without padding and its name."""
    prefix, rest = _number_parts(candidate.get("number"))
    return f"{_strip_zeros(prefix)}-{_strip_zeros(rest.split('/')[0])}|{_letters(candidate.get('name'))}"


def number_key(candidate: Mapping[str, Any]) -> str:
    prefix, rest = _number_parts(candidate.get("number"))
    return f"{_strip_zeros(prefix)}-{_strip_zeros(rest.split('/')[0])}"


def r2_decide(scored: Sequence[Mapping[str, Any]], k: int, floor: float, margin: float) -> dict[str, Any] | None:
    """Among the picture's top k, the best-agreeing candidate if it clears the floor and leads the best candidate
    with a DIFFERENT number by the margin; else None (silent)."""
    shortlist = list(scored[:k])
    if not shortlist:
        return None
    best = max(shortlist, key=lambda c: (c["agreement"]["score"], -shortlist.index(c)))
    others = [c["agreement"]["score"] for c in shortlist if number_key(c) != number_key(best)]
    lead = best["agreement"]["score"] - (max(others) if others else 0.0)
    if best["agreement"]["score"] >= floor and lead >= margin:
        return best
    return None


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
