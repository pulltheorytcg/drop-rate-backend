"""Weekly test-and-improve loop for the search titles and descriptions of card and set price pages.

Plain rules, no AI: every wording is a fixed template filled from the page's own fields, every keep or
revert is arithmetic on Google Search Console figures, and every decision is stored with its numbers
(migration ``20261230200000_page_improver_tests.sql``). docs/PAGE_IMPROVER.md explains the rules.

One **test** is one wording on a small group of pages, judged together, because a single card page gets
far too few searches to judge alone. A fixed third of all pages (by a hash of the address) is never
changed: these **holdouts** show what happened to similar pages over the same dates. The holdouts pass the
same entry rules as the changed pages, so a sitewide rise, or pages picked for a poor week simply
recovering, is not credited to the wording.

A pass does three things, and carries on correctly after a restart because all state is in the database:

1. **Score** tests past their review date: keep, revert, or extend once and then revert.
2. **Propose** new tests from pages Google shows but people rarely click.
3. **Scale**: wordings that keep winning get more pages and a higher weekly cap; poor ones are retired.

The changes go into ``tcg.seo_page_changes``; the nightly card-page job applies or removes them. This
module only reads from Shopify. Switch: ``TCG_PAGE_IMPROVER_ENABLED`` (default off).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Callable, Iterable, Literal, Mapping
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from . import card_pages as cp
from . import search_console
from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

log = logging.getLogger(__name__)

SWITCH = "TCG_PAGE_IMPROVER_ENABLED"
LOOP_FIRST_DELAY_SECONDS = 40 * 60
LOOP_CHECK_SECONDS = 6 * 60 * 60  # is this week's pass due? (deploys restart the loop far more than weekly)

# Which pages may be tested (figures: the last 28 days of Search Console data).
MIN_PAGE_IMPRESSIONS = 10
POSITION_FROM, POSITION_TO = 3.0, 20.0
MAX_CTR = 0.03
RETEST_DAYS = 84            # 12 weeks before the same field of a page is tested again
UNDISTURBED_DAYS = 56       # no change of any kind on the page within the longest "before" window
MIN_DAYS_WITH_DATA = 24     # of the last 28; a test needs a full "before" period
HOLDOUT_IN = 3              # one page in three is never changed
MIN_PAGES = 3               # per side, so one busy page cannot decide a test
# Per side, to start. At a 2% click rate fewer cannot reach the clicks a decision needs, even extended.
MIN_START_IMPRESSIONS = 250
MAX_HOLDOUTS = 40
MAX_PAGE_READS = 200

# How a test is judged.
SETTLE_DAYS = 7             # nightly write plus Google reading the page again: these days are not counted
WINDOW_DAYS, EXTENDED_WINDOW_DAYS = 28, 56
MIN_WINDOW_DAYS = 21
SEARCH_DATA_LAG_DAYS = 3
SEARCH_DATA_GRACE_DAYS = 28
MIN_GROUP_IMPRESSIONS = 100  # changed pages and holdouts, before and after: all four
MIN_GROUP_CLICKS = 10        # changed pages and holdouts, before and after together
WIN_RATIO, LOSS_RATIO = 1.2, 1 / 1.2
CLEAR_Z = 1.28               # about 90% one-sided
IMPRESSIONS_COLLAPSE = 0.5

# How many pages a week, and which wordings earn more.
BASE_WEEKLY_PAGES = 10
EXTRA_PAGES_PER_WINNER = 10
WEEKLY_CEILING = 50          # also enforced by the database function
BASE_PAGES_PER_TEST = 10
WINNER_PAGES_PER_TEST = 20   # also the database's limit for one test
SCALE_MIN_DECISIONS, SCALE_KEEP_RATE = 3, 0.6
RETIRE_MIN_DECISIONS, RETIRE_KEEP_RATE = 5, 0.2

INPUTS_SQL = "select tcg_private.page_improver_inputs($1::uuid, $2)"
FIGURES_SQL = "select tcg_private.page_improver_figures($1::uuid, $2::bigint, $3, $4::date, $5::date, $6::date, $7::date)"
START_SQL = ("select tcg_private.page_improver_start($1::uuid, $2, $3, $4, $5::jsonb, $6::jsonb, $7::date, $8::date, "
             "$9, $10::jsonb)")
DECIDE_SQL = "select tcg_private.page_improver_decide($1::uuid, $2::bigint, $3, $4, $5, $6::jsonb, $7::text[], $8::date)"
RECORD_SQL = "select tcg_private.page_improver_pass_record($1::uuid, $2::jsonb)"


def enabled() -> bool:
    return os.getenv(SWITCH, "false").strip().lower() in {"1", "true", "yes", "on"}


# --- Wordings ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Variant:
    key: str      # stored with every result: a reworded template needs a new key
    kind: str
    field: str
    template: str


PRICE = cp.PRICE_TOKEN
# Every card wording carries the price token, so when a page loses its price the nightly job drops the
# wording and the built text returns. The set wordings hold no price and no count.
VARIANTS: tuple[Variant, ...] = (
    Variant("card-title-number-first", cp.CARD_TYPE, "seo_title", f"{{number}} {{rest}} Price UK {PRICE}"),
    Variant("card-title-worth", cp.CARD_TYPE, "seo_title", f"{{title}} Worth {PRICE} in UK"),
    Variant("card-title-price-first", cp.CARD_TYPE, "seo_title", f"{PRICE} UK Price: {{title}}"),
    Variant("set-title-most-valuable", cp.SET_TYPE, "seo_title", "{name}{language} Most Valuable Cards UK"),
    Variant("set-title-code-first", cp.SET_TYPE, "seo_title", "{code}{language} Card Prices UK: {short_name}"),
    Variant("set-title-price-list", cp.SET_TYPE, "seo_title", "{name}{language} Card Price List UK"),
    Variant("card-desc-answer-first", cp.CARD_TYPE, "seo_description",
            f"{{title}} is worth {PRICE} in the UK. See this exact printing, related cards from the set "
            "and any copies we have in stock at Drop Rate."),
    Variant("card-desc-question", cp.CARD_TYPE, "seo_description",
            f"How much is {{title}} worth? The UK price is {PRICE}. Check the exact printing, compare related "
            "cards and sell yours with Drop Rate."),
)
LANES = tuple(dict.fromkeys((v.kind, v.field) for v in VARIANTS))
_WIDEST_PRICE = "£9,999.99"  # room kept so a rising price cannot push a title over the limit

# Owner rules (19 Dec 2026): no price source and no calendar date in public text; never "sold" prices.
_FORBIDDEN = re.compile(
    r"cardmarket|ebay|tcgplayer|tcgcsv|cardtrader|pok[eé]wallet|\bsold\b|\basking\b|price guide|\bestimate"
    r"|\b(?:19|20)\d\d\b|\b\d{1,2}[/.]\d{1,2}[/.]\d{2,4}\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b", re.I)


def _fill(template: str, values: Mapping[str, str | None]) -> str | None:
    text = template
    for name, value in values.items():
        slot = "{" + name + "}"
        if slot in text:
            if value is None:
                return None
            text = text.replace(slot, value)
    return " ".join(text.split())


def wording(variant: Variant, page: Mapping[str, Any]) -> str | None:
    """The text to store for this page (price as a token), or None when the wording does not suit it."""
    def of(key: str) -> str:
        return " ".join(str(page.get(key) or "").split())

    if variant.kind == cp.CARD_TYPE:
        title, number = of("display_title"), of("number")
        if not title or not number or f" {number}" not in title:
            return None
        values: dict[str, Any] = {"title": title, "number": number,
                                  "rest": " ".join(title.replace(f" {number}", " ", 1).split())}
    else:
        name, code, language = of("name"), of("code"), of("language")
        # "Most valuable" and "price list" must be true of the page: enough priced cards and a top list.
        if not name or not of("top_cards") or not of("priced_count").isdigit() or int(of("priced_count")) < 10:
            return None
        values = {"name": name, "code": code or None,
                  "short_name": name.replace(f"({code})", "").strip() if code else None,
                  "language": "" if language == "English" else f" {language}"}
    text = _fill(variant.template, values)
    if not text or _FORBIDDEN.search(text.replace(PRICE, "")):
        return None
    if variant.field == "seo_title":
        # Never a cut title: a cut could lose the printing or the language.
        widest = text.replace(PRICE, _WIDEST_PRICE)
        if cp.seo_title_text(widest) != widest + cp.SUFFIX:
            return None
        text += cp.SUFFIX
    if "£" in text.replace(PRICE, ""):
        return None
    shown = cp.checked_override(variant.field, text, page)
    return text if shown and shown != of(variant.field) else None


# --- Fixed assignment, variant record and weekly cap ---------------------------------------------

def is_holdout(kind: str, handle: str) -> bool:
    """Fixed for good by the page's address: never random, the same on every run and server."""
    digest = hashlib.sha256(f"drop-rate-page-improver-v1|{kind}|{handle}".encode()).hexdigest()
    return int(digest[:12], 16) % HOLDOUT_IN == 0


def _count(value: Any) -> int | None:
    """A whole number of clicks or impressions, or None when it is not one."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if math.isfinite(number) and number >= 0 and number == int(number) else None


def standings(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each wording's record. Tests that ended without enough evidence say nothing and do not count."""
    stored = {str(r.get("variant")): r for r in rows}
    out = {}
    for variant in VARIANTS:
        row = stored.get(variant.key) or {}
        wins, losses, same, undecided, running = (
            _count(row.get(k)) or 0 for k in ("wins", "losses", "no_difference", "undecided", "running"))
        decided = wins + losses + same
        rate = wins / decided if decided else None
        state = "TESTING"
        if decided >= RETIRE_MIN_DECISIONS and rate <= RETIRE_KEEP_RATE:
            state = "RETIRED"
        elif decided >= SCALE_MIN_DECISIONS and rate >= SCALE_KEEP_RATE:
            state = "SCALED"
        out[variant.key] = {"state": state, "wins": wins, "losses": losses, "no_difference": same,
                            "undecided": undecided, "running": running, "decided": decided,
                            "keep_rate": None if rate is None else round(rate, 2)}
    return out


def weekly_cap(record: Mapping[str, Mapping[str, Any]]) -> int:
    winners = sum(1 for r in record.values() if r["state"] == "SCALED")
    return min(WEEKLY_CEILING, BASE_WEEKLY_PAGES + EXTRA_PAGES_PER_WINNER * winners)


# --- Scoring -------------------------------------------------------------------------------------

def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def review_date(started_on: date, *, extended: bool) -> date:
    window = EXTENDED_WINDOW_DAYS if extended else WINDOW_DAYS
    return started_on + timedelta(days=SETTLE_DAYS + window - 1 + SEARCH_DATA_LAG_DAYS)


def windows(started_on: date, *, extended: bool, first_day: date | None) -> dict[str, Any]:
    """Two windows of exactly the same length, before the change and after it settled.

    When there is less history than the window asks for, both are shortened alike and the most recent
    "after" days are used.
    """
    window = EXTENDED_WINDOW_DAYS if extended else WINDOW_DAYS
    history = (started_on - first_day).days if first_day else 0
    length = max(0, min(window, history))
    after_to = started_on + timedelta(days=SETTLE_DAYS + window - 1)
    return {"days": length, "before_from": started_on - timedelta(days=length),
            "before_to": started_on - timedelta(days=1),
            "after_from": after_to - timedelta(days=length - 1), "after_to": after_to}


def compare(changed: Mapping[str, int], holdout: Mapping[str, int]) -> dict[str, Any]:
    """The changed pages' before/after movement divided by the holdouts' over the same dates."""
    def rate(group: Mapping[str, int], when: str) -> float:
        return (group[f"{when}_clicks"] + 0.5) / (group[f"{when}_impressions"] + 1)

    def moved(value: Callable[[Mapping[str, int], str], float]) -> float:
        return (value(changed, "after") / value(changed, "before")) / (value(holdout, "after") / value(holdout, "before"))

    click_rate = moved(rate)
    variance = sum(max(0.0, 1 / (g[f"{w}_clicks"] + 0.5) - 1 / (g[f"{w}_impressions"] + 1))
                   for g in (changed, holdout) for w in ("before", "after"))
    return {"click_rate_ratio": round(click_rate, 3),
            "z": round(math.log(click_rate) / math.sqrt(variance), 2) if variance > 0 else 0.0,
            "clicks_ratio": round(moved(lambda g, w: g[f"{w}_clicks"] + 0.5), 3),
            "impressions_ratio": round(moved(lambda g, w: g[f"{w}_impressions"] + 1), 3)}


def judge(changed: Mapping[str, int], holdout: Mapping[str, int]) -> tuple[str, dict[str, Any]]:
    """CLEAR_WIN, CLEAR_LOSS, NO_CLEAR_DIFFERENCE or NOT_ENOUGH_DATA, with the numbers used."""
    numbers = {"changed": dict(changed), "holdout": dict(holdout), **compare(changed, holdout)}
    if min(g[f"{w}_impressions"] for g in (changed, holdout) for w in ("before", "after")) < MIN_GROUP_IMPRESSIONS:
        # Pages that fell out of the results altogether end up here on "after"; the holdouts say if that is us.
        steady = min(changed["before_impressions"], holdout["before_impressions"],
                     holdout["after_impressions"]) >= MIN_GROUP_IMPRESSIONS
        if steady and numbers["impressions_ratio"] <= IMPRESSIONS_COLLAPSE:
            return "CLEAR_LOSS", numbers
        return "NOT_ENOUGH_DATA", numbers
    if numbers["impressions_ratio"] <= IMPRESSIONS_COLLAPSE:
        return "CLEAR_LOSS", numbers
    if min(g["before_clicks"] + g["after_clicks"] for g in (changed, holdout)) < MIN_GROUP_CLICKS:
        return "NOT_ENOUGH_DATA", numbers
    if numbers["click_rate_ratio"] >= WIN_RATIO and numbers["z"] >= CLEAR_Z and numbers["clicks_ratio"] >= 1:
        return "CLEAR_WIN", numbers
    if numbers["click_rate_ratio"] <= LOSS_RATIO and numbers["z"] <= -CLEAR_Z:
        return "CLEAR_LOSS", numbers
    return "NO_CLEAR_DIFFERENCE", numbers


_FIGURES = ("before_clicks", "before_impressions", "after_clicks", "after_impressions")
_REASONS = {
    "CLEAR_WIN": "Kept: clearly more clicks per impression than the holdout pages",
    "CLEAR_LOSS": "Reverted: clearly worse than the holdout pages",
    "NO_CLEAR_DIFFERENCE": "no clear difference from the holdout pages",
    "NOT_ENOUGH_DATA": "not enough search data to tell",
    "PAGES_GONE": "Reverted: no changed page left to judge",
    "SEARCH_DATA_STOPPED": "Reverted: search data stopped arriving",
}


def decide(test: Mapping[str, Any], figures: Mapping[str, Any], live: Mapping[tuple[str, str], Any],
           span: Mapping[str, Any]) -> dict[str, Any]:
    """The decision for one due test. ``live`` holds each page's current fields (None: gone)."""
    kind, field = str(test["kind"]), str(test["field"])
    groups = {"TREATED": dict.fromkeys(_FIGURES, 0), "HOLDOUT": dict.fromkeys(_FIGURES, 0)}
    pages = {"TREATED": 0, "HOLDOUT": 0}
    excluded: dict[str, str] = {}
    drop: list[str] = []
    for page in figures.get("pages") or []:
        role, handle = page.get("role"), str(page.get("handle") or "")
        if role not in groups:
            continue
        values = {k: _count(page.get(k)) for k in _FIGURES}
        fields = live.get((kind, handle), "UNREADABLE")
        reason = None
        if not page.get("live"):
            reason = "CHANGE_REPLACED"
        elif fields is None:
            reason = "PAGE_GONE"
        elif fields == "UNREADABLE":
            reason = "PAGE_UNREADABLE"
        elif fields.get("noindex") != "false":
            reason = "NOT_INDEXABLE"
        elif role == "TREATED" and (cp.checked_override(field, str(page.get("value") or ""), fields)
                                    or "") != str(fields.get(field) or "-"):
            reason = "WORDING_NOT_SHOWN"
        elif page.get("disturbed"):
            reason = "OTHER_CHANGE"
        elif None in values.values() or any(values[f"{w}_clicks"] > values[f"{w}_impressions"]
                                            for w in ("before", "after")):
            reason = "INVALID_FIGURES"
        if reason:
            excluded[handle] = reason
            # Kept wording must be wording that was judged; CHANGE_REPLACED is no longer ours to touch.
            if role == "TREATED" and reason != "CHANGE_REPLACED":
                drop.append(handle)
            continue
        pages[role] += 1
        for key, value in values.items():
            groups[role][key] += value
    enough_days = span["days"] >= MIN_WINDOW_DAYS and min(
        _count(figures.get("days_before")) or 0, _count(figures.get("days_after")) or 0) >= 0.75 * span["days"]
    code, numbers = judge(groups["TREATED"], groups["HOLDOUT"])
    if not pages["TREATED"]:
        code = "PAGES_GONE"
    elif min(pages.values()) < MIN_PAGES or not enough_days:
        code = "NOT_ENOUGH_DATA"
    numbers |= {"window_days": span["days"], "pages": {"changed": pages["TREATED"], "holdout": pages["HOLDOUT"]},
                "windows": {k: v.isoformat() for k, v in span.items() if k != "days"}, "excluded": excluded}
    reason = _REASONS[code]
    if code == "CLEAR_WIN":
        decision = "KEEP"
    elif code in ("CLEAR_LOSS", "PAGES_GONE"):
        decision = "REVERT"
    elif test.get("extended"):
        decision, reason = "REVERT", f"Reverted after one extension: {reason}"
    else:
        decision, reason = "EXTEND", f"Extended once: {reason}"
    return {"test_id": test["id"], "variant": test["variant"], "decision": decision, "code": code,
            "reason": reason, "numbers": numbers, "drop": sorted(drop) if decision == "KEEP" else []}


# --- Choosing pages ------------------------------------------------------------------------------

def eligible_pages(data: Mapping[str, Any], *, today: date) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, int]]:
    """Pages Google shows but people rarely click, and how many were left out for each reason."""
    skipped: dict[str, int] = {}
    blocked: dict[tuple[str, str], set[str]] = {}
    for change in data.get("changes") or []:
        key = (str(change.get("kind")), str(change.get("handle")))
        on = _day(change.get("changed_on"))
        reasons = blocked.setdefault(key, set())
        if change.get("status") == "ACTIVE" or on is None or on > today - timedelta(days=UNDISTURBED_DAYS):
            reasons.add("*")
        if change.get("status") == "KEPT" or on is None or on > today - timedelta(days=RETEST_DAYS):
            reasons.add(str(change.get("field")))
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for page in data.get("pages") or []:
        key = (str(page.get("kind")), str(page.get("handle")))
        clicks, impressions = _count(page.get("clicks")), _count(page.get("impressions"))
        try:
            position = float(page.get("position"))
        except (TypeError, ValueError):
            position = math.nan
        reason = None
        if key[0] not in (cp.CARD_TYPE, cp.SET_TYPE) or clicks is None or impressions is None or clicks > impressions:
            reason = "invalid_figures"
        elif impressions < MIN_PAGE_IMPRESSIONS:
            reason = "not_enough_impressions"
        elif not (math.isfinite(position) and 1 <= position <= 1000):
            reason = "invalid_figures"
        elif not POSITION_FROM <= position <= POSITION_TO:
            reason = "position_outside_window"
        elif clicks / impressions >= MAX_CTR:
            reason = "already_clicked"
        elif "*" in blocked.get(key, ()):
            reason = "changed_recently"
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        out[key] = {"clicks": clicks, "impressions": impressions, "position": round(position, 1),
                    "blocked_fields": blocked.get(key, set())}
    return out, skipped


def propose(data: Mapping[str, Any], live: Mapping[tuple[str, str], Any],
            pages: Mapping[tuple[str, str], Mapping[str, Any]], *, today: date) -> dict[str, Any]:
    """The tests to start now. Pure arithmetic on its inputs, so the same data gives the same tests."""
    record = standings(data.get("variants") or [])
    cap = weekly_cap(record)
    changed = _count(data.get("changed_last_7_days"))
    left = max(0, cap - (cap if changed is None else changed))
    skipped: dict[str, int] = {}
    usable = {}
    for key, figures in pages.items():
        fields = live.get(key, "UNREADABLE")
        reason = ("page_unreadable" if fields == "UNREADABLE" else "page_gone" if fields is None
                  else "not_indexable" if fields.get("noindex") != "false" else None)
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
        else:
            usable[key] = figures
    tests, not_started = [], []
    used: set[tuple[str, str]] = set()
    by_lane = {lane: [v for v in VARIANTS if (v.kind, v.field) == lane] for lane in LANES}

    def total(variants: list[Variant]) -> int:
        return sum(record[v.key]["running"] + record[v.key]["decided"] + record[v.key]["undecided"] for v in variants)

    # The least-tried kind of test goes first; inside it winners first, then the least-tried wording.
    for lane in sorted(LANES, key=lambda lane: (total(by_lane[lane]), LANES.index(lane))):
        active = [v for v in by_lane[lane] if record[v.key]["state"] != "RETIRED"]
        for variant in sorted(active, key=lambda v: (record[v.key]["state"] != "SCALED", total([v]),
                                                     VARIANTS.index(v))):
            if left < MIN_PAGES:
                not_started.append({"variant": variant.key, "reason": "WEEKLY_CAP_REACHED"})
                continue
            suited: dict[bool, list[tuple[str, str]]] = {True: [], False: []}
            for key in sorted(usable, key=lambda k: (-usable[k]["impressions"], k)):
                if key[0] != variant.kind or key in used or variant.field in usable[key]["blocked_fields"]:
                    continue
                text = wording(variant, live[key])
                if text:
                    suited[is_holdout(*key)].append((key[1], text))
            share = WINNER_PAGES_PER_TEST if record[variant.key]["state"] == "SCALED" else BASE_PAGES_PER_TEST
            treated, holdouts = suited[False][:min(share, left)], suited[True][:MAX_HOLDOUTS]
            seen = {name: sum(usable[(variant.kind, handle)]["impressions"] for handle, _ in group)
                    for name, group in (("changed", treated), ("holdout", holdouts))}
            if min(len(treated), len(holdouts)) < MIN_PAGES or min(seen.values()) < MIN_START_IMPRESSIONS:
                not_started.append({"variant": variant.key, "reason": "NOT_ENOUGH_DATA",
                                    "changed_pages": len(treated), "holdout_pages": len(holdouts),
                                    "changed_impressions": seen["changed"], "holdout_impressions": seen["holdout"],
                                    "needs_pages": MIN_PAGES, "needs_impressions": MIN_START_IMPRESSIONS})
                continue
            left -= len(treated)
            used |= {(variant.kind, handle) for handle, _ in treated}
            tests.append({
                "variant": variant.key, "kind": variant.kind, "field": variant.field,
                "why": "Google shows these pages but people rarely click them",
                "started_on": today.isoformat(), "review_after": review_date(today, extended=False).isoformat(),
                "treated": [{"handle": handle, "value": text,
                             "previous": str(live[(variant.kind, handle)].get(variant.field) or ""),
                             "shows": cp.checked_override(variant.field, text, live[(variant.kind, handle)]),
                             **{k: usable[(variant.kind, handle)][k] for k in ("clicks", "impressions", "position")}}
                            for handle, text in treated],
                "holdouts": [handle for handle, _ in holdouts],
                "numbers": {"changed_impressions": seen["changed"], "holdout_impressions": seen["holdout"]}})
    return {"tests": tests, "not_started": not_started, "skipped": skipped, "weekly_cap": cap,
            "changed_last_7_days": changed, "variants": record}


# --- Reading the live pages (Shopify, read only) ---------------------------------------------------

PAGE_FIELDS = {
    cp.CARD_TYPE: ("display_title", "number", "price_gbp", "intro", "seo_title", "seo_description", "noindex"),
    cp.SET_TYPE: ("name", "code", "language", "priced_count", "top_cards", "intro", "seo_title", "seo_description",
                  "noindex"),
}
READ_BATCH = 20


def pages_query(kind: str, count: int) -> str:
    fields = " ".join(f'{key}: field(key: "{key}") {{ value }}' for key in PAGE_FIELDS[kind])
    variables = ", ".join(f"$h{i}: MetaobjectHandleInput!" for i in range(count))
    return (f"query DropRatePageImprover({variables}) {{ "
            + " ".join(f"p{i}: metaobjectByHandle(handle: $h{i}) {{ handle {fields} }}" for i in range(count)) + " }")


async def live_pages(client: Any, keys: Iterable[tuple[str, str]], *, sleep=asyncio.sleep) -> dict[tuple[str, str], Any]:
    """{(kind, handle): fields, or None when the page is gone}. A page that could not be read is absent."""
    out: dict[tuple[str, str], Any] = {}
    wanted = sorted(set(keys))
    for kind in PAGE_FIELDS:
        handles = [handle for k, handle in wanted if k == kind]
        for start in range(0, len(handles), READ_BATCH):
            batch = handles[start:start + READ_BATCH]
            try:
                data = await client.graphql(query=pages_query(kind, len(batch)), variables={
                    f"h{i}": {"type": kind, "handle": handle} for i, handle in enumerate(batch)})
                found = {}
                for i, handle in enumerate(batch):
                    node = data[f"p{i}"]
                    found[(kind, handle)] = None if node is None else {
                        key: str((node.get(key) or {}).get("value") or "") for key in PAGE_FIELDS[kind]}
                out.update(found)
            except Exception as exc:  # noqa: BLE001 - these pages wait for another pass
                log.warning("PAGE_IMPROVER_PAGE_READ_FAILED kind=%s pages=%s type=%s", kind, len(batch),
                            type(exc).__name__)
            await sleep(0.2)
    return out


# --- One pass --------------------------------------------------------------------------------------

class PassStopped(Exception):
    """The pass cannot go on; ``status`` says why. Never leaves this module."""

    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


def site() -> str:
    """The store address page URLs start with (a domain property has no address of its own)."""
    address = search_console.site_url().rstrip("/")
    return address if re.fullmatch(r"https://[a-z0-9.-]+", address) else search_console.DEFAULT_SITE.rstrip("/")


async def _call(pool: Any, actor: UUID, sql: str, *args: Any, write: bool = False) -> Any:
    try:
        async with user_connection(pool, actor, f"page-improver:{uuid4()}",
                                   **({} if write else {"readonly_snapshot": True})) as connection:
            value = await connection.fetchval(sql, actor, *args)
    except (asyncpg.UndefinedFunctionError, asyncpg.UndefinedTableError, asyncpg.InvalidSchemaNameError) as exc:
        raise PassStopped("MIGRATION_NOT_APPLIED") from exc
    except asyncpg.InsufficientPrivilegeError as exc:
        raise PassStopped("NOT_ALLOWED") from exc
    return json.loads(value) if isinstance(value, str) and value[:1] in "{[" else value


async def _score(pool: Any, client: Any, actor: UUID, data: Mapping[str, Any], *, today: date, apply: bool,
                 sleep=asyncio.sleep) -> dict[str, Any]:
    out: dict[str, Any] = {"running": len(data.get("running") or []), "due": 0, "decisions": [], "waiting": []}
    first_day, last_day = _day(data.get("first_day")), _day(data.get("last_day"))
    for test in data.get("running") or []:
        started, review = _day(test.get("started_on")), _day(test.get("review_after"))
        if started is None or review is None or today < review:
            continue
        out["due"] += 1
        try:
            span = windows(started, extended=bool(test.get("extended")), first_day=first_day)
            late = today > review + timedelta(days=SEARCH_DATA_GRACE_DAYS)
            if last_day is None or last_day < span["after_to"]:
                if not late:
                    out["waiting"].append({"test_id": test["id"], "reason": "SEARCH_DATA_NOT_IN_YET"})
                    continue
                result = {"test_id": test["id"], "variant": test["variant"], "decision": "REVERT",
                          "code": "SEARCH_DATA_STOPPED", "reason": _REASONS["SEARCH_DATA_STOPPED"], "drop": [],
                          "numbers": {"last_day": last_day.isoformat() if last_day else None}}
            else:
                # Without any history there is nothing to read; one day keeps the request valid.
                ask = span if span["days"] else {**span, "before_from": span["before_to"], "after_from": span["after_to"]}
                figures = await _call(pool, actor, FIGURES_SQL, test["id"], site(), ask["before_from"],
                                      ask["before_to"], ask["after_from"], ask["after_to"]) or {}
                keys = [(test["kind"], str(p.get("handle"))) for p in figures.get("pages") or []]
                live = await live_pages(client, keys, sleep=sleep) if client is not None else {}
                if not late and any(key not in live for key in keys):
                    out["waiting"].append({"test_id": test["id"], "reason": "PAGES_NOT_READABLE"})
                    continue
                result = decide(test, figures, live, span)
            if apply:
                extend = review_date(started, extended=True) if result["decision"] == "EXTEND" else None
                result["recorded"] = await _call(
                    pool, actor, DECIDE_SQL, test["id"], result["decision"], result["code"], result["reason"],
                    json.dumps(result["numbers"]), result["drop"], extend, write=True)
            out["decisions"].append(result)
        except PassStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - one test never stops the rest; it is asked again next pass
            log.warning("PAGE_IMPROVER_SCORE_FAILED test=%s type=%s", test.get("id"), type(exc).__name__)
            out["waiting"].append({"test_id": test.get("id"), "reason": "FAILED", "error": type(exc).__name__})
    return out


async def _propose(pool: Any, client: Any, actor: UUID, data: Mapping[str, Any], *, today: date, apply: bool,
                   sleep=asyncio.sleep) -> dict[str, Any]:
    pages, skipped = eligible_pages(data, today=today)
    days = _count(data.get("days_with_data")) or 0
    out: dict[str, Any] = {"status": "OK", "pages_seen": data.get("pages_seen"), "eligible_pages": len(pages),
                           "skipped": skipped, "days_with_data": days, "tests": []}
    first_day = _day(data.get("first_day"))
    if not cp.enabled():
        return out | {"status": "CARD_PAGES_OFF"}  # nothing would apply or remove a change
    if days < MIN_DAYS_WITH_DATA or first_day is None or (today - first_day).days < WINDOW_DAYS:
        return out | {"status": "WAITING_FOR_HISTORY", "needs_days_with_data": MIN_DAYS_WITH_DATA}
    if client is None:
        return out | {"status": "SHOPIFY_NOT_AVAILABLE"}
    keys = sorted(pages, key=lambda k: (-pages[k]["impressions"], k))[:MAX_PAGE_READS]
    plan = propose(data, await live_pages(client, keys, sleep=sleep), {k: pages[k] for k in keys}, today=today)
    out |= plan | {"skipped": skipped | plan["skipped"], "not_read_this_pass": len(pages) - len(keys)}
    if apply:
        for test in out["tests"]:
            try:
                test["test_id"] = await _call(
                    pool, actor, START_SQL, test["variant"], test["kind"], test["field"],
                    json.dumps([{k: p[k] for k in ("handle", "value", "previous")} for p in test["treated"]]),
                    json.dumps(test["holdouts"]), today, date.fromisoformat(test["review_after"]),
                    f"{test['why']} (wording {test['variant']})", json.dumps(test["numbers"]), write=True)
                test["result"] = "STARTED"
            except PassStopped:
                raise
            except Exception as exc:  # noqa: BLE001 - the database refused (e.g. a page changed meanwhile)
                log.warning("PAGE_IMPROVER_START_REFUSED variant=%s type=%s", test["variant"], type(exc).__name__)
                test["result"], test["error"] = "REFUSED", type(exc).__name__
    return out


async def run_pass(pool: Any, client: Any, actor: UUID, *, apply: bool, today: date | None = None,
                   sleep=asyncio.sleep) -> dict[str, Any]:
    """Score, then propose. Reports its state and never raises (except when cancelled)."""
    report: dict[str, Any] = {"mode": "APPLY" if apply else "DRY_RUN", "status": "OK"}
    try:
        data = await _call(pool, actor, INPUTS_SQL, site()) or {}
        on = today or _day(data.get("today")) or datetime.now(timezone.utc).date()
        report |= {"search_data": {k: data.get(k) for k in ("first_day", "last_day", "days_with_data", "pages_seen")},
                   "last_pass_at": data.get("last_pass_at")}
        if data.get("last_day") is None and not data.get("running"):
            return report | {"status": "NO_SEARCH_DATA"}
        report["scored"] = await _score(pool, client, actor, data, today=on, apply=apply, sleep=sleep)
        if apply and report["scored"]["decisions"]:  # results just stored change the caps and the wordings' record
            data = await _call(pool, actor, INPUTS_SQL, site()) or {}
        report["proposed"] = await _propose(pool, client, actor, data, today=on, apply=apply, sleep=sleep)
        # Without Shopify nothing could be judged: not recorded, so the loop asks again in a few hours.
        if apply and client is not None:
            await _call(pool, actor, RECORD_SQL, json.dumps(report, default=str), write=True)
    except PassStopped as exc:
        report["status"] = exc.status
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        log.error("PAGE_IMPROVER_PASS_FAILED type=%s", type(exc).__name__)
        report |= {"status": "FAILED", "error": type(exc).__name__}
    log.info("PAGE_IMPROVER_PASS mode=%s status=%s decisions=%s tests=%s", report["mode"], report["status"],
             len((report.get("scored") or {}).get("decisions") or []), len((report.get("proposed") or {}).get("tests") or []))
    return report


async def run_with_shopify(pool: Any, settings: Any, actor: UUID, *, apply: bool) -> dict[str, Any]:
    from .shopify_one_off_jobs import shopify_client_for
    try:
        client = shopify_client_for(settings)
    except HTTPException:  # Shopify is not configured on this server
        return await run_pass(pool, None, actor, apply=apply)
    try:
        async with client.session():
            return await run_pass(pool, client, actor, apply=apply)
    except Exception as exc:  # noqa: BLE001 - opening or closing the Shopify session
        log.error("PAGE_IMPROVER_SHOPIFY_FAILED type=%s", type(exc).__name__)
        return {"mode": "APPLY" if apply else "DRY_RUN", "status": "FAILED", "error": type(exc).__name__}


async def pass_due(pool: Any, actor: UUID) -> tuple[bool, str]:
    """Is a week over since the last finished pass? Read from the database, so restarts change nothing."""
    try:
        data = await _call(pool, actor, INPUTS_SQL, site()) or {}
    except PassStopped as exc:
        return False, exc.status
    return data.get("pass_due") is True, "OK"


async def run_loop(pool: Any, settings: Any, actor_user_id: str) -> None:
    actor = UUID(str(actor_user_id))
    said = ""
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        if enabled():
            try:
                due, status = await pass_due(pool, actor)
                if status not in ("OK", said):
                    log.info("PAGE_IMPROVER_WAITING status=%s", status)
                said = status
                if due:
                    await run_with_shopify(pool, settings, actor, apply=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                log.error("PAGE_IMPROVER_LOOP_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_CHECK_SECONDS)


# --- Founder routes ---------------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1/founder/page-improver", tags=["growth"],
                   dependencies=[Depends(require_platform_admin_request)])


class PageImproverRun(BaseModel):
    confirm: Literal["APPLY_PAGE_TESTS"]


@router.get("")
async def report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    """Read only: what would be scored and proposed now, and why not when nothing would."""
    return await run_with_shopify(request.app.state.db_pool, request.app.state.settings, user.user_id,
                                  apply=False) | {"enabled": enabled()}


@router.post("/apply")
async def apply_now(payload: PageImproverRun, request: Request,
                    user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    """Run one pass now, under the same caps as the weekly loop. With the switch off nothing scores the
    tests later unless this is called again."""
    return await run_with_shopify(request.app.state.db_pool, request.app.state.settings, user.user_id,
                                  apply=True) | {"enabled": enabled()}
