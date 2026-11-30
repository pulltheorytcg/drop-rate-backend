"""UK eBay asking prices for graded copies of one exact printing.

Owner decision (29 Nov 2026): the "worth grading" marker is built on eBay,
which offers asking prices only. Everything here is therefore an ASKING
estimate. It is never stored as, mixed with, or labelled as a sold price.

A listing is used only when:
  * its title states one grader and one grade we track (PSA 10, PSA 9,
    BGS 10, BGS 10 Black Label, CGC 10), and nothing that makes the claim
    doubtful ("PSA 10?", "candidate", "ungraded", two different grades);
  * with the grading words removed, it passes the same exact-printing matcher
    the raw asking collector uses (game, language, name, collector number,
    release, treatment such as promo, first edition, alt art or parallel).

The finish is the one relaxation. Slab titles rarely say "non holo", so a
title that states no finish is accepted; a title that states a different
finish is still rejected, and a Reverse Holo card must be named as one.

Pure functions only: no database, no network.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from statistics import median
from typing import Any, Mapping, Sequence

from .reference_asking_estimator import (
    _GRADE_ASPECTS, _GRADE_RE, _comparable, _phrase, _reference_spec, _round, _text,
)

METHOD_VERSION = "EBAY_UK_GRADED_ASK_V1"
BASIS = "ASKING_PRICE_ESTIMATE"
# (grading company, grade) in the spelling inventory uses (slab_evidence.py).
TARGET_GRADES = (("PSA", "10"), ("PSA", "9"), ("BGS", "10"),
                 ("BGS", "10 BLACK LABEL"), ("CGC", "10"))
GRADERS = ("PSA", "BGS", "CGC")
ENOUGH_SELLERS = 5      # below this the evidence is shown as thin
MIN_AVERAGE_SELLERS = 3  # owner rule: 3+ sellers for an average, 1-2 as a low-confidence fallback
MAX_LISTINGS_KEPT = 6

_COMPANIES = {"psa": "PSA", "bgs": "BGS", "beckett": "BGS", "cgc": "CGC"}
_SLAB = re.compile(
    r"\b(?P<company>psa|bgs|beckett|cgc)\b[\s:#-]*"
    r"(?P<words>(?:(?:gem|mint|mt|nm|pristine|perfect|black|label)\b[\s-]*)*)"
    r"(?P<grade>10|9\.5|8\.5|[1-9])(?![\d.])(?P<range>\s*[-/]\s*\d)?", re.I)
# A raw card advertised by what it might grade is not a slab.
_HOPEFUL = re.compile(
    r"\?|\b(?:candidate|potential|contender|worthy|ready|possible|possibly|quality|chance|"
    r"ungraded|un-graded|raw|regrade|crack(?:ed)?|not\s+(?:professionally\s+)?graded|"
    r"like|comparable|equivalent|should|could|would)\b", re.I)
_GRADE_WORDS = re.compile(
    r"\b(?:psa|bgs|beckett|cgc)\b[\s:#-]*(?:(?:gem|mint|mt|nm|pristine|perfect|black|label)\b[\s-]*)*"
    r"(?:10|9\.5|8\.5|[1-9])?(?![\d.])"
    r"|\b(?:gem[\s-]*(?:mint|mt)|black\s+label|pristine|graded|slab(?:bed)?|grading|mint)\b(?:\s*10\b)?"
    r"|\bpop(?:ulation)?\s*\d+\b|\bcert(?:ificate)?\s*#?\s*\d+\b", re.I)
_STATED_FINISH = ("reverse", "holo", "holofoil", "holographic", "foil", "normal", "regular",
                  "non holo", "nonholo", "non holofoil", "nonholofoil", "non foil", "nonfoil")


def grade_key(company: str, grade: str) -> str:
    return f"{company} {grade}"


def parse_slab(row: Mapping[str, Any]) -> tuple[tuple[str, str] | None, str | None]:
    """The single grader and grade a listing states, or a rejection reason."""
    title = row.get("title")
    if not isinstance(title, str) or not title.strip():
        return None, "MISSING_TITLE"
    # eBay's own condition for a trading card: 2750 graded, 4000 ungraded.
    if str(row.get("conditionId")) == "4000":
        return None, "SELLER_SAYS_UNGRADED"
    if _HOPEFUL.search(title):
        return None, "NOT_CLEARLY_A_SLAB"
    found = set()
    for match in _SLAB.finditer(title):
        if match["range"]:
            return None, "AMBIGUOUS_GRADE"
        company = _COMPANIES[match["company"].casefold()]
        grade = match["grade"]
        words = _text(match["words"])
        folded = _text(title)
        if company == "BGS" and grade == "10" and _phrase(folded, "black label"):
            grade = "10 BLACK LABEL"
        elif company == "CGC" and grade == "10" and (
                "pristine" in words.split() or "perfect" in words.split()
                or _phrase(folded, "pristine") or _phrase(folded, "perfect")):
            grade = "PRISTINE 10"
        found.add((company, grade))
    if not found:
        return None, "NO_TRACKED_GRADER_AND_GRADE"
    if len(found) > 1:
        return None, "AMBIGUOUS_GRADE"
    slab = next(iter(found))
    if slab not in TARGET_GRADES:
        return None, "OTHER_GRADE"
    return slab, None


def ungraded_view(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """The listing with its grading words removed, for the exact-printing matcher.

    Returns None when grading words of another company remain (ACE, SGC, TAG):
    the slab is then not one of the tracked graders.
    """
    title = " ".join(_GRADE_WORDS.sub(" ", str(row.get("title") or "")).split())
    if not title or _GRADE_RE.search(_text(title)):
        return None
    view = {key: value for key, value in row.items() if key != "conditionDescriptors"}
    for container in ("localizedAspects", "localizedItemAspects"):
        values = row.get(container)
        if isinstance(values, list):
            view[container] = [value for value in values if not (
                isinstance(value, Mapping) and _text(value.get("name")) in _GRADE_ASPECTS + ("card condition", "condition"))]
    # The slab's grade replaces a raw condition; the matcher's Near Mint gate
    # is satisfied here and the grade is carried separately.
    view.update(title=title, condition="Near Mint", conditionId="4000")
    return view


def _states_finish(title: str) -> bool:
    folded = _text(title)
    return any(_phrase(folded, term) for term in _STATED_FINISH)


def _comparable_slab(row, reference, spec, now):
    slab, reason = parse_slab(row)
    if slab is None:
        return None, None, reason
    view = ungraded_view(row)
    if view is None:
        return None, None, "OTHER_GRADER_NAMED"
    comparable, reason = _comparable(view, reference, spec, now)
    if (comparable is None and reason == "FINISH_MISMATCH_OR_UNKNOWN"
            and spec["finish"] not in {"reverse", "parallel", "alt art", "manga"}
            and not _states_finish(view["title"])):
        relaxed = dict(spec, finish=None, implied_finish=spec["finish"] or spec.get("implied_finish") or "normal")
        comparable, reason = _comparable(view, reference, relaxed, now)
        if comparable is not None:
            comparable["finish_stated"] = False
    if comparable is None:
        return None, None, reason
    comparable["title"] = str(row.get("title"))
    url = row.get("itemWebUrl")
    comparable["url"] = (f"https://www.ebay.co.uk/itm/{comparable['item_id']}"
                         if comparable["item_id"].isdigit() else url if isinstance(url, str) else None)
    return slab, comparable, None


def _summary(rows: list[dict[str, Any]], rejected: Counter) -> dict[str, Any]:
    """One seller counts once (their cheapest); far-out prices are dropped."""
    by_seller: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: (r["delivered_gbp_minor"], r["item_id"])):
        if row["seller_hash"] in by_seller:
            rejected["DUPLICATE_SELLER"] += 1
        else:
            by_seller[row["seller_hash"]] = row
    kept = sorted(by_seller.values(), key=lambda r: (r["delivered_gbp_minor"], r["item_id"]))
    if len(kept) >= MIN_AVERAGE_SELLERS:
        prices = [r["delivered_gbp_minor"] for r in kept]
        centre = Decimal(str(median(prices)))
        mad = Decimal(str(median([abs(Decimal(v) - centre) for v in prices])))
        threshold = max(centre * Decimal("0.20"), mad * 3)
        inside = [r for r in kept if abs(Decimal(r["delivered_gbp_minor"]) - centre) <= threshold]
        rejected["PRICE_OUTLIER"] += len(kept) - len(inside)
        kept = inside
    prices = [r["delivered_gbp_minor"] for r in kept]
    sellers = len(kept)
    if not sellers:
        return {"status": "NONE", "asking_minor": None, "seller_count": 0, "listings": []}
    confidence = ("OK" if sellers >= ENOUGH_SELLERS else
                  "LOW" if sellers >= MIN_AVERAGE_SELLERS else "VERY_LOW")
    return {
        "status": "AVERAGE" if sellers >= MIN_AVERAGE_SELLERS else "FEW_LISTINGS",
        "asking_minor": _round(Decimal(str(median(prices)))),
        "low_minor": min(prices), "high_minor": max(prices),
        "seller_count": sellers, "confidence": confidence, "thin": sellers < ENOUGH_SELLERS,
        "includes_postage": True,
        "listings": [{"item_id": r["item_id"], "title": r["title"][:120], "url": r["url"],
                      "delivered_minor": r["delivered_gbp_minor"]} for r in kept[:MAX_LISTINGS_KEPT]],
    }


def estimate_graded_asking(reference: Mapping[str, Any], browse_rows: Sequence[Mapping[str, Any]], *,
                           observed_at: datetime) -> dict[str, Any]:
    """Asking estimates per tracked grade for one exact printing.

    ``status`` is CHECKED when the printing could be searched (even if no
    listing matched) and PRINTING_UNSUPPORTED when its identity cannot be
    matched safely; then no grade carries a price.
    """
    observed = observed_at.astimezone(timezone.utc)
    result: dict[str, Any] = {"method_version": METHOD_VERSION, "basis": BASIS, "source": "EBAY_OFFICIAL_BROWSE",
                              "status": "CHECKED", "observed_at": observed.isoformat(),
                              "rows_seen": len(browse_rows), "grades": {}, "rejections": {}}
    spec, reason = _reference_spec(reference)
    if reason or spec is None:
        result.update(status="PRINTING_UNSUPPORTED", rejections={reason: 1})
        return result
    rejected: Counter = Counter()
    by_item: dict[str, tuple[tuple[str, str], dict[str, Any]]] = {}
    for row in browse_rows:
        if not isinstance(row, Mapping):
            rejected["INVALID_ROW"] += 1
            continue
        slab, comparable, reason = _comparable_slab(row, reference, spec, observed)
        if comparable is None:
            rejected[reason or "INVALID_ROW"] += 1
        elif comparable["item_id"] in by_item:
            rejected["DUPLICATE_ITEM"] += 1
        else:
            by_item[comparable["item_id"]] = (slab, comparable)
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for slab, comparable in by_item.values():
        buckets[slab].append(comparable)
    for company, grade in TARGET_GRADES:
        result["grades"][grade_key(company, grade)] = _summary(buckets.get((company, grade), []), rejected)
    result["rejections"] = {key: value for key, value in sorted(rejected.items()) if value}
    return result
