"""Graded slabs in the app: what a slab is worth and how it is pictured. Read only.

Owner decisions, 21 Dec 2026 ("it should show up as the slab, and people should see what the
value is of the slab too"):

1. Value (``TCG_SLAB_ASKING_VALUE_ENABLED``, default off). A graded card's value is the current
   UK asking average for the same exact printing, grader and grade, from
   ``tcg.graded_asking_checks`` (graded_asking.py: PSA 10, PSA 9, BGS 10, BGS 10 Black Label,
   CGC 10). It is shown as the slab's value and counted in collection totals. It is asking
   evidence, never a sold price: the payload says so (``method`` UK_GRADED_ASKING_V1, status
   REFERENCE_ESTIMATE) and totals report it with the other estimates. Verified UK sold evidence
   for the exact grade still wins. Three or more distinct sellers are needed, the same floor as a
   raw card's asking value (market_price.MIN_SELLERS); fewer, another grader or grade, or an
   out-of-date check shows no current value and says why in ``slab_value``.

2. Picture (``TCG_SLAB_ILLUSTRATION_ENABLED``, default off). A graded card with no real slab
   photo is drawn as a slab inside the app: the exact printing's reference art in a drawn case
   with the grader and grade (static/slab-frame.js), marked "Illustration". Seller Hub screens
   only. It is never a media asset, never a listing picture and never evidence of the physical
   slab: ``reference_image_url`` stays absent for graded items, so nothing that builds Shopify or
   eBay pictures can pick it up, and publication still needs real slab photos (media_resolver).

   Order of pictures for a slab (owner, 21 Dec, second message): its own stored slab photo; else
   the grader's own picture of that certificate, live (PSA and ACE, add_grader_picture_paths);
   else the drawing. Beckett (BGS), CGC and TAG offer no source we may read automatically
   (slab_grader_retry.py, 5 Dec research), so their slabs go from own photo straight to the drawing.

3. Grade choices on a raw card's page (both switches independent): Raw, PSA 10, PSA 9, BGS 10,
   BGS 10 Black Label, CGC 10 with each one's value, so the card can be looked at "as a PSA 10".
   A view only: the copy's recorded grade never changes here.

Nothing here writes. No provider call is made while a screen renders; values come from the
scheduled lookup (graded_asking_schedule.py), which also covers held slabs from this change.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from uuid import UUID

from .graded_asking import TARGET_GRADES, grade_key
from .language import clean_language

VALUE_SETTING = "TCG_SLAB_ASKING_VALUE_ENABLED"
PICTURE_SETTING = "TCG_SLAB_ILLUSTRATION_ENABLED"
METHOD = "UK_GRADED_ASKING_V1"
LABEL = "UK asking average · graded"
MIN_SELLERS = 3
LANGUAGES = frozenset({"English", "Japanese"})
ILLUSTRATION_NOTE = "Illustration · not a photo of this slab"
_ON = {"1", "true", "yes", "on"}
_COMPANY_ALIASES = {"BECKETT": "BGS"}

CHECKS_SQL = """with wanted as materialized (
 select * from jsonb_to_recordset($1::jsonb) as x(catalogue_id uuid,language text)
)
select c.catalogue_id,c.language,c.status,c.checked_at,c.grades
 from wanted w join tcg.graded_asking_checks c using(catalogue_id,language)"""


def value_enabled() -> bool:
    return (os.getenv(VALUE_SETTING) or "").strip().casefold() in _ON


def picture_enabled() -> bool:
    return (os.getenv(PICTURE_SETTING) or "").strip().casefold() in _ON


def stale_days() -> int:
    """The worth-grading marker's own age limit (TCG_GRADING_STALE_DAYS, 1 to 120, default 14)."""
    try:
        return min(120, max(1, int((os.getenv("TCG_GRADING_STALE_DAYS") or "14").strip())))
    except ValueError:
        return 14


def _clean(value: object) -> str:
    return " ".join(str(value or "").upper().split())


def tracked_grade(company: object, grade: object) -> tuple[str, str] | None:
    """The (grader, grade) pair as the asking lookup spells it, or None when it is not tracked."""
    company, grade = _clean(company), _clean(grade)
    company = _COMPANY_ALIASES.get(company, company)
    if grade.endswith(".0"):
        grade = grade[:-2]
    pair = (company, grade)
    return pair if pair in TARGET_GRADES else None


def item_language(item: Mapping[str, Any]) -> str | None:
    return clean_language(item.get("language")) or clean_language(item.get("catalogue_language"))


def is_slab(item: Mapping[str, Any]) -> bool:
    """A graded single card with both its grader and its grade recorded."""
    return bool(item.get("product_type") == "CARD" and _clean(item.get("grading_company"))
                and _clean(item.get("grade")) and not _clean(item.get("seal_status")))


def _time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


_REASONS = {
    "GRADE_NOT_TRACKED": "No slab price yet: prices are checked for PSA 10, PSA 9, BGS 10 and CGC 10 only.",
    "LANGUAGE_NOT_TRACKED": "No slab price yet for cards in this language.",
    "NOT_CHECKED": "No slab price yet: this card's graded prices have not been checked.",
    "PRINTING_UNSUPPORTED": "No slab price: this exact printing could not be matched safely to listings.",
    "NO_LISTINGS": "No slab price yet: no UK listing for this grade of this exact printing was found.",
    "FEW_LISTINGS": "No slab price yet: fewer than three sellers are asking for this grade.",
    "OUT_OF_DATE": "The last slab price check is out of date.",
    "VALUE": "Middle of current UK asking prices for this exact printing and grade, delivered. "
             "Not a sale price.",
}


def _state(status: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "value_minor": None, "seller_count": 0, "checked_at": None,
            "basis": "ASKING_PRICE_ESTIMATE", "reason": _REASONS[status], **extra}


def slab_value(check: Mapping[str, Any] | None, pair: tuple[str, str] | None, *, now: datetime,
               max_age_days: int | None = None) -> dict[str, Any]:
    """What one stored check says about one grade. Pure; fails closed on anything unexpected."""
    if pair is None:
        return _state("GRADE_NOT_TRACKED")
    if not check:
        return _state("NOT_CHECKED")
    checked = _time(check.get("checked_at"))
    if checked is None or checked > now:
        return _state("NOT_CHECKED")
    if check.get("status") != "CHECKED":
        return _state("PRINTING_UNSUPPORTED", checked_at=checked)
    grades = check.get("grades")
    if isinstance(grades, str):
        try:
            grades = json.loads(grades)
        except ValueError:
            grades = None
    entry = grades.get(grade_key(*pair)) if isinstance(grades, Mapping) else None
    entry = entry if isinstance(entry, Mapping) else {}
    amount, sellers = entry.get("asking_minor"), entry.get("seller_count")
    sellers = sellers if type(sellers) is int and sellers > 0 else 0
    if type(amount) is not int or amount <= 0 or not sellers:
        return _state("NO_LISTINGS", checked_at=checked)
    if sellers < MIN_SELLERS:
        return _state("FEW_LISTINGS", seller_count=sellers, checked_at=checked)
    limit = timedelta(days=max_age_days if max_age_days is not None else stale_days())
    if now - checked > limit:
        return _state("OUT_OF_DATE", seller_count=sellers, checked_at=checked, last_known_minor=amount)
    return _state("VALUE", value_minor=amount, seller_count=sellers, checked_at=checked,
                  low_minor=entry.get("low_minor"), high_minor=entry.get("high_minor"))


async def _checks(connection, keys: set[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    found: dict[tuple[str, str], dict] = {}
    wanted = [{"catalogue_id": catalogue_id, "language": language} for catalogue_id, language in sorted(keys)]
    for start in range(0, len(wanted), 200):
        for row in await connection.fetch(CHECKS_SQL, json.dumps(wanted[start:start + 200])):
            found[(str(row["catalogue_id"]), row["language"])] = dict(row)
    return found


def _sold_value_held(item: Mapping[str, Any]) -> bool:
    """Verified UK sold evidence for the exact grade is already the item's Market Value."""
    reference = item.get("reference_value") or {}
    return reference.get("status") == "AVAILABLE" and type(reference.get("market_value_minor")) is int


def _reference(item: Mapping[str, Any], pair: tuple[str, str], state: Mapping[str, Any]) -> dict[str, Any]:
    basis = f"{item_language(item)} · {pair[0]} {pair[1]}"
    common = {"version": "SHARED_CATALOGUE_V1", "currency": "GBP", "recommended_retail_minor": None,
              "snapshot_id": None, "checked_at": state["checked_at"], "method": METHOD, "basis": basis,
              "label": LABEL, "source_label": LABEL, "seller_count": state["seller_count"],
              "rule": "SLAB_ASKING_VALUE_V1"}
    if state["status"] == "VALUE":
        return {**common, "status": "REFERENCE_ESTIMATE", "market_value_minor": state["value_minor"],
                "last_known_minor": None, "reason": state["reason"]}
    return {**common, "status": "STALE", "market_value_minor": None,
            "last_known_minor": state["last_known_minor"],
            "reason": "Last recorded asking evidence is out of date; no current value is available."}


async def add_slab_values(connection, items: list[dict], *, now: datetime | None = None) -> list[dict]:
    """Give graded cards their slab's asking value. Response dictionaries only; nothing is written.

    Call after the shared resolver: exact-grade verified sold evidence is left alone, and a slab
    never takes a raw card's value.
    """
    if not value_enabled():
        return items
    now = now or datetime.now(timezone.utc)
    slabs: dict[int, tuple[tuple[str, str] | None, str | None]] = {}
    for index, item in enumerate(items):
        if is_slab(item) and item.get("catalogue_id") and not _sold_value_held(item):
            language = item_language(item)
            catalogue_language = clean_language(item.get("catalogue_language"))
            if catalogue_language and language != catalogue_language:
                continue  # the resolver already asks for the printing and language to be confirmed
            slabs[index] = (tracked_grade(item.get("grading_company"), item.get("grade")), language)
    if not slabs:
        return items
    keys = {(str(items[index]["catalogue_id"]), language) for index, (pair, language) in slabs.items()
            if pair and language in LANGUAGES}
    checks = await _checks(connection, keys) if keys else {}
    for index, (pair, language) in slabs.items():
        item = items[index]
        if language not in LANGUAGES:
            item["slab_value"] = _state("LANGUAGE_NOT_TRACKED")
            continue
        state = slab_value(checks.get((str(item["catalogue_id"]), language)), pair, now=now)
        item["slab_value"] = {key: value for key, value in state.items() if key not in ("low_minor", "high_minor")}
        if state["status"] not in ("VALUE", "OUT_OF_DATE"):
            continue
        reference = _reference(item, pair, state)
        item["reference_value"] = reference
        item["market_value_minor"] = reference["market_value_minor"]
        item["recommended_retail_minor"] = None
        item["pricing_updated_at"] = reference["checked_at"]
        item["pricing_method"] = METHOD
        item["pricing_limitation"] = reference["reason"]
        item.pop("catalogue_reference", None)
    return items


def _raw_card(item: Mapping[str, Any]) -> bool:
    return bool(item.get("product_type") == "CARD" and item.get("catalogue_id")
                and not _clean(item.get("grading_company")) and not _clean(item.get("grade"))
                and not _clean(item.get("certificate_number")) and not _clean(item.get("seal_status")))


async def add_grade_choices(connection, items: list[dict], *, now: datetime | None = None) -> list[dict]:
    """Raw cards on an item page: Raw and each tracked grade with its value, for looking at the
    card "as a PSA 10". A view only; the copy stays raw. Call after the value resolver."""
    if not value_enabled():
        return items
    now = now or datetime.now(timezone.utc)
    raw = [item for item in items if _raw_card(item) and item_language(item) in LANGUAGES]
    if not raw:
        return items
    checks = await _checks(connection, {(str(item["catalogue_id"]), item_language(item)) for item in raw})
    for item in raw:
        check = checks.get((str(item["catalogue_id"]), item_language(item)))
        value = item.get("market_value_minor")
        choices = [{"key": "RAW", "label": "Raw", "grading_company": None, "grade": None,
                    "status": "VALUE" if type(value) is int and value > 0 else "NO_VALUE",
                    "value_minor": value if type(value) is int and value > 0 else None}]
        for pair in TARGET_GRADES:
            state = slab_value(check, pair, now=now)
            choices.append({"key": grade_key(*pair), "label": grade_key(*pair).title().replace("Psa", "PSA")
                            .replace("Bgs", "BGS").replace("Cgc", "CGC"),
                            "grading_company": pair[0], "grade": pair[1], "status": state["status"],
                            "value_minor": state["value_minor"], "seller_count": state["seller_count"],
                            "reason": state["reason"]})
        item["grade_choices"] = {"view_only": True, "illustration": picture_enabled(), "choices": choices}
    return items


async def _art_urls(connection, items: list[dict]) -> dict[str, str]:
    """The exact printing's one trusted reference picture per item id (owner_inventory's own rules:
    same catalogue card, same language, a single unambiguous picture). Never returned to a client."""
    from .owner_inventory import REFERENCE_ART_SQL, _trusted_reference_url  # noqa: PLC0415
    ids = list({item["catalogue_id"] for item in items if item.get("catalogue_id")})
    if not ids:
        return {}
    by_id = {row["id"]: dict(row) for row in await connection.fetch(REFERENCE_ART_SQL, ids)}
    found = {}
    for item in items:
        artwork = by_id.get(item.get("catalogue_id"), {})
        urls = artwork.get("urls") or []
        physical, catalogue = clean_language(item.get("language")), clean_language(artwork.get("catalogue_language"))
        if physical and catalogue and physical != catalogue:
            continue
        if len(urls) == 1 and _trusted_reference_url(urls[0]):
            found[str(item["id"])] = urls[0]
    return found


def _needs_illustration(item: Mapping[str, Any]) -> bool:
    return bool(is_slab(item) and item.get("id") and item.get("card_image_scope") != "INVENTORY_ITEM")


_CERTIFICATE = re.compile(r"[A-Za-z0-9-]{3,20}")
LIVE_PICTURE_GRADERS = ("PSA", "ACE")


def add_grader_picture_paths(items: list[dict]) -> list[dict]:
    """Owner, 21 Dec 2026: "we should always have a PSA slab unless PSA don't have a picture".

    A PSA or ACE slab with no stored slab photo is shown with the grader's own picture of that
    certificate, fetched when the screen asks through our existing pass-through route
    (slab_official_picture.py: verified record only, nothing stored, PSA inside its 60-day cache
    rule and daily call cap). Only the path is given here; the drawn slab is what shows when the
    grader has no picture. Follows that route's own switch (TCG_SLAB_OFFICIAL_PICTURE_ENABLED).
    Call after add_shared_inventory_media.
    """
    from . import slab_official_picture  # noqa: PLC0415
    on = slab_official_picture.enabled()
    for item in items:
        item.pop("slab_grader_picture_path", None)
        grader = _clean(item.get("grading_company"))
        certificate = re.sub(r"\s+", "", str(item.get("certificate_number") or ""))
        if (on and item.get("product_type") == "CARD" and grader in LIVE_PICTURE_GRADERS
                and item.get("card_image_scope") != "INVENTORY_ITEM" and _CERTIFICATE.fullmatch(certificate)):
            item["slab_grader_picture_path"] = (f"{slab_official_picture.ROUTE}?provider={grader}"
                                                f"&certificate={certificate}&side=FRONT")
    return items


async def add_slab_illustrations(connection, items: list[dict]) -> list[dict]:
    """Graded cards with no real slab photo: what the app needs to draw them as a slab.

    Call after add_shared_inventory_media (a real photo of the slab always wins). Only the app's
    own path is given, with the grader and grade to print on the drawn label.
    """
    add_grader_picture_paths(items)
    for item in items:
        item.pop("slab_illustration", None)
    if not picture_enabled():
        return items
    wanted = [item for item in items if _needs_illustration(item)]
    if not wanted:
        return items
    art = await _art_urls(connection, wanted)
    for item in wanted:
        item["slab_illustration"] = {
            "grading_company": _clean(item.get("grading_company")), "grade": _clean(item.get("grade")),
            "art_path": (f"/api/v1/owner/inventory/{item['id']}/reference-image?slab_illustration=1"
                         if str(item["id"]) in art else None),
            "note": ILLUSTRATION_NOTE, "use": "APP_DISPLAY_ONLY_NOT_LISTING_MEDIA"}
    return items


async def illustration_art_url(connection, item: Mapping[str, Any]) -> str | None:
    """For the owner reference-image route: the art behind one slab's drawing, or None."""
    if not picture_enabled() or not is_slab(item) or not item.get("id"):
        return None
    return (await _art_urls(connection, [dict(item)])).get(str(item["id"]))


SCAN_SQL = "select id,language,product_type from tcg.catalogue_products where id=$1"


async def scan_slab_value(connection, catalogue_id: UUID, company: str, grade: str, *,
                          now: datetime | None = None) -> dict[str, Any]:
    """A scanned slab's value before it is added: the same rule as a held slab's."""
    now = now or datetime.now(timezone.utc)
    pair = tracked_grade(company, grade)
    row = await connection.fetchrow(SCAN_SQL, catalogue_id)
    if row is None or row["product_type"] != "CARD":
        return _state("NOT_CHECKED")
    language = clean_language(row["language"])
    if language not in LANGUAGES:
        return _state("LANGUAGE_NOT_TRACKED")
    if pair is None:
        return _state("GRADE_NOT_TRACKED")
    checks = await _checks(connection, {(str(catalogue_id), language)})
    state = slab_value(checks.get((str(catalogue_id), language)), pair, now=now)
    return {key: value for key, value in state.items() if key not in ("low_minor", "high_minor", "last_known_minor")}
