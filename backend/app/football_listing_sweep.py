"""Football card listings in bulk, for the Drop Rate own-price model (19 Dec 2026).

Behind TCG_FOOTBALL_LISTING_SWEEP_ENABLED (default off) and migration
20261219140000_football_listing_observations.sql.

Why: the football library has 130,378 checklist rows and no price. Asking eBay about one card at a
time costs up to seven calls a card (``catalogue_asking``), so the whole library would take
months of the shared allowance. One Browse search returns up to 200 live listings, so this job
asks about a whole product line ("2024-25 Topps Chrome UEFA Club Competitions"), pages through the
results, and names the exact checklist card each listing is for.

What it stores: one row per live UK fixed-price listing per day in
``tcg.football_listing_observations``: the checklist card, its subset, the parallel and print run
the title names, rookie / autograph / memorabilia flags, the grade if it is a slab, the price and
postage, a hashed seller and the eBay item id. These are observations of ASKING prices. Nothing
here is a displayed price, a Store Price or a sold value; the estimator that reads them decides
what, if anything, may be shown.

Identity (CLAUDE.md section 9). A listing is matched from its title only, so the rule is strict
and anything unclear is left out:
  * the season and the full product line name must be written, and no longer sister line's name;
  * a checklist player of that line is named (club and badge cards are never matched), and the
    card number must be written and equal that player's card;
  * every colour / finish / insert / autograph word in the title must be explained by the card's
    own subset or by exactly one known parallel of that subset; a print run in the title must be
    that card's or that parallel's. A base card never takes a parallel's listing or the reverse;
  * lots, bundles, stickers, reprints, packs and digital cards are refused; a slab is kept only
    when one grading company and grade are stated.
More than one candidate left means no observation.

Budget: every call is reserved on the shared asking ledger (``tcg.reference_asking_runs``) before
it is made, so the database's daily ceiling covers it; its own share is
TCG_FOOTBALL_LISTING_SWEEP_DAILY_CALLS (default 300). It holds the asking collector's advisory
lock while it runs. An eBay error stops the pass with a receipt; pages already saved stay.

eBay's own day (20 Dec 2026). eBay's Browse allowance is 5,000 calls in a window that resets at
08:00 UTC (midnight Pacific), not at UTC midnight where the ledger's day starts. On 20 Dec the
ledger's new day let this job and the book job spend at 00:00-02:30 UTC while eBay's window still
held the previous 16 hours, eBay answered 429 and the card asking runs stopped on their headroom.
So each pass now reads eBay's real allowance first (the analytics rate-limit answer, not a Browse
call) and plans by eBay's window (``plan_budget``):
  * cards first: the pass may not take eBay's remaining calls below what every other consumer
    would get at a level pace to the reset (``limit - share`` times the share of the window left),
    nor below the card collector's own 500-call headroom;
  * its share is counted inside eBay's window and spread across it (about one loop's worth a pass);
  * after a 429 nothing is asked until eBay's Retry-After has passed, or, without one, until
    eBay's reset (``resume_after`` in the receipt). A pass in that time answers COOLING_DOWN;
  * a line whose listings almost never name one card (under 1 in 200 after 1,000 listings) is
    rested as swept, so calls go to lines that yield. The matching rule itself is unchanged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from uuid import UUID, uuid4

from .catalogue_asking import (
    HASH_NUMBER, NOT_THE_CARD, PARALLEL_WORDS, StopPass, Store, _print_runs, _season_in_text, _season_years,
)
from . import ebay_shares, ebay_window
from .ebay_official_client import EbayApiError
from .reference_asking_estimator import (
    _MULTI_RE, _number_parts, _text, _title_number, graded_trigger, listing_terms,
)

log = logging.getLogger(__name__)

SETTING = "football_listing_sweep_enabled"
DAILY_SETTING = "football_listing_sweep_daily_calls"
JOB = "FOOTBALL_LISTING_SWEEP_V1"
MATCH_BASIS = "EBAY_UK_TITLE_V1"
SOURCE_PROVIDER = "sportscardchecklist"
PAGE_SIZE = 200
MAX_RESULTS = 10_000          # eBay serves no more of one search
PASS_MAX_CALLS = 30           # one pass (the loop runs every 20 minutes)
LINE_MAX_CALLS_PER_PASS = 10  # so one very large line cannot take a whole pass
RESWEEP_AFTER = timedelta(days=7)
LOOP_FIRST_DELAY_SECONDS = 900
LOOP_SECONDS = 1200
TITLE_LIMIT = 160
# eBay's window (20 Dec 2026): the rule lives in ebay_window, shared with the book asking job.
FALLBACK_RESET_HOUR_UTC = ebay_window.FALLBACK_RESET_HOUR_UTC
FALLBACK_WINDOW_SECONDS = ebay_window.FALLBACK_WINDOW_SECONDS
CARDS_FLOOR = ebay_window.CARDS_FLOOR
MIN_COOL_DOWN = ebay_window.MIN_COOL_DOWN
# A line read this far with under 1 matched listing in LOW_YIELD_ONE_IN is rested as swept.
LOW_YIELD_MIN_SEEN = 1_000
LOW_YIELD_ONE_IN = 200

AUTO_WORDS = frozenset({"auto", "autograph", "autographed", "signed", "signature", "ink"})
MEMORABILIA_WORDS = frozenset({"patch", "relic", "memorabilia", "jersey", "swatch", "material", "kit", "worn"})
# Words that say nothing about which card it is.
IGNORED_WORDS = frozenset({"rookie", "rc", "card", "the", "of", "and", "a", "la", "de", "el", "edition", "base",
                           "set", "insert", "soccer", "football", "trading", "to", "in", "on", "for", "with",
                           "at", "by", "vs"})
_GRADE = re.compile(r"\b(psa|bgs|sgc|cgc|ace|tag)\s*(10|[1-9](?:\.5)?)(?![\d.])", re.I)
_NO_NUMBER = re.compile(r"\b(?:no\.?|number)\s*([A-Za-z]{0,4}-?\d{1,4}[A-Za-z]?)(?![\w/])", re.I)


# 20 Dec 2026, behind TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED (default off):
#  * sellers write the line's words in another order or drop a word ("Panini Prizm World Cup 2026"
#    for "2026 Panini FIFA Prizm World Cup"): 15,661 live listings of that line, 0 matched, mostly
#    LINE_NOT_WRITTEN. The LINE check alone accepts every significant word of the line in any
#    order, less the small alias table below; card number, player, parallel, print run and season
#    checks are unchanged. A longer sister line of the same season whose words are all written,
#    or a product-family word the line does not have ("Chrome", "Monopoly"...), still refuses.
#  * the source misspells some line names; the search query and the line check use the corrected
#    name below (the slug stays the key: no id changes).
ALIASES_SETTING = "TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED"
# The source site's spelling -> the product's real name, by line slug (checked 20 Dec 2026 against
# every staged line name; listed in docs/FOOTBALL_CHECKLIST_PARALLEL_LINKING_20261220.md).
CORRECTED_LINE_NAMES = {
    "topps-finest-uefa-club-competions": "Topps Finest UEFA Club Competitions",
    "topps-chrome-uefa-womens-champioship-league": "Topps Chrome UEFA Womens Champions League",
    "topps-chrome-uefa-womens-championship-league": "Topps Chrome UEFA Womens Champions League",
    "donruss-elite-premeir-league": "Donruss Elite Premier League",
    "panini-prizm-premeir-league": "Panini Prizm Premier League",
    "panini-prizm-preimer-league": "Panini Prizm Premier League",
    "topps-match-attack-101-road-to-uefa-nations-league-finals":
        "Topps Match Attax 101 Road to UEFA Nations League Finals",
}
# Words a seller commonly leaves out of a line name, each with why it is safe to drop:
#  * "fifa": the licence word on Panini's World Cup / FIFA lines ("Panini Prizm World Cup" is the
#    same product as "Panini FIFA Prizm World Cup"); the competition words stay required.
#  * the maker "panini" when the line names one of Panini's own trademarked brands (Prizm, Select,
#    Mosaic, Donruss, Obsidian, Optic): no other maker sells a card under those names.
# A word is only dropped while at least two required words remain.
OPTIONAL_LINE_WORDS = frozenset({"fifa"})
PANINI_BRANDS = frozenset({"prizm", "select", "mosaic", "donruss", "obsidian", "optic"})
# Product-family words: a title naming one the line itself does not have is another product
# ("Topps Chrome Premier League" is not "Topps Premier League"; "Prizm Monopoly" is not "Prizm").
FAMILY_WORDS = frozenset({
    "chrome", "sapphire", "finest", "prizm", "select", "mosaic", "optic", "merlin", "museum", "stadium",
    "deco", "jade", "knockout", "monopoly", "obsidian", "immaculate", "eminence", "noir", "chronicles",
    "revolution", "impeccable", "elite", "pristine", "tier", "dynasty", "superstar", "flashback",
    "festival", "pearl", "midnight", "lineage", "carnaval", "renaissance", "absolute", "prestige",
    "instant", "attax", "adrenalyn", "megacrack", "treasure", "heritage",
})


def aliases_enabled() -> bool:
    import os
    return os.getenv(ALIASES_SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


_LEADING_SEASON = re.compile(r"^\s*(?:19|20)\d{2}(?:-{1,2}\d{2})?\s+")


def display_product_line(line: Mapping[str, Any]) -> str:
    """The line's product name for the search and the line check: the corrected spelling, and
    never a season the source left inside the name ("2022--23 Donruss Elite FIFA")."""
    slug = str(line.get("line_slug") or "")
    if slug in CORRECTED_LINE_NAMES:
        return CORRECTED_LINE_NAMES[slug]
    subsets = [s for s in line.get("subsets") or [] if isinstance(s, Mapping)]
    product = next((str(s.get("product_line") or "") for s in subsets if s.get("product_line")), "")
    return _LEADING_SEASON.sub("", " ".join(product.split()))


def display_line_name(line: Mapping[str, Any]) -> str:
    return f"{line.get('season')} {display_product_line(line)}"


def required_line_words(product_line: str, manufacturer: str = "") -> frozenset[str]:
    """The words a title must contain (any order) for the line check in alias mode."""
    words = frozenset(_words(product_line, manufacturer) - IGNORED_WORDS)
    required = set(words)
    for word in ("panini", "fifa"):
        if word not in required or (word == "panini" and not words & PANINI_BRANDS):
            continue
        if len(required - {word}) >= 2:
            required.discard(word)
    return frozenset(required)


def enabled(settings) -> bool:
    return getattr(settings, SETTING, False) is True


def daily_calls(settings) -> int:
    value = getattr(settings, DAILY_SETTING, 0)
    return value if type(value) is int and 0 <= value <= 1500 else 0


# --- words ------------------------------------------------------------------------------------------

def _word(word: str) -> str:
    """Plural-insensitive: sellers write "Blue Prizm" for the checklist's "Prizms Blue"."""
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _words(*values: object) -> set[str]:
    return {_word(word) for value in values for word in _text(value if isinstance(value, str) else "").split()}


_STATED = frozenset(_word(word) for word in PARALLEL_WORDS) | AUTO_WORDS | MEMORABILIA_WORDS


# --- the checklist of one product line ----------------------------------------------------------------

class LineIndex:
    """Everything the matcher needs to know about one staged product line."""

    def __init__(self, line: Mapping[str, Any], season_line_names: Iterable[str] = (), *, aliases: bool = False):
        self.season = str(line["season"])
        self.line_slug = str(line["line_slug"])
        self.line_name = " ".join(str(line.get("line_name") or "").split())
        self.manufacturer = str(line.get("manufacturer") or "")
        self.years = _season_years(self.season.replace("--", "-"))
        self.aliases = aliases
        subsets = [s for s in line.get("subsets") or [] if isinstance(s, Mapping)]
        product = next((str(s.get("product_line") or "") for s in subsets if s.get("product_line")), "")
        self.source_product_line = " ".join(product.split())
        self.product_line = display_product_line(line) if aliases else self.source_product_line
        self.phrase = _text(self.product_line)
        self.source_phrase = _text(self.source_product_line)
        self.line_words = _words(self.product_line, self.manufacturer) | (
            _words(self.source_product_line) if aliases else set())
        # Longer sister lines of the same season whose name contains this one's.
        own = f" {self.phrase} "
        season_line_names = list(season_line_names)
        self.longer_sisters = sorted({
            phrase for phrase in (_strip_season(_text(name)) for name in season_line_names)
            if phrase and phrase != self.phrase and own in f" {phrase} "})
        self.required = required_line_words(self.product_line, self.manufacturer) if aliases else frozenset()
        # Alias mode: other lines of the season whose required words include all of this line's
        # (a longer sister) or are the same words (a twin: the title cannot tell them apart).
        # Alias mode: every other line of the season whose required words are not all in this
        # line's own (a longer sister, or a line beside it): a title that writes them all names
        # that line too, so it is refused. A shorter line inside this one never refuses.
        sisters = {required_line_words(_strip_season(_text(name))) for name in season_line_names} if aliases else set()
        self.sister_required = sorted((words for words in sisters
                                       if words and words != self.required and not words <= self.required), key=sorted)
        self.parallels: dict[int, list[dict]] = defaultdict(list)
        vocabulary = set(_STATED)
        for parallel in line.get("parallels") or []:
            if not isinstance(parallel, Mapping) or not str(parallel.get("name") or "").strip():
                continue
            words = _words(parallel["name"]) - IGNORED_WORDS
            vocabulary |= words
            numbers = parallel.get("numbers")
            self.parallels[int(parallel["parent_set_id"])].append({
                "name": " ".join(str(parallel["name"]).split()), "set_id": parallel.get("set_id"),
                "print_run": parallel.get("print_run") if type(parallel.get("print_run")) is int else None,
                "numbers": None if numbers is None else {str(n).strip().casefold() for n in numbers},
                "words": words})
        self.cards: dict[str, list[dict]] = defaultdict(list)
        self.card_count = 0
        for subset in subsets:
            is_base = subset.get("parallel") == "Base"
            subset_name = None if is_base else " ".join(str(subset.get("subset") or "").split())
            subset_words = set() if is_base else _words(subset_name) - IGNORED_WORDS
            vocabulary |= subset_words
            for card in subset.get("cards") or []:
                athlete = card.get("athlete") if isinstance(card, Mapping) else None
                number = card.get("card_number") if isinstance(card, Mapping) else None
                name = _text(athlete)
                if (not name or not isinstance(number, str) or not number.strip()
                        or type(card.get("checklist_id")) is not int or "do not use" in name):
                    continue
                run = card.get("print_run")
                self.cards[name].append({
                    "checklist_id": card["checklist_id"], "set_id": int(subset["set_id"]), "athlete": athlete,
                    "team": card.get("team") if isinstance(card.get("team"), str) else "",
                    "card_number": number.strip(), "subset": subset_name, "subset_words": subset_words,
                    "variation_words": _words(card.get("variation")) - IGNORED_WORDS,
                    "print_run": run if type(run) is int and run > 0 else None,
                    "is_rookie": card.get("is_rookie") is True, "is_autograph": card.get("is_autograph") is True,
                    "is_memorabilia": card.get("is_memorabilia") is True})
                self.card_count += 1
        self.vocabulary = vocabulary - IGNORED_WORDS
        # The line's own parallel and subset words (not the shared colour list): a product-family
        # word the title writes must be one of these or the line's name.
        self.own_words = (vocabulary - _STATED) | {w for p in self.parallels.values() for e in p for w in e["words"]} \
            | {w for cards in self.cards.values() for c in cards for w in c["subset_words"]}
        # A "player" that is really a club (team and badge cards) is named in every listing of
        # that club's players, so it can never be told apart by its name: such cards are not matched.
        teams = {_text(card["team"]) for cards in self.cards.values() for card in cards}
        self._names = [(name, set(name.split())) for name in self.cards if name not in teams]

    @property
    def query(self) -> str:
        return f"{self.season} {self.product_line}"[:100]

    def named_players(self, title_words: set[str]) -> list[str]:
        found = [(name, words) for name, words in self._names if words <= title_words]
        return [name for name, words in found if not any(words < other for _, other in found)]


def _strip_season(text: str) -> str:
    return re.sub(r"^(?:19|20)\d{2}(?:\s+\d{2})?\s+", "", text)


# --- matching -----------------------------------------------------------------------------------------

def _written_numbers(raw: str) -> list[str]:
    return HASH_NUMBER.findall(raw) + _NO_NUMBER.findall(raw)


def _number_proven(raw: str, written: list[str], number: str) -> bool:
    if any(_number_parts(value) == _number_parts(number) for value in written):
        return True
    return bool(re.search(r"[A-Za-z]", number)) and not written and _title_number(raw, number)


def _grade(row: Mapping[str, Any]) -> tuple[tuple[str, str] | None, str | None]:
    """``((company, grade), None)`` for a clearly stated slab, ``(None, None)`` for a raw card."""
    if not graded_trigger(row):
        return None, None
    found = {(company.upper(), grade) for company, grade in _GRADE.findall(str(row.get("title") or ""))}
    return (next(iter(found)), None) if len(found) == 1 else (None, "GRADED_UNCLEAR")


def _candidate(index: LineIndex, card: dict, stated: set[str], title_words: set[str], runs: set[int]):
    """``(parallel or None, None)`` when the title can be this card, else ``(None, reason)``."""
    allowed = (index.line_words | _words(card["athlete"], card["team"]) | card["subset_words"]
               | card["variation_words"])
    core = card["subset_words"] - AUTO_WORDS - MEMORABILIA_WORDS
    if not (core | card["variation_words"]) <= title_words:
        return None, "SUBSET_NOT_NAMED"
    if card["is_autograph"]:
        if not title_words & AUTO_WORDS:
            return None, "SUBSET_NOT_NAMED"
        allowed |= AUTO_WORDS
    if card["is_memorabilia"]:
        if not core and not card["is_autograph"] and not title_words & MEMORABILIA_WORDS:
            return None, "SUBSET_NOT_NAMED"
        allowed |= MEMORABILIA_WORDS
    if card["subset"] is not None and not core and not card["is_autograph"] and not card["is_memorabilia"]:
        return None, "SUBSET_NOT_NAMED"
    number = card["card_number"].casefold()
    own = [p for p in index.parallels.get(card["set_id"], ())
           if p["numbers"] is None or number in p["numbers"]]
    residual = stated - allowed
    if not residual:
        if any(not (p["words"] - allowed) for p in own):
            return None, "PARALLEL_AMBIGUOUS"  # a parallel no title word can tell from the card itself
        if runs and runs != {card["print_run"]}:
            return None, "PRINT_RUN_MISMATCH"
        return None, None
    fits = [p for p in own if p["words"] - allowed == residual and p["words"] <= title_words | allowed]
    if runs:
        fits = [p for p in fits if runs == {p["print_run"]}]
    if len(fits) != 1:
        return None, "PARALLEL_MISMATCH" if not fits else "PARALLEL_AMBIGUOUS"
    return fits[0], None


def match_listing(row: Mapping[str, Any], index: LineIndex, *, now: datetime):
    """``(observation, None)`` for a listing of exactly one checklist card, else ``(None, reason)``."""
    raw = row.get("title") if isinstance(row, Mapping) else None
    if not isinstance(raw, str) or not _text(raw):
        return None, "MISSING_TITLE"
    title = _text(raw)
    if _MULTI_RE.search(title) or NOT_THE_CARD.search(title):
        return None, "MULTI_ITEM_OR_NOT_THE_CARD"
    if index.years is None or not index.phrase:
        return None, "LINE_UNSUPPORTED"
    seasons = _season_in_text(raw)
    if seasons - {index.years}:
        return None, "SEASON_MISMATCH"
    if not seasons and not (index.years[0] == index.years[1] and f" {index.years[0]} " in f" {title} "):
        return None, "SEASON_NOT_WRITTEN"
    padded = f" {title} "
    if index.aliases:
        reason = _line_check_alias(index, padded)
        if reason:
            return None, reason
    else:
        if f" {index.phrase} " not in padded:
            return None, "LINE_NOT_WRITTEN"
        if any(f" {phrase} " in padded for phrase in index.longer_sisters):
            return None, "SISTER_LINE"
    grade, reason = _grade(row)
    if reason:
        return None, reason
    plain = set(title.split())
    players = index.named_players(plain)
    if not players:
        return None, "PLAYER_NOT_FOUND"
    # A title may name a second checklist player in passing; the written card number and the
    # exactly-one rule below decide, and two cards that both fit mean no observation.
    written = _written_numbers(raw)
    cards = [card for player in players for card in index.cards[player]
             if _number_proven(raw, written, card["card_number"])]
    if not cards:
        return None, "CARD_NUMBER_MISMATCH" if written else "CARD_NUMBER_NOT_WRITTEN"
    title_words = {_word(word) for word in plain}
    stated = title_words & index.vocabulary
    if grade:
        stated -= {"gem", "mint", "pristine"}
    runs = _print_runs(raw)
    accepted, reasons = [], Counter()
    for card in cards:
        parallel, reason = _candidate(index, card, stated, title_words, runs)
        if reason:
            reasons[reason] += 1
        else:
            accepted.append((card, parallel))
    if len(accepted) != 1:
        return None, "CARD_AMBIGUOUS" if accepted else reasons.most_common(1)[0][0]
    card, parallel = accepted[0]
    listing, reason = listing_terms(row, now)
    if reason:
        return None, reason
    return {
        "provider_card_id": f"{SOURCE_PROVIDER}:{card['checklist_id']}", "checklist_id": card["checklist_id"],
        "scc_set_id": card["set_id"], "season": index.season, "line_slug": index.line_slug,
        "manufacturer": index.manufacturer, "product_line": index.product_line, "subset": card["subset"],
        "player": card["athlete"], "card_number": card["card_number"],
        "parallel": parallel["name"] if parallel else None,
        "parallel_set_id": parallel["set_id"] if parallel and type(parallel["set_id"]) is int else None,
        "print_run": parallel["print_run"] if parallel else card["print_run"],
        "is_rookie": card["is_rookie"], "is_autograph": card["is_autograph"],
        "is_memorabilia": card["is_memorabilia"],
        "grade_company": grade[0] if grade else None, "grade": grade[1] if grade else None,
        "item_id": listing["item_id"], "seller_hash": listing["seller_hash"], "title": raw.strip()[:TITLE_LIMIT],
        "condition": str(row.get("condition"))[:60] if isinstance(row.get("condition"), str) else None,
        "price_gbp_minor": listing["price_gbp_minor"], "shipping_gbp_minor": listing["shipping_gbp_minor"],
        "match_basis": MATCH_BASIS}, None


def _line_check_alias(index: LineIndex, padded: str) -> str | None:
    """The LINE check in alias mode (only this check; everything after it is unchanged)."""
    title_words = {_word(word) for word in padded.split()}
    written = (f" {index.phrase} " in padded or (index.source_phrase and f" {index.source_phrase} " in padded)
               or (len(index.required) >= 2 and index.required <= title_words))
    if not written:
        return "LINE_NOT_WRITTEN"
    if any(f" {phrase} " in padded for phrase in index.longer_sisters):
        return "SISTER_LINE"
    if any(words <= title_words for words in index.sister_required):
        return "SISTER_LINE"
    foreign = (title_words & FAMILY_WORDS) - index.line_words - index.own_words
    if foreign:
        return "OTHER_PRODUCT_FAMILY"
    return None


def match_page(summaries: Iterable[Any], index: LineIndex, *, now: datetime):
    """``(observations, rejection counts)`` for one page; an item listed twice counts once."""
    observations, rejected, seen = [], Counter(), set()
    for row in summaries:
        if not isinstance(row, Mapping):
            rejected["INVALID_ROW"] += 1
            continue
        observation, reason = match_listing(row, index, now=now)
        if reason:
            rejected[reason] += 1
        elif observation["item_id"] in seen:
            rejected["DUPLICATE_ITEM"] += 1
        else:
            seen.add(observation["item_id"])
            observations.append(observation)
    return observations, dict(rejected)


# --- what the model can be given where a card has too few listings of its own ---------------------------

def _quantile(values: list[int], fraction: float) -> int:
    position = (len(values) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return round(values[low] + (values[high] - values[low]) * (position - low))


def tier_summary(observations: Iterable[Mapping[str, Any]], *, min_sellers: int = 3) -> list[dict]:
    """The spread of raw asking prices per tier: line, subset, parallel, print run and card kind.

    A description of the listings seen, for the estimator: a card's own price is never set from
    its tier here. Slabs are left out; a tier needs ``min_sellers`` distinct sellers.
    """
    tiers: dict[tuple, list[Mapping[str, Any]]] = defaultdict(list)
    for row in observations:
        if row.get("grade_company"):
            continue
        tiers[(row["season"], row["line_slug"], row.get("subset"), row.get("parallel"), row.get("print_run"),
               bool(row.get("is_autograph")), bool(row.get("is_memorabilia")), bool(row.get("is_rookie")))].append(row)
    summary = []
    for key, rows in sorted(tiers.items(), key=lambda item: json.dumps(item[0], default=str)):
        sellers = {row["seller_hash"] for row in rows}
        if len(sellers) < min_sellers:
            continue
        prices = sorted(row["price_gbp_minor"] + row["shipping_gbp_minor"] for row in rows)
        summary.append({
            "season": key[0], "line_slug": key[1], "subset": key[2], "parallel": key[3], "print_run": key[4],
            "is_autograph": key[5], "is_memorabilia": key[6], "is_rookie": key[7],
            "listings": len(rows), "sellers": len(sellers), "cards": len({row["provider_card_id"] for row in rows}),
            "p25_minor": _quantile(prices, 0.25), "median_minor": _quantile(prices, 0.5),
            "p75_minor": _quantile(prices, 0.75), "basis": "UK eBay asking prices, not sold prices"})
    return summary


# --- order of work ------------------------------------------------------------------------------------

def _season_rank(season: str) -> tuple[int, int]:
    match = re.match(r"(\d{4})(?:-+(\d{2}))?", season)
    return (int(match.group(1)), 1 if match.group(2) else 0) if match else (0, 0)


# 20 Dec 2026 (football_prices.py): a football price lives three days (the card asking life), but a
# line rested seven days after a full sweep, so a priced card showed its figure at most 3 days in 7.
# With TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH on (default off), a line that has proved productive
# (FRESH_MIN_SEEN+ listings read, at least 1 match in FRESH_ONE_IN) is due again after FRESH_RESWEEP,
# ahead of never-swept lines and most productive first, so its prices stay current. Same calls, same
# share, same cards-first floor; matching unchanged.
FRESH_SETTING = "TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH"
FRESH_RESWEEP = timedelta(hours=60)
FRESH_MIN_SEEN = 1_000
FRESH_ONE_IN = 20


def keep_fresh_enabled() -> bool:
    import os
    return os.getenv(FRESH_SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def productive(known: Mapping[str, Any]) -> bool:
    seen, matched = int(known.get("listings_seen") or 0), int(known.get("listings_matched") or 0)
    return seen >= FRESH_MIN_SEEN and matched * FRESH_ONE_IN >= seen


def plan_lines(line_keys: Iterable[tuple[str, str]], state: Mapping[tuple[str, str], Mapping[str, Any]],
               now: datetime, *, demand: Iterable[tuple[str, str]] = (), keep_fresh: bool = False,
               priced: Iterable[tuple[str, str]] = ()) -> list[tuple[str, str]]:
    """Lines due a sweep, in order: lines with held or wanted cards (``demand``), a sweep already
    part-way through, lines never swept, then the longest since its last full sweep. Newest season
    first inside each group. A line swept in full in the last seven days is not due.

    ``keep_fresh``: a productive line (``productive``) is due after ``FRESH_RESWEEP`` and comes
    after part-way sweeps and before never-swept lines, the highest share of matches first.

    ``priced`` (24 Dec 2026): lines holding a price that is still shown. With ``keep_fresh`` such a
    line is due after ``FRESH_RESWEEP`` like a productive one, even below the productive threshold
    (a two-seller price can come from a line matching under 1 in 20), so its prices (three-day life)
    are re-read before they expire instead of resting seven days."""
    wanted, priced = set(demand), set(priced)
    due = []
    for key in set(line_keys):
        known = state.get(key) or {}
        offset, completed = int(known.get("next_offset") or 0), known.get("last_completed_at")
        fresh = keep_fresh and completed is not None and (productive(known) or key in priced)
        rest = FRESH_RESWEEP if fresh else RESWEEP_AFTER
        if not offset and completed is not None and now - completed < rest:
            continue
        age = -(now - completed).total_seconds() if completed is not None else 0
        if fresh and not offset and key not in wanted:
            group = 1.5
            # Most matches per listing read first (an exact fraction, so the order is stable).
            age = -int(known.get("listings_matched") or 0) * 1_000_000 // max(1, int(known.get("listings_seen") or 1))
        else:
            group = 0 if key in wanted else 1 if offset else 2 if completed is None else 3
        year, split = _season_rank(key[0])
        due.append(((group, age, -year, -split, key[1]), key))
    return [key for _, key in sorted(due)]


# --- eBay's allowance (shared with the book asking job: ebay_window) ---------------------------------

next_fallback_reset = ebay_window.next_fallback_reset
browse_window = ebay_window.browse_window


def plan_budget(window: Mapping[str, Any], used_in_window: int, share: int, now: datetime) -> tuple[int, dict]:
    """Calls this pass may make, and why: cards first, own share paced across eBay's window
    (``ebay_window.plan_budget`` with this job's pass size and loop)."""
    return ebay_window.plan_budget(window, used_in_window, share, now,
                                   pass_max_calls=PASS_MAX_CALLS, pace_seconds=LOOP_SECONDS)


def resume_after(exc: EbayApiError, now: datetime, reset: datetime | None) -> datetime:
    """When to ask eBay again after a 429: its Retry-After if given, else its reset."""
    return ebay_window.resume_after(getattr(exc, "retry_after_seconds", None), now, reset)


# --- one pass -----------------------------------------------------------------------------------------

async def sweep_line(session, client, index: LineIndex, known: Mapping[str, Any] | None, budget: int, *,
                     clock, report: dict) -> int:
    """Page through one line's search within ``budget`` calls. Returns the calls made.

    Each page is reserved, fetched, matched and saved with the line's new position in one
    transaction, so a failure never leaves a page half recorded and a retry continues where the
    last saved page ended. Saving a listing already stored today changes nothing.
    """
    offset = int((known or {}).get("next_offset") or 0)
    seen = int((known or {}).get("listings_seen") or 0)
    matched = int((known or {}).get("listings_matched") or 0)
    calls = 0
    line_report = report["lines"].setdefault(f"{index.season}/{index.line_slug}", {
        "pages": 0, "listings": 0, "matched": 0, "stored": 0})
    while calls < min(budget, LINE_MAX_CALLS_PER_PASS):
        await session.reserve()
        calls += 1
        payload = await client.search_items(query=index.query, limit=PAGE_SIZE, offset=offset,
                                            item_location_country="GB", fixed_price_only=True)
        observed = clock()
        summaries = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
        total = payload.get("total", 0) if isinstance(payload, dict) else None
        if (not isinstance(summaries, list) or len(summaries) > PAGE_SIZE
                or type(total) is not int or total < 0):
            raise StopPass("INVALID_BROWSE_SUMMARIES")
        observations, rejected = match_page(summaries, index, now=observed)
        reachable = min(total, MAX_RESULTS)
        next_offset = offset + PAGE_SIZE
        finished = not summaries or next_offset >= reachable or next_offset + PAGE_SIZE > MAX_RESULTS
        seen, matched = seen + len(summaries), matched + len(observations)
        # A line whose listings almost never name one card is rested as swept (seven days):
        # the calls go to lines that yield. Nothing about what counts as a match changes.
        low_yield = not finished and seen >= LOW_YIELD_MIN_SEEN and matched * LOW_YIELD_ONE_IN < seen
        finished = finished or low_yield
        stored = await session.save_page(
            index, observations, observed,
            {"next_offset": 0 if finished else next_offset, "completed": finished, "total": total,
             "truncated": total > MAX_RESULTS, "listings": len(summaries), "matched": len(observations)})
        line_report["pages"] += 1
        line_report["listings"] += len(summaries)
        line_report["matched"] += len(observations)
        line_report["stored"] += stored
        line_report["total"] = total
        report["listings"] += len(summaries)
        report["matched"] += len(observations)
        report["stored"] += stored
        for code, count in rejected.items():
            report["rejections"][code] = report["rejections"].get(code, 0) + count
        if finished:
            line_report["completed"] = True
            if low_yield:
                line_report["low_yield"] = True
            break
        offset = next_offset
    return calls


async def sweep_pass(session, client, indexes: Iterable[LineIndex], state, max_calls: int, *, clock,
                     reset: datetime | None = None) -> dict:
    """Sweep ``indexes`` in order within ``max_calls``. Always returns a report.

    On a 429 the report carries ``resume_after`` (eBay's Retry-After, else ``reset``, else the
    next 08:00 UTC); ``run_once`` asks nothing before then."""
    report = {"version": 1, "job": JOB, "status": "COMPLETE", "requests": 0, "listings": 0, "matched": 0,
              "stored": 0, "lines": {}, "rejections": {}}
    try:
        for index in indexes:
            left = max_calls - report["requests"]
            if left < 1:
                report.update(status="INCOMPLETE", stop_reason="REQUEST_LIMIT")
                break
            before = session.reserved
            try:
                await sweep_line(session, client, index, state.get((index.season, index.line_slug)), left,
                                 clock=clock, report=report)
            finally:
                report["requests"] += session.reserved - before
    except EbayApiError as exc:
        report.update(status="STOPPED", stop_reason="EBAY_PROVIDER_ERROR", provider_status=exc.status_code)
        if exc.retry_after_seconds is not None:
            report["retry_after_seconds"] = exc.retry_after_seconds
        if exc.status_code == 429:
            report["resume_after"] = resume_after(exc, clock(), reset).isoformat()
    except StopPass as exc:
        report.update(status="STOPPED", stop_reason=exc.code)
    except Exception as exc:  # noqa: BLE001 - the receipt must still be written
        report.update(status="FAILED", stop_reason="FOOTBALL_LISTING_SWEEP_FAILED", error_class=type(exc).__name__)
    return report


# --- storage ------------------------------------------------------------------------------------------

READY_SQL = ("select to_regprocedure('tcg.record_football_listing_page(uuid,timestamp with time zone,jsonb,text,"
             "text,integer,boolean,integer,boolean,integer,integer)') is not null")
# This job's calls inside eBay's current window ($1 = the window's start), not the UTC day.
USED_SQL = """select coalesce(sum(requests),0)::int from tcg.reference_asking_runs
 where started_at>=$1::timestamptz and report->>'job'=$2"""
# The newest receipt of this job that set a cool-down (a 429). Only receipts that asked count.
COOL_DOWN_SQL = """select max((report->>'resume_after')::timestamptz) from tcg.reference_asking_runs
 where report->>'job'=$1 and report ? 'resume_after' and started_at>=$2::timestamptz"""
# Lines holding a football price that is still shown ($1 = now): kept fresh (plan_lines ``priced``).
PRICED_LINES_SQL = """select distinct o.season,o.line_slug
 from tcg.football_listing_prices p
 join tcg.football_listing_observations o on o.provider_card_id=p.provider_card_id
 where p.expires_at>$1 and o.observed_at>=p.expires_at-interval '4 days'"""
STATE_SQL = """select season,line_slug,next_offset,last_completed_at,last_total,listings_seen,listings_matched
 from tcg.football_listing_sweep_state"""
COLUMNS = ("provider_card_id", "checklist_id", "scc_set_id", "manufacturer", "product_line", "subset", "player",
           "card_number", "parallel", "parallel_set_id", "print_run", "is_rookie", "is_autograph",
           "is_memorabilia", "grade_company", "grade", "item_id", "seller_hash", "title", "condition",
           "price_gbp_minor", "shipping_gbp_minor", "match_basis")
# One page and the line's new position in one database call (SECURITY DEFINER, platform admin only;
# a listing already stored today is skipped by the function, which returns how many were new).
RECORD_SQL = "select tcg.record_football_listing_page($1,$2,$3::jsonb,$4,$5,$6,$7,$8,$9,$10,$11)"


class PgSession:
    """One run on the shared asking ledger (``catalogue_asking.Store`` does the reserving)."""

    def __init__(self, connection, actor, run_id):
        self.store, self.connection, self.actor, self.run_id = Store(connection, actor), connection, actor, run_id
        self.reserved = 0

    async def reserve(self):
        await self.store.reserve(self.run_id)
        self.reserved += 1

    async def save_page(self, index, observations, observed, position) -> int:
        rows = [{column: row[column] for column in COLUMNS} for row in observations]
        async with self.store.transaction():
            stored = await self.connection.fetchval(
                RECORD_SQL, self.run_id, observed, json.dumps(rows, ensure_ascii=False), index.season,
                index.line_slug, position["next_offset"], position["completed"], position["total"],
                position["truncated"], position["listings"], position["matched"])
        if type(stored) is not int or not 0 <= stored <= len(rows):
            raise StopPass("OBSERVATION_WRITE_MISMATCH")
        return stored


def _now():
    return datetime.now(timezone.utc)


async def _hidden(stage) -> set[tuple[str, str]]:
    """Hidden lines while the hide switch is on. Unreadable with the switch on: StopPass (no call)."""
    from . import football_line_hides as hides
    if not hides.enabled():
        return set()
    reader = getattr(stage, "hidden_lines", None)
    try:
        return set(await reader()) if reader else set()
    except Exception as exc:  # noqa: BLE001 - fail closed: never sweep a line that may be hidden
        raise StopPass("LINE_HIDES_UNREADABLE") from exc


async def run_once(pool, actor, settings, *, client=None, stage=None, clock=_now, lock_name=None,
                   quota_reader=None) -> dict:
    """One pass. Does nothing while the switch is off, the migration is missing, a hold is on,
    a 429 cool-down is running, or eBay's window has no room once the cards are served."""
    from .database_capacity import operator_bulk_hold_requested
    from .db import user_connection
    from .reference_asking_backfill import LOCK_NAME
    if not enabled(settings):
        return {"status": "DISABLED"}
    if operator_bulk_hold_requested():
        return {"status": "BULK_HOLD"}
    actor = UUID(str(actor))
    now = clock()
    share = daily_calls(settings)
    if share < 1:
        return {"status": "DAILY_CALLS_USED", "share": share}
    async with user_connection(pool, actor, "football-listing-sweep-" + str(uuid4())) as connection:
        if not await connection.fetchval(READY_SQL):
            return {"status": "MIGRATION_MISSING"}
        cooling = await connection.fetchval(COOL_DOWN_SQL, JOB, now - timedelta(days=2))
        if cooling is not None and cooling > now:
            # eBay said 429: nothing is asked (not even the allowance) until it has reset.
            return {"status": "COOLING_DOWN", "resume_after": cooling.isoformat()}
        state = {(row["season"], row["line_slug"]): dict(row) for row in await connection.fetch(STATE_SQL)}
    if client is None:
        from .reference_asking_schedule import browse_client
        client = browse_client(settings)
    if quota_reader is None:
        from .reference_asking_backfill import read_browse_quota as quota_reader
    try:
        window = browse_window(await quota_reader(client), now)
    except StopPass as exc:
        return {"status": "SKIPPED", "stop_reason": exc.code}
    except Exception as exc:  # noqa: BLE001 - an unreadable allowance means no Browse call (fail closed)
        return {"status": "SKIPPED", "stop_reason": "BROWSE_QUOTA_UNREADABLE", "error_class": type(exc).__name__}
    window_start = window["reset"] - timedelta(seconds=window["seconds"])
    if ebay_shares.enabled():
        # Fair shares (ebay_shares): football's guaranteed minimum in eBay's window, protected from
        # the others until the release point, plus a quarter of what is released. Fail closed.
        try:
            async with user_connection(pool, actor, "football-listing-sweep-" + str(uuid4())) as connection:
                usage = await ebay_shares.read_usage(connection, window_start)
        except Exception:  # noqa: BLE001 - ShareRefused or the database: no call
            return {"status": "SKIPPED", "stop_reason": "SHARE_COUNTER_UNREADABLE"}
        budget, plan = ebay_shares.paced_allowance(ebay_shares.FOOTBALL, window, usage, now,
                                                   pass_max_calls=PASS_MAX_CALLS, pace_seconds=LOOP_SECONDS)
        plan["shares"] = ebay_shares.summary()
        plan["reset"] = window["reset"].isoformat()
    else:
        async with user_connection(pool, actor, "football-listing-sweep-" + str(uuid4())) as connection:
            used = int(await connection.fetchval(USED_SQL, window_start, JOB) or 0)
        budget, plan = plan_budget(window, used, share, now)
    if budget < 1:
        return {"status": plan.get("reason") or "NO_ROOM", **plan}
    if stage is None:
        from .football_checklist import PgStageStore
        stage = PgStageStore(pool, actor)
    seasons = {season: known for season, known in (await stage.seasons_state()).items()
               if known.get("status") == "PUBLISHED"}
    # Lines hidden as non-UK product (football_line_hides) are never asked about.
    try:
        hidden = await _hidden(stage)
    except StopPass as exc:
        return {"status": "SKIPPED", "stop_reason": exc.code}
    keys = [(season, slug) for season, known in seasons.items() for slug in known.get("line_slugs") or []
            if (season, slug) not in hidden]
    keep_fresh = keep_fresh_enabled()
    priced: set[tuple[str, str]] = set()
    if keep_fresh:
        # Order only, never a gate: unreadable means today's order (productive lines kept fresh).
        try:
            async with user_connection(pool, actor, "football-listing-sweep-" + str(uuid4())) as connection:
                priced = {(row["season"], row["line_slug"]) for row in await connection.fetch(PRICED_LINES_SQL, now)}
        except Exception as exc:  # noqa: BLE001
            log.warning("FOOTBALL_LISTING_SWEEP_PRICED_LINES_UNREADABLE type=%s", type(exc).__name__)
    order = plan_lines(keys, state, now, keep_fresh=keep_fresh, priced=priced)
    if not order:
        return {"status": "NOTHING_DUE"}
    # One season's staged lines per pass (a season is at most a few dozen lines).
    season = order[0][0]
    from .football_checklist import parallel_linking_enabled, publishable_lines
    from .football_parallel_links import view_line
    lines = await stage.staged_lines([season])
    aliases, linking = aliases_enabled(), parallel_linking_enabled()

    def build_indexes() -> list[LineIndex]:
        names = [display_line_name(line) if aliases else str(line.get("line_name") or "") for line in lines]
        by_slug = {line["line_slug"]: view_line(line, linking=linking) for line in publishable_lines(lines)
                   if (line["season"], line["line_slug"]) not in hidden}
        return [LineIndex(by_slug[slug], names, aliases=aliases) for key_season, slug in order
                if key_season == season and slug in by_slug]
    indexes = await asyncio.to_thread(build_indexes)
    if not indexes:
        return {"status": "NOTHING_DUE", "season": season}
    lock_name = lock_name or LOCK_NAME
    async with pool.acquire() as connection:
        if not await connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", lock_name):
            return {"status": "SKIPPED", "stop_reason": "ASKING_COLLECTOR_RUNNING"}
        try:
            run_id = uuid4()
            session = PgSession(connection, actor, run_id)
            opening = {"version": 1, "job": JOB, "status": "RUNNING", "season": season,
                       "lines": [index.line_slug for index in indexes], "plan": plan}
            try:
                await session.store.open_run(run_id, opening)
            except StopPass as exc:
                return {"status": "STOPPED", "stop_reason": exc.code}
            report = await sweep_pass(session, client, indexes, state, budget, clock=clock, reset=window["reset"])
            report.update(run_id=str(run_id), season=season, plan=plan)
            try:
                await session.store.finish(run_id, report["status"], report)
            except Exception as exc:  # noqa: BLE001
                report["receipt_persistence_error"] = type(exc).__name__
        finally:
            await connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", lock_name)
    log.warning("FOOTBALL_LISTING_SWEEP %s", json.dumps(report, sort_keys=True, default=str)[:4000])
    return report


async def run_loop(pool, settings, actor) -> None:
    """Started from main.py. Quiet while the switch is off."""
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        try:
            if enabled(settings):
                await run_once(pool, actor, settings)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a background loop must keep running
            log.error("FOOTBALL_LISTING_SWEEP_FAILED type=%s detail=%s", type(exc).__name__, str(exc)[:300])
        await asyncio.sleep(LOOP_SECONDS)
