"""Branches 4 and 5, measured (overnight part 2, section B, 7 Dec 2026): a partial number plus a second signal.

A partial number is what the strip shows of a card number when no whole valid number was read:
  * a real set code (OP08, BT18, FB07, P) in the text, or
  * the card's digits: a 3-digit group, or the left part of a fraction ("019" of 019/064).
Branch 4, partial + name: the library cards carrying the name read, kept only where their number fits
  the partial; accepted when exactly one card number is left.
Branch 5, partial + picture: the library cards whose number fits the partial (at most MAX_GALLERY;
  a larger gallery is not trusted); the picture must pick one under the distinct + ORB rule.
Read-only, in the replay; nothing here is live.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

# Replay 7 Dec (#1440 first run): branch 4 never left one card and branch 5 tried 11 galleries. The name
# was looked up as a whole OCR line (it rarely is one), and a set code alone or digits alone names more
# than 30 cards. Now: candidates come from the partial number (numbers and names, no pictures, up to
# CANDIDATE_LIMIT); branch 4 keeps those whose name appears in what was read; branch 5 trusts a
# gallery of up to MAX_GALLERY pictures (measured; the grid says whether it is safe).
MAX_GALLERY = 60
CANDIDATE_LIMIT = 600

# Set codes and digits read: a card must fit both when both were read, else the one that was.
# MAX_GALLERY + 1 rows at most, enough to tell a gallery that is too large to trust.
PARTIAL_REFS_SQL = """
select distinct on (image_url) card_number, name, language, provider_id, image_url
from tcg.reference_cards
where image_url like 'https://%'
  and (cardinality($1::text[]) = 0 or split_part(upper(card_number), '-', 1) = any($1::text[]))
  and (cardinality($2::text[]) = 0
       or ltrim(split_part(split_part(upper(card_number), '/', 1), '-', 2), '0') = any($2::text[])
       or (position('-' in card_number) = 0 and ltrim(split_part(card_number, '/', 1), '0') = any($2::text[])))
order by image_url, provider_id
limit $3
"""


def extract(text: object, prefixes: Mapping[str, Sequence[int]], fits) -> dict[str, set[str]]:
    """The set codes and digit groups the strip shows (digits without leading zeros)."""
    upper = str(text or "").upper()
    codes = set()
    for token in re.findall(r"[A-Z0-9|!]{1,9}", upper):
        for prefix in prefixes:
            if len(prefix) >= 2 and len(token) >= len(prefix) and fits(token[:len(prefix)], prefix):
                codes.add(prefix)
    digits = {d.lstrip("0") or "0" for d in re.findall(r"(?<![\d/])(\d{3})(?!\d)", upper)}
    digits |= {d.lstrip("0") or "0" for d in re.findall(r"(?<!\d)(\d{1,3})\s*/\s*\d{2,3}", upper)}
    return {"codes": codes, "digits": digits}


def number_parts(number: object) -> tuple[str, str]:
    """(set code, digits without leading zeros) of a card number: "OP08-118" -> ("OP08", "118"),
    "019/064" -> ("", "19")."""
    number = str(number or "").upper()
    if "-" in number:
        code, _, rest = number.partition("-")
        digits = re.sub(r"\D", "", rest)
        return code, digits.lstrip("0") or ("0" if digits else "")
    left = number.split("/")[0]
    return "", left.lstrip("0") or ("0" if left else "")


def fits_partial(number: object, partial: Mapping[str, set[str]]) -> bool:
    code, digits = number_parts(number)
    return bool(code and code in partial["codes"]) or bool(digits and digits in partial["digits"])


def branch4(refs: Iterable[Mapping[str, Any]], partial: Mapping[str, set[str]], text: str,
            name_agrees) -> tuple[str | None, str]:
    """The one card number left among the cards fitting the partial number whose name appears in what
    was read; with the reason when there is none."""
    named = [r for r in refs if fits_partial(r.get("card_number"), partial)
             and name_agrees(text, [str(r.get("name") or "")])]
    numbers = {str(r.get("card_number") or "").upper() for r in named} - {""}
    if not numbers:
        return None, "NO_NAME_MATCH"
    if len(numbers) > 1:
        return None, f"{len(numbers)}_NUMBERS"
    return next(iter(numbers)), "ONE_CARD"


def gallery(refs: Sequence[Mapping[str, Any]], partial: Mapping[str, set[str]]) -> list[Mapping[str, Any]]:
    """The branch 5 gallery: cards that fit the partial; empty when it is too large to trust."""
    def fits(number) -> bool:
        code, digits = number_parts(number)
        code_ok, digits_ok = code in partial["codes"], digits in partial["digits"]
        # Both kinds read: a card must fit both; one kind read: that one.
        if partial["codes"] and partial["digits"]:
            return code_ok and digits_ok
        return code_ok or digits_ok
    kept = [r for r in refs if fits(r.get("card_number"))]
    return kept if 0 < len(kept) <= MAX_GALLERY else []


def gallery_reason(refs: Sequence[Mapping[str, Any]], partial: Mapping[str, set[str]]) -> str:
    kept = gallery(refs, partial)
    if kept:
        return f"GALLERY_{len(kept)}"
    return "NO_CANDIDATES" if not refs else f"TOO_MANY_{len(refs)}"


def route_grid(rows: Sequence[Mapping[str, Any]], prefix: str, accepts, right_of, margins, floors) -> dict:
    """Accepted / right / wrong of the picture over a branch's own gallery, at each threshold pair."""
    out = {}
    routes = [{k[len(prefix):]: v for k, v in r.items() if k.startswith(prefix)} for r in rows]
    routes = [route for route in routes if route.get("references")]
    for margin in margins:
        for floor in floors:
            hit = [route for route in routes if accepts(route, margin, floor, "distinct_orb")]
            right = sum(1 for route in hit if right_of(route))
            out[f"margin_{margin}_floor_{floor}"] = {"accepted": len(hit), "right": right, "wrong": len(hit) - right,
                                                     "wrong_rate": round((len(hit) - right) / len(hit), 3) if hit else None}
    return out


def tally(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, Any]:
    """Accepted / right / wrong of a branch over rows the main path left silent."""
    tried = [r for r in rows if r.get(f"{key}_number") is not None]
    right = sum(1 for r in tried if r.get(f"{key}_right"))
    return {"accepted": len(tried), "right": right, "wrong": len(tried) - right}
