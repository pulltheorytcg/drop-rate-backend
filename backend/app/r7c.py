"""R7c, the free scanner's own recipe: ONE copy, imported by the scan bench and by the live app (12 Dec 2026).

R7c passed the pre-registered test scoring 2 on 12 Dec 2026 (bench commit c1c8389; registration "v2"):
    point (k 200, floor 0.3, margin 0.05); rules 1, 2, 4 and 6; list vector_k200_u_t; today's free reader first.

Until now the recipe lived only in the bench (tools/picture_benchmark_readonly/recipes.py and vector_recipe.py). Its
decision code is moved here VERBATIM from the scored commit (the sections marked "verbatim"; tests/test_r7c_recipe.py
replays fixed inputs through it and must give exactly the decisions that the scored bench code gives). The bench
imports these names from here, so the two can never drift. Change nothing in a verbatim section without a new
pre-registration: the scored decisions depend on every line.

The live composition (decide / answer, at the end) is the bench's test path, as live scores it:
    candidates()        the reader's nearest k200 (its order and similarity), then today's text candidates (number and
                        name searches), then rule 4's union (every card carrying a cleanly read number, and every
                        printing of a cleanly read name line, in the game), each scored for agreement with ALL the text
                        read on the card; best similarity first;
    top 60 only         agreement is scored only for the reader's top TOP_SCORED (60) plus the text and union
                        candidates; a vector candidate further down keeps its similarity with no agreement
                        (vector_recipe.side_path(top_scored_only=True), the scoring-2 precondition);
    rescored()          rule 2: an OCR tail (OP06-0072 for OP06-007) counts as a near-full number match;
    r2_decide()         at (200, 0.3, 0.05): the best-agreeing candidate among the first 200, if it clears the floor
                        and leads the best candidate with a DIFFERENT number by the margin;
    rule_veto()         rules 1 (a cleanly read full number contradicts the choice) and 6 (the number must agree at
                        least by its set prefix; a name alone never confirms);
    answer()            today's free reader first; R7c only fills its silences.

Pure: no database, no network, no clock.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Callable, Iterable, Mapping, Sequence

SOURCE_COMMIT = "c1c8389"          # the bench commit test scoring 2 was run on

# --- recipes.py (bench c1c8389), verbatim ----------------------------------------------------------------------
# OCR confusions between letters and digits, and between digits that look alike on small print.
TO_DIGIT = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1", "i": "1", "S": "5",
                          "s": "5", "B": "8", "Z": "2", "z": "2", "G": "6", "g": "9"})


LOOKALIKE = {frozenset("08"), frozenset("68"), frozenset("38"), frozenset("56"), frozenset("17"), frozenset("49")}


WEIGHTS = {"number": 0.5, "name": 0.35, "set": 0.15}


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

# --- vector_recipe.py (bench c1c8389), verbatim ----------------------------------------------------------------
TOP_SCORED = 60      # (the lead, 11 Dec) live scores agreement only for the reader's top 60 + text + union candidates


# The three rules from the named dev wrongs of 746a468 (the lead, 11 Dec):
#  1 CONTRADICTION VETO: the read text holds a clean, well-formed full number (Pokémon NNN/NNN, XX00-000) and the chosen
#    card's number is not among them: abstain (Pokémon 71b6cabe: "136/187" read cleanly twice, 020/187 confirmed by
#    "last digits 020" from "020#X305X-0").
#  2 OCR TAIL: a read number that starts with a candidate's full number, with stray digits after it, is a near-full
#    match, above a one-digit-off match (One Piece c177ce1d: "OP06-0072" scored OP06-012 0.8 and OP06-007 0.25).
#  3 NAME-ONLY: a card confirmed by its name with no number read only if that name has ONE number in the game's
#    catalogue, or every same-name number is on the shortlist and the picture separates them by the margin (One Piece
#    24248231: Jewelry Bonney OP08-105 confirmed by name; the truth was OP12-118, not on the shortlist).
CLEAN_FRACTION = re.compile(r"(?<![0-9/])([0-9]{1,3})/([0-9]{2,3})(?![0-9/])")


CLEAN_PREFIXED = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}[0-9]{1,2})-([0-9]{3})(?![0-9])")


TAIL_PREFIXED = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}[0-9]{1,2})\s*[-‐–—]\s*([0-9]{4,5})(?![0-9])")


TAIL_SCORE = 0.95


NAME_ONLY_BELOW = 0.5          # a number agreement under this is "no number read" (prefix alone, or nothing)


PREFIX_ONLY = 0.25             # recipes.number_agreement's score for the set prefix alone


def norm_number(number: object) -> str | None:
    """A card number in the clean form the veto compares: "136/187" -> "136/187", "OP06-007" -> "OP06-7"."""
    text = str(number or "").upper().replace(" ", "")
    fraction = re.fullmatch(r"0*([0-9]{1,3})/0*([0-9]{2,3})", text)
    if fraction:
        return f"{int(fraction.group(1))}/{int(fraction.group(2))}"
    prefixed = re.fullmatch(r"([A-Z]{1,4}[0-9]{1,2})-0*([0-9]{1,3})", text)
    if prefixed:
        return f"{prefixed.group(1)}-{int(prefixed.group(2))}"
    return None


def clean_numbers(text: str) -> set[str]:
    out = {f"{int(m.group(1))}/{int(m.group(2))}" for m in CLEAN_FRACTION.finditer(text or "")}
    out |= {f"{m.group(1).upper()}-{int(m.group(2))}" for m in CLEAN_PREFIXED.finditer(text or "")}
    return out


def lookup_forms(clean: str) -> str:
    """A clean number as the catalogue stores it: "136/187" stays; "OP06-7" -> "OP06-007"."""
    if "/" in clean:
        return clean
    prefix, _, digits = clean.partition("-")
    return f"{prefix}-{int(digits):03d}"


def clean_name_lines(text: str, known: Callable[[str], bool], min_len: int = 4) -> list[str]:
    """Rule 4's cleanly read names: a line of the read that is, letter for letter, a catalogue name of the game."""
    out = []
    for line in str(text or "").split("|"):
        key = base_name(line)
        if len(key) >= min_len and known(key) and key not in out:
            out.append(key)
    return out


def contradicted(text: str, chosen: Mapping[str, Any]) -> bool:
    """Rule 1: clean full numbers were read, of the chosen card's kind, and none is the chosen card's."""
    mine = norm_number(chosen.get("number"))
    if mine is None:
        return False
    kind = "/" in mine
    read = {n for n in clean_numbers(text) if ("/" in n) == kind}
    return bool(read) and mine not in read


def tail_score(text: str, number: object) -> float:
    """Rule 2: a read like OP06-0072 for OP06-007 (the full number, then stray digits)."""
    mine = str(number or "").upper().replace(" ", "")
    if "-" not in mine:
        return 0.0
    prefix, _, digits = mine.partition("-")
    digits = re.sub(r"[^0-9]", "", digits)
    for m in TAIL_PREFIXED.finditer(text or ""):
        if m.group(1).upper() == prefix and digits and m.group(2).startswith(digits):
            return TAIL_SCORE
    return 0.0


def base_name(name: object) -> str:
    """A name as the catalogue repeats it across numbers: "Jewelry Bonney (118)" -> "jewelrybonney"."""
    text = re.sub(r"\s*[(（][^)）]*[)）]", "", str(name or ""))
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def name_only_ok(chosen: Mapping[str, Any], shortlist_: Sequence[Mapping[str, Any]], margin: float) -> bool:
    """Rule 3 for a name-only confirmation."""
    numbers = int(chosen.get("name_numbers") or 0)
    if numbers <= 1:
        return True
    mine = norm_number(chosen.get("number")) or str(chosen.get("number"))
    same = {}
    for c in shortlist_:
        if base_name(c.get("name")) == base_name(chosen.get("name")):
            key = norm_number(c.get("number")) or str(c.get("number"))
            same[key] = max(same.get(key, -1.0), float(c.get("sim") or 0.0))
    if len(same) < numbers:
        return False                     # a same-name card is missing from the shortlist: the picture cannot rule it out
    others = [v for k, v in same.items() if k != mine]
    return not others or float(chosen.get("sim") or 0.0) - max(others) >= margin


def candidates(nearest: Sequence[Mapping[str, Any]], url_rows: Mapping[str, Mapping[str, Any]],
               text_cands: Sequence[Mapping[str, Any]], text_sim: Callable[[str], float | None],
               agreement: Callable[[Mapping[str, Any]], Mapping[str, Any]],
               name_numbers: Callable[[Mapping[str, Any]], int] | None = None,
               union_rows: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """One scan's candidates: the reader's nearest (in its order, its similarity) and today's text candidates not among
    them (similarity from the same pinned picture model), each with its agreement score; best similarity first."""
    out, seen = [], set()
    for rank, near in enumerate(nearest):
        row = url_rows.get(str(near.get("url")))
        if row is None or near["url"] in seen:
            continue
        seen.add(near["url"])
        out.append(_compact(row, float(near.get("sim") or 0.0), rank, "vector"))
    for row in text_cands:
        url = str(row.get("image_url") or "")
        sim = text_sim(url) if url else None
        if not url or url in seen or sim is None:
            continue
        seen.add(url)
        out.append(_compact(row, sim, None, "text"))
    for row in union_rows:                 # rule 4: every card whose cleanly read number or name it carries
        url = str(row.get("image_url") or "")
        sim = text_sim(url) if url else None
        if not url or url in seen or sim is None:
            continue
        seen.add(url)
        out.append(_compact(row, sim, None, "union"))
    for c in out:
        a = agreement(c)
        c["agreement"] = {k: float(a.get(k) or 0.0) for k in ("score", "number", "name", "set")}
        c["why"] = dict(a.get("why") or {})
        if name_numbers is not None:
            c["name_numbers"] = name_numbers(c)
    return sorted(out, key=lambda c: -c["sim"])


def _compact(row: Mapping[str, Any], sim: float, rank: int | None, source: str) -> dict[str, Any]:
    return {"number": row.get("number") or row.get("card_number"), "name": row.get("name"),
            "provider_id": row.get("provider_id"), "image_url": row.get("image_url"), "set_id": row.get("set_id"),
            "system": row.get("system_code"),
            "sim": round(sim, 4), "vrank": rank, "source": source}


def shortlist(cands: Sequence[Mapping[str, Any]], k: int, union: bool = False) -> list[Mapping[str, Any]]:
    """The reader's top k plus every text candidate (and, with rule 4, every union candidate), best similarity first."""
    return [c for c in cands if c["source"] == "text" or (union and c["source"] == "union")
            or (c["vrank"] is not None and c["vrank"] < k)]


def rescored(cands: Sequence[Mapping[str, Any]], text: str, weights: Mapping[str, float]) -> list[dict[str, Any]]:
    """Rule 2 applied: a candidate's number agreement is at least its OCR-tail score; the total is recomputed."""
    out = []
    for c in cands:
        tail = tail_score(text, c.get("number"))
        a = dict(c.get("agreement") or {})
        if tail > float(a.get("number") or 0.0):
            a["number"] = tail
            a["score"] = round(sum(weights[k] * float(a.get(k) or 0.0) for k in ("number", "name", "set")), 4)
            c = {**c, "agreement": a, "why": {**(c.get("why") or {}), "number": "read with stray digits after it"}}
        out.append(c)
    return out


def rule_veto(row: Mapping[str, Any], chosen: Mapping[str, Any], shortlist_: Sequence[Mapping[str, Any]],
              margin: float, on=frozenset({1, 3})) -> str | None:
    """Rules 1 and 3 (those of them on) on a chosen card: the reason it is vetoed, or None."""
    text = str((row.get("_vector") or {}).get("text") or "")
    if 1 in on and contradicted(text, chosen):
        return "contradiction"
    if 3 in on and float((chosen.get("agreement") or {}).get("number") or 0.0) < NAME_ONLY_BELOW \
            and not name_only_ok(chosen, shortlist_, margin):
        return "name_only"
    # Rule 5 (12 Dec, the lead, after 7249026: all 4 of R7c's dev wrongs were confirmed by the name alone): a number
    # must confirm the answer; a name never does on its own.
    if 5 in on and float((chosen.get("agreement") or {}).get("number") or 0.0) < NAME_ONLY_BELOW:
        return "no_number"
    # Rule 6: the same, but the set prefix alone (0.25) is enough; the name alone (0) never is.
    if 6 in on and float((chosen.get("agreement") or {}).get("number") or 0.0) < PREFIX_ONLY:
        return "no_number"
    return None


TOP_UNSCORED = {"score": 0.0, "number": 0.0, "name": 0.0, "set": 0.0}


# --- R7c, voted game (Fable, 11 Dec, after the truth audit). Dev only until a new pre-registration. ---
# The scanner does not know the game. It votes: a cleanly read number found in exactly one game decides; else a
# cleanly read name line found in exactly one game; else the picture: each game's index gives its top VOTE_TOP
# similarities, their mean is the game's score, and the best score wins. A picture vote whose margin over the
# second game is under the threshold is UNCERTAIN: R7c then either abstains (today's answer stands, else silent) or
# searches the top two games together. Same fixed point and rules as R7c.
VOTE_TOP = 5


VOTE_MARGINS = (0.0, 0.01, 0.02, 0.03, 0.05)


def game_scores(per_game: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, float]:
    out = {}
    for game, near in per_game.items():
        sims = sorted((float(n.get("sim") or 0.0) for n in near), reverse=True)[:VOTE_TOP]
        if sims:
            out[game] = sum(sims) / len(sims)
    return out


FW, MASTERS, OP, PK = ("DRAGON_BALL_SUPER_FUSION_WORLD", "DRAGON_BALL_SUPER_MASTERS", "ONE_PIECE_CARD_GAME",
                       "POKEMON_TCG")


# v2 (lead, 11 Dec, after 08f74e6: the picture vote called 5 Fusion World scans Masters and 2 One Piece scans
# Pokemon): the set-code PREFIX of a number read, even when the whole number is not clean, and the card's own game
# words. The prefix is followed by the set's two digits; common misreads are allowed (0/O, 8/B, 5/S). "P-" promos
# exist in more than one game and never vote.
PREFIX_GAMES = (
    (re.compile(r"(?<![A-Z0-9])F[B8S5] ?[0-9]{2}(?![0-9])"), FW),
    (re.compile(r"(?<![A-Z0-9])(?:BT|8T|SD|5D|EX) ?[0-9]{2}(?![0-9])"), MASTERS),
    (re.compile(r"(?<![A-Z0-9])(?:OP|0P|ST|5T|EB|E8|PRB|PR8) ?[0-9]{2}(?![0-9])"), OP),
    (re.compile(r"(?<![0-9/])[0-9OIl]{1,3} ?/ ?[0-9OIl]{2,3}(?![0-9/])"), PK),
)


# The card's own words. Each names the games it can belong to; the vote is what they all agree on.
GAME_WORDS = (
    (("FUSIONWORLD",), {FW}),
    (("DRAGONBALL", "ドラゴンボール"), {FW, MASTERS}),
    (("ONEPIECE", "ワンピース"), {OP}),
    (("POKEMON", "POKÉMON", "NINTENDO", "GAMEFREAK", "CREATURES", "ポケモン"), {PK}),
    (("BANDAI",), {FW, MASTERS, OP, "NARUTO_BANDAI_LEGACY"}),
)


def prefix_games(text: str) -> dict[str, int]:
    """How many set-code prefixes of each game the read carries (partial numbers count)."""
    upper = str(text or "").upper()
    out: dict[str, int] = {}
    for pattern, game in PREFIX_GAMES:
        hits = len(pattern.findall(upper))
        if hits:
            out[game] = out.get(game, 0) + hits
    return out


def word_games(text: str) -> set[str] | None:
    """The games the card's own words allow (None when it says nothing about its game, or contradicts itself)."""
    squashed = re.sub(r"[\s\-·.]+", "", str(text or "").upper())
    allowed: set[str] | None = None
    for words, games in GAME_WORDS:
        if any(w in squashed for w in words):
            allowed = set(games) if allowed is None else allowed & games
    return allowed or None


def vote_game(per_game: Mapping[str, Sequence[Mapping[str, Any]]], number_games: Iterable[str],
              name_games: Iterable[str], text: str | None = None) -> dict[str, Any]:
    """The scanner's own game vote, from nothing but the photo's nearest pictures and the read text.

    In order: a clean number found in one game; (v2, with text) a set-code prefix of one game only; a clean name line
    found in one game; (v2) the card's own words when they leave one game; else the picture, among the games the
    words allow (all when they say nothing)."""
    numbers, names = sorted(set(number_games)), sorted(set(name_games))
    prefixes = prefix_games(text) if text is not None else {}
    allowed = word_games(text) if text is not None else None
    scores = game_scores(per_game)
    pool = {g: v for g, v in scores.items() if allowed is None or g in allowed} or scores
    ranked = sorted(pool, key=lambda g: -pool[g])
    picture = ranked[0] if ranked else None
    margin = (pool[ranked[0]] - pool[ranked[1]]) if len(ranked) > 1 else (1.0 if ranked else 0.0)
    if len(numbers) == 1:
        voted, by = numbers[0], "number"
    elif len(prefixes) == 1:
        voted, by = next(iter(prefixes)), "prefix"
    elif not numbers and len(names) == 1:
        voted, by = names[0], "name"
    elif allowed is not None and len(allowed & set(scores) or allowed) == 1:
        voted, by = next(iter(allowed & set(scores) or allowed)), "words"
    else:
        voted, by = picture, "picture" if allowed is None else "picture_within_words"
    top2 = [g for g in dict.fromkeys([voted, *ranked]) if g][:2]
    return {"voted": voted, "by": by, "picture_game": picture, "margin": round(margin, 4),
            "scores": {g: round(v, 4) for g, v in scores.items()}, "top2": top2,
            "number_games": numbers, "name_games": names, "prefix_games": prefixes,
            "word_games": sorted(allowed) if allowed is not None else None}


def uncertain(vote: Mapping[str, Any], threshold: float) -> bool:
    return str(vote.get("by") or "").startswith("picture") and (vote.get("voted") is None or float(vote.get("margin") or 0.0) < threshold)


def merged_nearest(per_game: Mapping[str, Sequence[Mapping[str, Any]]], games: Sequence[str], k: int) -> list[dict]:
    """The nearest of several games' indexes together, by similarity (the "search all games" fallback)."""
    pool = [dict(n) for g in games for n in per_game.get(g) or ()]
    return sorted(pool, key=lambda n: -float(n.get("sim") or 0.0))[:k]



# --- The live composition (12 Dec 2026, R7c live part 2) ------------------------------------------------------------
# The registration scored (vector_recipe.R7C_REGISTRATIONS["v2"]). Fixed; never fitted on live data.
POINT = (200, 0.3, 0.05)            # k, floor, margin
RULES = frozenset({1, 2, 4, 6})
LIST = "vector_k200_u_t"            # the reader's top 200 + text + union (rule 4), OCR-tail rescored (rule 2)
LIST_K = 200                        # the k in the list's name (vector_recipe._list_name)
REGISTRATION = "v2"


def live_agreement(text: str, memo: dict | None = None) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """candidates()'s agreement as live computes it: scored only where R7c looks (the reader's top TOP_SCORED, and
    every text and union candidate); a vector candidate further down gets no agreement (TOP_UNSCORED)."""
    memo = {} if memo is None else memo

    def score(c: Mapping[str, Any]) -> Mapping[str, Any]:
        if c["source"] != "vector" or (c["vrank"] is not None and c["vrank"] < TOP_SCORED):
            return agreement(text, c, memo)
        return dict(TOP_UNSCORED)
    return score


def r7c_list(cands: Sequence[Mapping[str, Any]], text: str) -> list[dict[str, Any]]:
    """The scored list vector_k200_u_t: shortlist (k 200, union), rule 2's rescoring, then the top-60 rule applied
    after it, exactly in the bench's order (variant_lists, then side_path(top_scored_only=True))."""
    listed = rescored(shortlist(cands, LIST_K, union=True), text, WEIGHTS)        # rules 4 and 2
    return [{**c, "agreement": dict(TOP_UNSCORED)}
            if c.get("source") == "vector" and (c.get("vrank") or 0) >= TOP_SCORED else c for c in listed]


def decide(cands: Sequence[Mapping[str, Any]], text: str) -> tuple[dict[str, Any] | None, str | None]:
    """R7c's own decision on one scan (what fills today's silences): (chosen, None), (None, veto reason) or
    (None, None) when r2_decide is silent. Same steps as vector_recipe.r7c_fixed."""
    k, floor, margin = POINT
    listed = r7c_list(cands, text)
    chosen = r2_decide(listed, k, floor, margin) if listed else None
    if chosen is None:
        return None, None
    why = rule_veto({"_vector": {"text": text}}, chosen, listed, margin, RULES)
    return (None, why) if why else (chosen, None)


def answer(today: Mapping[str, Any] | None, cands: Sequence[Mapping[str, Any]], text: str) -> dict[str, Any]:
    """Today's free reader first: its answer stands whenever it answers; R7c answers only in its silence.
    {"by": "today" | "r7c" | None, "card": the answer or None, "veto": a rule's reason when R7c's choice was vetoed}."""
    if today:
        return {"by": "today", "card": dict(today), "veto": None}
    chosen, why = decide(cands, text)
    return {"by": "r7c" if chosen is not None else None, "card": chosen, "veto": why}
