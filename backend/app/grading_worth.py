"""Is a raw card worth grading? The rule, and its evidence, for owner stock.

Owner decision (29 Nov 2026): built on eBay. The graded figure is the UK eBay
ASKING average for the same grader and grade (``graded_asking``), reduced by a
setting because sellers ask more than cards sell for. It is never called, or
mixed with, a sold price.

For a raw copy worth R, a grade asking A:
    expected sale = A x (1 - asking discount)
    net           = expected sale x (1 - selling fees) - grading cost
    gain          = net - R

Bands (PSA decides; BGS and CGC are shown as evidence):
    WORTH_GRADING     PSA 10 gain >= minimum profit AND PSA 9 gain >= 0
    ONLY_IF_FLAWLESS  PSA 10 gain >= minimum profit, but a 9 loses money or
                      has no listings to judge by
    NOT_WORTH_IT      PSA 10 listings exist and the gain is below the minimum

Everything else says why there is no band. The marker only flags: it never
changes a status, a price or a listing.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping
from uuid import UUID

from .graded_asking import BASIS, ENOUGH_SELLERS, TARGET_GRADES, grade_key
from .language import clean_language

LABELS = {
    "WORTH_GRADING": "Worth grading",
    "ONLY_IF_FLAWLESS": "Grade only if flawless",
    "NOT_WORTH_IT": "Not worth grading",
    "NO_GRADED_LISTINGS": "No graded listings found",
    "NOT_CHECKED": "Grading not checked yet",
    "OUT_OF_DATE": "Grading check out of date",
    "PRINTING_UNSUPPORTED": "Check the printing",
    "RAW_VALUE_UNKNOWN": "Raw value unknown",
}
# Owner decision 19 Dec 2026: shown to sellers, so it does not name the source (BASIS keeps the code).
BASIS_LABEL = "UK asking prices for graded copies, not sold prices"
POSITIVE = ("WORTH_GRADING", "ONLY_IF_FLAWLESS")
SYSTEMS = {"Pokemon": "POKEMON_TCG", "One Piece": "ONE_PIECE_CARD_GAME",
           "Dragon Ball Super": "DRAGON_BALL_SUPER_MASTERS",
           "Dragon Ball Super Fusion World": "DRAGON_BALL_SUPER_FUSION_WORLD"}
# Early Pokémon releases printed the same card as 1st Edition, Shadowless and
# Unlimited, at very different prices.
_VINTAGE_SET = re.compile(r"\b(?:base set|jungle|fossil|team rocket|gym (?:heroes|challenge)|neo "
                          r"(?:genesis|discovery|revelation|destiny))\b", re.I)

CHECKS_SQL = """with wanted as materialized (
 select * from jsonb_to_recordset($1::jsonb) as x(catalogue_id uuid,language text)
)
select c.catalogue_id,c.language,c.status,c.checked_at,c.method_version,c.grades,
 c.rejections,c.same_number_printings
 from wanted w join tcg.graded_asking_checks c using(catalogue_id,language)"""

LOOKALIKES_SQL = """select p.id as catalogue_id,
 (select count(*)::integer from tcg.catalogue_products o
   where o.product_type='CARD' and o.game=p.game and o.id<>p.id and lower(o.name)=lower(p.name)
    and upper(regexp_replace(coalesce(o.card_number,''),'[^A-Za-z0-9]','','g'))
       =upper(regexp_replace(coalesce(p.card_number,''),'[^A-Za-z0-9]','','g'))) as catalogue_lookalikes
 from tcg.catalogue_products p where p.id=any($1::uuid[])"""


def policy_from(settings) -> dict[str, int]:
    return {
        "grading_cost_minor": int(getattr(settings, "grading_cost_minor", 3800)),
        "selling_fee_bps": int(getattr(settings, "grading_selling_fee_bps", 1300)),
        "asking_discount_bps": int(getattr(settings, "grading_asking_discount_bps", 1500)),
        "min_profit_minor": int(getattr(settings, "grading_min_profit_minor", 4000)),
        "stale_days": int(getattr(settings, "grading_stale_days", 14)),
    }


def _text(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def eligible(item: Mapping[str, Any]) -> bool:
    """Raw single cards in Near Mint or unrecorded condition, in a supported game."""
    return bool(item.get("product_type") == "CARD" and item.get("game") in SYSTEMS
                and not _text(item.get("grading_company")) and not _text(item.get("grade"))
                and not _text(item.get("seal_status"))
                and _text(item.get("condition")) in {"", "near mint"}
                and item_language(item) in {"English", "Japanese"} and item.get("catalogue_id"))


def item_language(item: Mapping[str, Any]) -> str | None:
    return clean_language(item.get("language")) or clean_language(item.get("catalogue_language"))


def _pence(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def grade_outcome(asking_minor: int, raw_minor: int | None, policy: Mapping[str, int]) -> dict[str, int | None]:
    expected = Decimal(asking_minor) * (Decimal(10000 - policy["asking_discount_bps"]) / Decimal(10000))
    net = expected * (Decimal(10000 - policy["selling_fee_bps"]) / Decimal(10000)) - policy["grading_cost_minor"]
    return {"expected_sale_minor": _pence(expected), "net_minor": _pence(net),
            "gain_minor": None if raw_minor is None else _pence(net) - raw_minor}


def _time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def raw_value(item: Mapping[str, Any]) -> tuple[int | None, str | None]:
    """What the copy is worth raw: the shown Market Value, else the owner's Store Price."""
    value = item.get("market_value_minor")
    if type(value) is int and value > 0:
        label = (item.get("reference_value") or {}).get("label") if isinstance(item.get("reference_value"), Mapping) else None
        return value, label or "Market Value"
    price = item.get("store_price_minor")
    if type(price) is int and price > 0:
        return price, "Your Store Price"
    return None, None


def check_printing(item: Mapping[str, Any], check: Mapping[str, Any], lookalikes: int) -> dict[str, Any] | None:
    reasons = []
    if int(check.get("same_number_printings") or 1) > 1:
        reasons.append("this collector number was also printed as a parallel, alternate art or in another language")
    if lookalikes > 0:
        reasons.append("the catalogue holds another version with the same name and number")
    if item.get("game") == "Pokemon" and _VINTAGE_SET.search(str(item.get("set_name") or "")):
        reasons.append("early Pokémon sets exist as 1st Edition, Shadowless and Unlimited")
    if not reasons:
        return None
    return {"label": "Check the printing",
            "reason": "Look-alike versions can sell for very different prices: " + "; ".join(reasons)
                      + ". Confirm which one you hold before sending it."}


def grading_check(item: Mapping[str, Any], check: Mapping[str, Any] | None, policy: Mapping[str, int], *,
                  now: datetime, lookalikes: int = 0) -> dict[str, Any] | None:
    """The band, numbers and evidence for one raw copy; None when it does not apply."""
    if not eligible(item):
        return None
    raw_minor, raw_source = raw_value(item)
    result: dict[str, Any] = {
        "band": "NOT_CHECKED", "label": LABELS["NOT_CHECKED"], "basis": BASIS, "basis_label": BASIS_LABEL,
        "raw_value_minor": raw_minor, "raw_value_source": raw_source,
        "assumptions": {key: policy[key] for key in
                        ("grading_cost_minor", "selling_fee_bps", "asking_discount_bps", "min_profit_minor")},
        "grades": [], "psa10_gain_minor": None, "psa9_gain_minor": None, "confidence": "NONE",
        "thin": False, "checked_at": None, "stale": False, "last_band": None, "check_printing": None,
        "auto_action": "NONE",
        "reason": "Graded copies of this card have not been checked yet.",
    }
    if check is None:
        return result
    checked = _time(check.get("checked_at"))
    if checked is None or checked > now:
        return result
    result["checked_at"] = checked
    if check.get("status") != "CHECKED":
        result.update(band="PRINTING_UNSUPPORTED", label=LABELS["PRINTING_UNSUPPORTED"],
                      reason="This card's exact printing could not be matched safely to listings, "
                             "so no graded price is shown.")
        return result
    grades = check.get("grades")
    if isinstance(grades, str):
        grades = json.loads(grades)
    grades = grades if isinstance(grades, Mapping) else {}
    by_key = {}
    for company, grade in TARGET_GRADES:
        key = grade_key(company, grade)
        entry = grades.get(key) if isinstance(grades.get(key), Mapping) else {}
        asking, sellers = entry.get("asking_minor"), entry.get("seller_count")
        row = {"key": key, "grading_company": company, "grade": grade, "asking_minor": None,
               "seller_count": sellers if type(sellers) is int else 0, "confidence": "NONE", "thin": True,
               "expected_sale_minor": None, "net_minor": None, "gain_minor": None, "listings": []}
        if type(asking) is int and asking > 0 and row["seller_count"] > 0:
            row.update(asking_minor=asking, low_minor=entry.get("low_minor"), high_minor=entry.get("high_minor"),
                       confidence=entry.get("confidence") or "VERY_LOW",
                       thin=row["seller_count"] < ENOUGH_SELLERS,
                       listings=[listing for listing in (entry.get("listings") or []) if isinstance(listing, Mapping)],
                       **grade_outcome(asking, raw_minor, policy))
        by_key[key] = row
        result["grades"].append(row)
    ten, nine = by_key["PSA 10"], by_key["PSA 9"]
    result.update(confidence=ten["confidence"], thin=ten["thin"],
                  psa10_gain_minor=ten["gain_minor"], psa9_gain_minor=nine["gain_minor"])
    floor = policy["min_profit_minor"]
    if ten["asking_minor"] is None:
        band = "NO_GRADED_LISTINGS"
        reason = "No UK listing for a PSA 10 of this exact printing was found."
    elif ten["net_minor"] < floor:
        # Even a free raw card would not clear the minimum, so the raw value is not needed.
        band = "NOT_WORTH_IT"
        reason = "After fees and the grading cost, a PSA 10 would not leave the minimum profit."
    elif raw_minor is None:
        band = "RAW_VALUE_UNKNOWN"
        reason = "This copy has no raw value or Store Price to compare a graded price against."
    elif ten["gain_minor"] < floor:
        band = "NOT_WORTH_IT"
        reason = "A PSA 10 would not beat selling it raw by the minimum profit."
    elif nine["gain_minor"] is not None and nine["gain_minor"] >= 0:
        band = "WORTH_GRADING"
        reason = "A PSA 10 clears the raw value, grading cost and fees with margin, and a PSA 9 does not lose money."
    else:
        band = "ONLY_IF_FLAWLESS"
        reason = ("A PSA 10 pays, but a PSA 9 would lose money." if nine["gain_minor"] is not None else
                  "A PSA 10 pays, but there are no PSA 9 listings to show what a 9 would fetch.")
    if ten["asking_minor"] is not None and ten["thin"]:
        reason += f" Thin evidence: {ten['seller_count']} seller{'s' if ten['seller_count'] != 1 else ''} asking for a PSA 10."
    if band in POSITIVE:
        result["check_printing"] = check_printing(item, check, lookalikes)
    if now - checked > timedelta(days=policy["stale_days"]):
        result.update(stale=True, last_band=band, band="OUT_OF_DATE", label=LABELS["OUT_OF_DATE"],
                      reason=f"Last checked {checked.date().isoformat()}; asking prices this old are not relied on. "
                             f"It then read: {LABELS[band].lower()}.")
        return result
    result.update(band=band, label=LABELS[band], reason=reason)
    return result


async def add_grading_checks(connection, items: list[dict], settings, *, now: datetime | None = None) -> list[dict]:
    """Read-only enrichment of response dictionaries. Call after the value resolver."""
    if not getattr(settings, "grading_check_enabled", False):
        return items
    now = now or datetime.now(timezone.utc)
    policy = policy_from(settings)
    wanted = {}
    for item in items:
        if eligible(item):
            wanted[(str(item["catalogue_id"]), item_language(item))] = None
    if not wanted:
        return items
    keys = [{"catalogue_id": catalogue_id, "language": language} for catalogue_id, language in wanted]
    for start in range(0, len(keys), 200):
        for row in await connection.fetch(CHECKS_SQL, json.dumps(keys[start:start + 200])):
            wanted[(str(row["catalogue_id"]), row["language"])] = dict(row)
    results = []
    for item in items:
        check = wanted.get((str(item.get("catalogue_id")), item_language(item))) if eligible(item) else None
        results.append(grading_check(item, check, policy, now=now))
    # Look-alike versions are only looked up for cards flagged as candidates.
    positive = {UUID(str(item["catalogue_id"])) for item, result in zip(items, results)
                if result and (result["band"] in POSITIVE or result["last_band"] in POSITIVE)}
    lookalikes = {}
    if positive:
        for row in await connection.fetch(LOOKALIKES_SQL, sorted(positive, key=str)):
            lookalikes[str(row["catalogue_id"])] = row["catalogue_lookalikes"]
    for item, result in zip(items, results):
        if result and result["band"] in POSITIVE:
            check = wanted.get((str(item["catalogue_id"]), item_language(item)))
            result["check_printing"] = check_printing(item, check, lookalikes.get(str(item["catalogue_id"]), 0))
        item["grading_check"] = result
    return items


def summary(result: Mapping[str, Any]) -> dict[str, Any]:
    """The small part of a check the collection list needs for its marker."""
    return {key: result.get(key) for key in
            ("band", "label", "basis_label", "psa10_gain_minor", "psa9_gain_minor", "confidence", "thin",
             "stale", "checked_at", "reason")} | {
        "check_printing": bool(result.get("check_printing")),
        "psa10_asking_minor": next((g["asking_minor"] for g in result.get("grades", []) if g["key"] == "PSA 10"), None),
        "psa10_seller_count": next((g["seller_count"] for g in result.get("grades", []) if g["key"] == "PSA 10"), 0)}
