"""Naruto card prices from an eBay UK sweep by set (24 Dec 2026; switch off).

Owner decision (24 Dec 2026), told the only route for Naruto is an eBay UK sweep by set like
football's: "Let's do that then". NARUTO_KAYOU (2,679 rows) and NARUTO_BANDAI_LEGACY (4,487 rows)
have no price and no other source (docs/PRICING_NEW_SOURCES_20261224.md section 2).

Design, modelled on ``football_listing_sweep.py``: one Browse search per unit, 200 listings a call,
at most ``UNIT_MAX_PAGES`` pages, and every listing tied to at most one catalogue row.

* Units. Kayou: one search per printed code family ("naruto kayou NRB09" covers NRB09-UR-001 and
  NRB09-R-034; "naruto kayou AR" covers the AR-0nn cards of every tier, whose numbers do not repeat).
  Bandai legacy: one search per set ("naruto curse of the sand"; one-word set names add "ccg").
* Identity (CLAUDE.md section 9), from the title only, never by name alone:
    - exactly one printed code of the line is written (``SR-055``, ``SR055``, ``SR 055``,
      ``NRB09-R-034``; Bandai ``J-387``, ``N145``); a second code, or an unknown code-like token,
      refuses the listing (pick-your-card listings);
    - every significant word of that row's card name is written;
    - a Bandai number reprinted in several sets with the same name needs that set's name written;
    - a code shared by two rows with the same name (Kayou "AR-001" and "AR-001 (Silver)") is never
      matched: the code does not tell the treatments apart (``VARIANT_SHARES_CODE``);
    - a treatment word the row does not carry refuses the listing (Kayou: silver, gold, signed,
      misprint...; Bandai: also 1st edition, parallel, alternate art; foil/holo only on Super Rare);
    - another language or the other Naruto line named refuses it.
  Lots, bundles, sealed product, packs, proxies/custom, graded, auctions and non-UK listings are
  refused (the shared card rules ``_MULTI_RE``, ``NOT_THE_CARD``, ``graded_trigger``,
  ``listing_terms``, plus sealed words here). Every refusal is counted by reason in the receipt.
* Price: the football rule exactly (``football_prices``): eBay says ungraded or new and the title
  names no worse condition; one listing per seller; outliers removed; three or more independent
  sellers and the spread limits (``aggregate_comparables``, the median), or with
  ``TCG_NARUTO_MIN_SELLERS=2`` exactly two sellers that agree (``football_prices.two_seller_figure``,
  the lower ask). Three-day life (the card asking life). GBP delivered, an asking price, not sold.
* Calls: only from the eBay shares mechanism (``ebay_shares``, consumer NARUTO,
  ``TCG_EBAY_SHARE_NARUTO``, default 0 = no call). Every call is reserved on the shared asking ledger
  before it is made (job ``NARUTO_SET_SWEEP_V1``), so the ledger's daily ceiling and eBay's own
  remaining allowance both cap it. Shares off, counter unreadable, allowance unreadable, a 429
  cool-down, the bulk hold or the asking collector running: no call.
* Write: the existing identity-guarded catalogue write (``pokewallet_one_piece_market.WRITE_SQL``)
  into ``tcg.reference_catalogue_prices``, source ``DROP_RATE_NARUTO_UK_ASKING_V1``. It refuses a row
  whose identity changed, never replaces another source's positive price, and a rerun replaces only
  its own older rows. Rows holding another fresh price are skipped. No inventory, owner, store price,
  Shopify, listing or settlement row is read or written; stock values never read this source.
  No migration.
* Re-read: a unit that priced anything is due again after ``RESWEEP_PRICED`` (60 h, inside the
  three-day life); others after seven days. Unit state lives in the newest receipt
  (``tcg.reference_sync_runs``, source ``NARUTO_SET_SWEEP``); a receipt that cannot be read means no call.

Switches: ``TCG_NARUTO_SET_SWEEP_ENABLED`` (default off: no call, no read, no write) and
``TCG_NARUTO_SET_SWEEP_APPLY_ENABLED`` (default off: a dry run that spends calls and writes only its
receipts, to measure yield first). Yield is unmeasured: eBay cannot be called from where this was built.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from uuid import UUID, uuid4

from . import ebay_shares, ebay_window
from .catalogue_asking import NOT_THE_CARD, StopPass, Store
from .ebay_official_client import EbayApiError
from .football_prices import (
    ACCEPTED_CONDITIONS, ALLOWED_MIN_SELLERS, BELOW_MINT, MIN_SELLERS, _NOT_MINT, two_seller_figure,
)
from .reference_asking_estimator import TTL, _MULTI_RE, _phrase, _text, aggregate_comparables, graded_trigger, listing_terms

log = logging.getLogger(__name__)

ENABLED_SETTING = "TCG_NARUTO_SET_SWEEP_ENABLED"
APPLY_SETTING = "TCG_NARUTO_SET_SWEEP_APPLY_ENABLED"
MIN_SELLERS_SETTING = "TCG_NARUTO_MIN_SELLERS"
JOB = "NARUTO_SET_SWEEP_V1"                 # ledger job (ebay_shares consumer NARUTO)
RECEIPT_SOURCE = "NARUTO_SET_SWEEP"         # tcg.reference_sync_runs source (unit state + report)
SOURCE = "DROP_RATE_NARUTO_UK_ASKING_V1"    # quotes->0->>'source' in tcg.reference_catalogue_prices
METHOD_VERSION = "NARUTO_EBAY_UK_ASK_V1"
METHOD_VERSION_TWO = "NARUTO_EBAY_UK_ASK_2S_V1"
MATCH_BASIS = "EBAY_UK_TITLE_PRINTED_CODE_AND_NAME_V1"
KAYOU, BANDAI = "NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY"
SYSTEMS = (KAYOU, BANDAI)
PAGE_SIZE = 200
MAX_RESULTS = 10_000
UNIT_MAX_PAGES = 5                          # at most 1,000 listings per unit per read
PASS_MAX_CALLS = 30
LOOP_FIRST_DELAY_SECONDS = 1500
LOOP_SECONDS = 1200
LIFE = TTL                                  # three days, the card asking life
RESWEEP_PRICED = timedelta(hours=60)
RESWEEP = timedelta(days=7)
EVIDENCE_ITEMS = 20
TITLE_LIMIT = 160
_ON = {"1", "true", "yes", "on"}

# Words that never name a single raw card here (the shared lists cover lots, packs, proxies...).
_SEALED = re.compile(r"\b(?:booster|boosters|sealed|box|boxes|"
                     r"fan\s*made|fanmade|orica|unofficial|handmade|homemade|replica|bulk|wholesale|"
                     r"complete|full\s+set)\b", re.I)
_NAME_IGNORED = frozenset({"the", "of", "a", "an", "and", "to", "in", "on", "no", "style", "jutsu"})
# Treatments the printed code does not tell apart (allowed only when the row itself carries them).
_KAYOU_TREATMENTS = frozenset({"silver", "gold", "signed", "signature", "autograph", "auto", "misprint", "error",
                               "stamped", "stamp", "promo", "prize", "sample"})
_BANDAI_TREATMENTS = _KAYOU_TREATMENTS | frozenset({"1st", "first", "foil", "holo", "holographic", "parallel",
                                                    "alt", "alternate", "limited", "reverse"})
_BANDAI_FOIL = frozenset({"foil", "holo", "holographic"})
_OTHER_LANGUAGE = {KAYOU: frozenset({"english", "japanese", "japan", "korean", "bandai"}),
                   BANDAI: frozenset({"japanese", "japan", "chinese", "korean", "kayou", "french", "german",
                                      "italian", "spanish"})}
_CODE_LIKE = re.compile(r"^[A-Z0-9]*[A-Z][A-Z0-9]*\d{3,4}[A-Z]?$")
_VARIANT = re.compile(r"\s*\(([^)]*)\)\s*$")


def _flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in _ON


def enabled() -> bool:
    return _flag(ENABLED_SETTING)


def apply_enabled() -> bool:
    return _flag(APPLY_SETTING)


def min_sellers() -> int:
    """2 or 3 (default 3; anything else is 3). The owner may set 2, as for football."""
    raw = os.getenv(MIN_SELLERS_SETTING, "").strip()
    return int(raw) if raw in {"2", "3"} else MIN_SELLERS


# --- the catalogue ---------------------------------------------------------------------------------

def canonical(code: Any) -> str:
    """A printed code without the diamond mark, the "(Silver)" suffix, case or separators."""
    text = _VARIANT.sub("", unicodedata.normalize("NFKC", str(code or ""))).replace("◇", "").upper()
    return re.sub(r"[^A-Z0-9]", "", text)


def variant_label(code: Any) -> str | None:
    found = _VARIANT.search(str(code or ""))
    return found[1].strip().casefold() if found else None


def name_words(name: Any) -> frozenset[str]:
    return frozenset(word for word in _text(str(name or "")).split() if word not in _NAME_IGNORED)


def unit_of(ref: Mapping[str, Any]) -> tuple[str, str] | None:
    """``(unit key, eBay query)`` of one catalogue row, or None when it cannot be searched."""
    system = ref.get("system_code")
    if system == KAYOU:
        code = _VARIANT.sub("", str(ref.get("card_number") or "")).replace("◇", "").upper().strip()
        parts = [part for part in re.split(r"[-\s]+", code) if part]
        if len(parts) < 2 or not re.fullmatch(r"[A-Z]*\d{3}[A-Z]?", parts[-1]):
            return None
        if re.fullmatch(r"[A-Z]{2,4}\d{2}", parts[0]):        # NRB09-..., NRZ07-...
            family = parts[0]
        else:
            letters = re.match(r"[A-Z]*", parts[-1])[0]
            family = "-".join(parts[:-1] + ([letters] if letters else []))
        if not re.fullmatch(r"[A-Z0-9+-]{1,16}", family):
            return None
        return f"{KAYOU}:{family}", f"naruto kayou {family}"
    if system == BANDAI:
        set_name = " ".join(str(ref.get("set_name") or "").split())
        set_id = str(ref.get("set_id") or "")
        if not set_name or not set_id:
            return None
        words = name_words(set_name)
        query = f"naruto {set_name}" if len(words) >= 2 else f"naruto ccg {set_name}"
        return f"{BANDAI}:{set_id}", query[:100]
    return None


class Catalogue:
    """Every searchable Naruto row, by line and printed code, and the units to search."""

    def __init__(self, refs: Iterable[Mapping[str, Any]]):
        self.by_code: dict[str, dict[str, list[dict]]] = {system: defaultdict(list) for system in SYSTEMS}
        self.units: dict[str, dict] = {}
        for ref in refs:
            if not isinstance(ref, Mapping) or ref.get("system_code") not in SYSTEMS:
                continue
            code = canonical(ref.get("card_number"))
            if not code or not _CODE_LIKE.match(code):
                continue
            unit = unit_of(ref)
            # Every row with a code is indexed, searchable or not, so a listing can never be given to
            # one row while another row shares its code ("SLR-001" and "SLR+-001" both read SLR001).
            row = dict(ref, _code=code, _variant=variant_label(ref.get("card_number")),
                      _name=name_words(ref.get("name")), _set=name_words(ref.get("set_name")),
                      _unit=unit[0] if unit else None)
            self.by_code[ref["system_code"]][code].append(row)
            if unit is None:
                continue
            entry = self.units.setdefault(unit[0], {"key": unit[0], "system": ref["system_code"], "query": unit[1],
                                                    "rows": 0})
            entry["rows"] += 1

    def rows(self, unit: str) -> list[dict]:
        return [row for codes in self.by_code.values() for rows in codes.values() for row in rows if row["_unit"] == unit]


# --- matching ---------------------------------------------------------------------------------------

def _tokens(title: str) -> list[str]:
    text = unicodedata.normalize("NFKC", title).replace("◇", " ").upper()
    return [token for token in re.split(r"[^A-Z0-9-]+", text) if token.strip("-")]


def written_codes(title: str, codes: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """``(catalogue codes written, other code-like tokens)``. A code inside a longer written code
    ("AR-001" inside "NRZ07-AR-001") does not count separately."""
    tokens = _tokens(title)
    spans = []
    for start in range(len(tokens)):
        for size in (1, 2, 3):
            if start + size > len(tokens):
                break
            joined = re.sub(r"[^A-Z0-9]", "", "".join(tokens[start:start + size]))
            if joined in codes:
                spans.append((start, start + size, joined))
    kept = {code for s, e, code in spans
            if not any((s2 <= s and e <= e2) and (e2 - s2 > e - s) for s2, e2, _ in spans)}
    covered = {i for s, e, code in spans if code in kept for i in range(s, e)}
    unknown = set()
    for index, token in enumerate(tokens):
        for piece in [token, *token.split("-")]:
            flat = re.sub(r"[^A-Z0-9]", "", piece)
            if index not in covered and _CODE_LIKE.match(flat) and flat not in codes:
                unknown.add(flat)
    return kept, unknown


def _row_treatments(row: Mapping[str, Any]) -> set[str]:
    words = set(_text(" ".join(str(row.get(k) or "") for k in ("set_name", "rarity"))).split())
    if row.get("_variant"):
        words |= set(_text(row["_variant"]).split())
    return words


def match_listing(row: Any, catalogue: Catalogue, system: str, *, now: datetime):
    """``(observation, None)`` for a listing of exactly one catalogue row, else ``(None, reason)``."""
    raw = row.get("title") if isinstance(row, Mapping) else None
    if not isinstance(raw, str) or not _text(raw):
        return None, "MISSING_TITLE"
    title = _text(raw)
    words = set(title.split())
    if _MULTI_RE.search(title) or NOT_THE_CARD.search(title):
        return None, "MULTI_ITEM_OR_NOT_THE_CARD"
    if _SEALED.search(title):
        return None, "SEALED_OR_NOT_A_SINGLE"
    if graded_trigger(row):
        return None, "GRADED"
    if words & _OTHER_LANGUAGE[system]:
        return None, "OTHER_LANGUAGE_OR_LINE"
    codes, unknown = written_codes(raw, catalogue.by_code[system])
    if not codes:
        return None, "OTHER_CODE_WRITTEN" if unknown else "CODE_NOT_WRITTEN"
    if len(codes) > 1:
        return None, "SEVERAL_CODES"
    if unknown:
        return None, "OTHER_CODE_WRITTEN"
    code = next(iter(codes))
    rows = catalogue.by_code[system][code]
    named = [r for r in rows if r["_name"] and r["_name"] <= words]
    if not named:
        return None, "NAME_NOT_WRITTEN" if all(r["_name"] for r in rows) else "NAME_TOO_SHORT"
    if len(named) > 1:
        if any(r["_variant"] for r in named) or len({r["set_id"] for r in named}) == 1:
            return None, "VARIANT_SHARES_CODE"
        in_set = [r for r in named if r["_set"] and r["_set"] <= words]
        if len(in_set) != 1:
            return None, "REPRINT_SET_NOT_WRITTEN"
        named = in_set
    ref = named[0]
    treatments = _KAYOU_TREATMENTS if system == KAYOU else _BANDAI_TREATMENTS
    stated = (words & treatments) - _row_treatments(ref)
    if system == BANDAI and str(ref.get("rarity") or "").casefold() == "super rare":
        stated -= _BANDAI_FOIL
    if stated or "1st edition" in title or "first edition" in title:
        return None, "TREATMENT_NOT_IN_ROW"
    listing, reason = listing_terms(row, now)
    if reason:
        return None, reason
    condition = row.get("condition")
    return {"provider": ref["provider"], "system_code": ref["system_code"], "language": ref["language"],
            "provider_id": ref["provider_id"], "unit": ref["_unit"], "item_id": listing["item_id"],
            "seller_hash": listing["seller_hash"], "title": raw.strip()[:TITLE_LIMIT],
            "condition": condition[:60] if isinstance(condition, str) else None,
            "price_gbp_minor": listing["price_gbp_minor"], "shipping_gbp_minor": listing["shipping_gbp_minor"],
            "observed_at": now}, None


def match_page(summaries: Iterable[Any], catalogue: Catalogue, system: str, *, now: datetime):
    observations, rejected, seen = [], Counter(), set()
    for row in summaries:
        if not isinstance(row, Mapping):
            rejected["INVALID_ROW"] += 1
            continue
        observation, reason = match_listing(row, catalogue, system, now=now)
        if reason:
            rejected[reason] += 1
        elif observation["item_id"] in seen:
            rejected["DUPLICATE_ITEM"] += 1
        else:
            seen.add(observation["item_id"])
            observations.append(observation)
    return observations, dict(rejected)


# --- the price (the football rule) ------------------------------------------------------------------

def condition_problem(row: Mapping[str, Any]) -> str | None:
    condition = row.get("condition")
    if not isinstance(condition, str) or condition.strip().casefold() not in ACCEPTED_CONDITIONS:
        return "CONDITION_NOT_STATED_RAW"
    title = _text(row.get("title"))
    if _NOT_MINT.search(title) or any(_phrase(title, term) for term in BELOW_MINT):
        return "CONDITION_BELOW_MINT"
    return None


def price_rows(observations: Iterable[Mapping[str, Any]], *, now: datetime,
               minimum: int = MIN_SELLERS) -> tuple[dict[str, dict], dict]:
    """``({provider_id: figure}, report)`` from one unit's observations. Pure and deterministic."""
    if minimum not in ALLOWED_MIN_SELLERS:
        raise ValueError("minimum sellers must be 2 or 3")
    rejected, groups = Counter(), defaultdict(dict)
    for row in observations:
        reason = condition_problem(row)
        if reason:
            rejected[reason] += 1
            continue
        if row["observed_at"] <= now - LIFE or row["observed_at"] > now:
            rejected["STALE_OBSERVATION"] += 1
            continue
        groups[row["provider_id"]][row["item_id"]] = dict(row)
    figures, outcomes = {}, Counter()
    for provider_id in sorted(groups):
        by_id = {item: [{**row, "finish": "Normal", "delivered_gbp_minor": row["price_gbp_minor"] + row["shipping_gbp_minor"]}]
                 for item, row in groups[provider_id].items()}
        newest = max(row["observed_at"] for row in groups[provider_id].values())
        result = aggregate_comparables({}, by_id, Counter(), newest)
        status, two = result.get("status") or "READY", None
        if status == "INSUFFICIENT_COMPARABLES" and minimum == 2 and len(result.get("comparables") or ()) == 2:
            two, reason = two_seller_figure(result["comparables"])
            status = "READY" if two else reason
        if status != "READY":
            outcomes[status] += 1
            continue
        kept = result["comparables"]
        seen = [groups[provider_id][row["item_id"]]["observed_at"] for row in kept]
        if min(seen) + LIFE <= now or len(kept) < minimum:
            outcomes["STALE_EVIDENCE"] += 1
            continue
        delivered = sorted(row["delivered_gbp_minor"] for row in kept)
        if two:
            price, rule, method, confidence = two["price"], "football_prices.two_seller_figure", METHOD_VERSION_TWO, "LOW"
            outcomes["READY_TWO_SELLERS"] += 1
        else:
            price, rule, method = result["price_gbp_minor"], "reference_asking_estimator.aggregate_comparables", METHOD_VERSION
            confidence = result["confidence"]
        outcomes["READY"] += 1
        figures[provider_id] = {
            "price_minor": price, "seller_count": len(kept), "observed_low_minor": delivered[0],
            "observed_high_minor": delivered[-1], "confidence": confidence, "rule": rule, "method_version": method,
            "minimum_sellers": minimum, "evidence_from": min(seen), "expires_at": min(seen) + LIFE,
            "sellers_before_outliers": max(result.get("matched_seller_count_before_outliers") or 0, len(kept)),
            "items": [{"item_id": row["item_id"], "delivered_minor": row["delivered_gbp_minor"]}
                      for row in kept[:EVIDENCE_ITEMS]]}
    return figures, {"observations_rejected": dict(sorted(rejected.items())), "rows_seen": len(groups),
                     "rows_priced": len(figures), "outcomes": dict(sorted(outcomes.items()))}


def quote_for(ref: Mapping[str, Any], figure: Mapping[str, Any], unit: Mapping[str, Any], observed: datetime) -> dict:
    """The catalogue quote (``quotes[0]``) for one row: founder screens read basis and sellers here."""
    sellers = figure["seller_count"]
    return {"source": SOURCE, "quote_type": "ACTIVE_ASKING_NOT_SOLD", "currency": "GBP",
            "price_minor": figure["price_minor"], "seller_count": sellers,
            "basis": f"Raw · UK eBay asking · {sellers} sellers · " + ("lower ask" if sellers == 2 else "median"),
            "observed_low_minor": figure["observed_low_minor"], "observed_high_minor": figure["observed_high_minor"],
            "confidence": figure["confidence"], "rule": figure["rule"], "method_version": figure["method_version"],
            "minimum_sellers": figure["minimum_sellers"], "sellers_before_outliers": figure["sellers_before_outliers"],
            "match_basis": MATCH_BASIS, "query": unit["query"], "unit": unit["key"],
            "observed_at": observed.isoformat(), "expires_after_days": LIFE.days,
            "physical_valuation_eligible": False, "items": figure["items"],
            "reference_identity": {"name": ref["name"], "set_id": ref["set_id"], "card_number": ref["card_number"],
                                   "set_name": ref["set_name"]}}


# --- order of work ----------------------------------------------------------------------------------

def plan_units(catalogue: Catalogue, state: Mapping[str, Any], now: datetime) -> list[dict]:
    """Units due, in order: never read first (Kayou before Bandai, most rows first), then the longest
    since read. A unit that priced anything is due after 60 hours, any other after seven days."""
    due = []
    for key, unit in catalogue.units.items():
        known = state.get(key) if isinstance(state.get(key), Mapping) else {}
        read_at = _parse_time(known.get("read_at"))
        if read_at is not None:
            rest = RESWEEP_PRICED if int(known.get("priced") or 0) > 0 else RESWEEP
            if now - read_at < rest:
                continue
        group = 0 if read_at is None else 1
        age = 0 if read_at is None else -(now - read_at).total_seconds()
        due.append(((group, SYSTEMS.index(unit["system"]), age, -unit["rows"], key), unit))
    return [unit for _, unit in sorted(due, key=lambda pair: pair[0])]


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def pages_needed(known: Mapping[str, Any] | None) -> int:
    """Calls a unit is expected to take: its last read's pages, else the most a unit may take."""
    pages = (known or {}).get("pages")
    return pages if type(pages) is int and 1 <= pages <= UNIT_MAX_PAGES else UNIT_MAX_PAGES


# --- one unit, one pass ------------------------------------------------------------------------------

async def read_unit(session, client, catalogue: Catalogue, unit: Mapping[str, Any], *, clock) -> dict:
    """All pages of one unit (at most ``UNIT_MAX_PAGES``). Raises on a provider or ledger failure,
    so a unit is priced only from a complete read."""
    observations, rejected, offset, pages, listings, total = [], Counter(), 0, 0, 0, 0
    observed = clock()
    while pages < UNIT_MAX_PAGES:
        await session.reserve()
        pages += 1
        payload = await client.search_items(query=unit["query"], limit=PAGE_SIZE, offset=offset,
                                            item_location_country="GB", fixed_price_only=True)
        summaries = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
        total = payload.get("total", 0) if isinstance(payload, dict) else None
        if (not isinstance(summaries, list) or len(summaries) > PAGE_SIZE
                or type(total) is not int or total < 0):
            raise StopPass("INVALID_BROWSE_SUMMARIES")
        found, reasons = match_page(summaries, catalogue, unit["system"], now=observed)
        observations.extend(found)
        rejected.update(reasons)
        listings += len(summaries)
        offset += PAGE_SIZE
        if not summaries or offset >= min(total, MAX_RESULTS):
            break
    # One listing counts once in a unit even if two pages both showed it.
    unique = {}
    for row in observations:
        unique.setdefault(row["item_id"], row)
    return {"observations": list(unique.values()), "rejections": dict(rejected), "pages": pages,
            "listings": listings, "total": total, "truncated": total > pages * PAGE_SIZE, "observed": observed}


READ_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.name,r.set_id,r.card_number,
 r.rarity,r.image_url,s.name as set_name,
 (coalesce(p.market_value_minor,0)>0 and p.expires_at>now()) as has_detail,
 (coalesce(b.market_value_minor,0)>0 and b.expires_at>now()
  and coalesce(b.quotes->0->>'source','')<>'DROP_RATE_NARUTO_UK_ASKING_V1') as has_other_catalogue,
 (coalesce(b.market_value_minor,0)>0
  and coalesce(b.quotes->0->>'source','')<>'DROP_RATE_NARUTO_UK_ASKING_V1') as has_other_any
 from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 left join tcg.reference_market_prices p using(provider,system_code,language,provider_id)
 left join tcg.reference_catalogue_prices b using(provider,system_code,language,provider_id)
 where r.system_code in ('NARUTO_KAYOU','NARUTO_BANDAI_LEGACY')
 and (s.release_date is null or s.release_date<=current_date)"""
LAST_RECEIPT_SQL = """select started_at,report from tcg.reference_sync_runs
 where source=$1 order by started_at desc limit 1"""
RECEIPT_SQL = """insert into tcg.reference_sync_runs(source,status,finished_at,sets_loaded,cards_loaded,report)
 values($1,$2,now(),$3,$4,$5::jsonb) returning id"""
COOL_DOWN_SQL = """select max((report->>'resume_after')::timestamptz) from tcg.reference_asking_runs
 where report->>'job'=$1 and report ? 'resume_after' and started_at>=$2::timestamptz"""
WRITTEN_SQL = """select count(*) from tcg.reference_catalogue_prices
 where system_code=$1 and provider_id=any($2::text[]) and quotes->0->>'source'=$3 and checked_at=$4"""


def write_values(refs: Mapping[str, Mapping[str, Any]], figures: Mapping[str, Mapping[str, Any]],
                 unit: Mapping[str, Any], observed: datetime) -> tuple[list[tuple], Counter]:
    """``WRITE_SQL`` argument tuples for rows whose figure may be written, and why others are not."""
    from .pokewallet_one_piece_market import WRITE_SQL  # noqa: F401 - the write these values are for
    values, skipped = [], Counter()
    for provider_id in sorted(figures):
        ref, figure = refs.get(provider_id), figures[provider_id]
        if ref is None:
            skipped["ROW_NOT_IN_CATALOGUE"] += 1
            continue
        if ref.get("has_detail") or ref.get("has_other_catalogue") or ref.get("has_other_any"):
            skipped["ANOTHER_SOURCE_PRICES_IT"] += 1
            continue
        quote = quote_for(ref, figure, unit, observed)
        values.append((ref["provider"], ref["system_code"], ref["language"], ref["provider_id"],
                       json.dumps([quote], ensure_ascii=False, default=str), figure["price_minor"],
                       figure["price_minor"], observed, observed, figure["expires_at"], ref["name"],
                       ref["set_id"], ref["card_number"], ref["set_name"], ref.get("rarity"), SOURCE,
                       ref.get("image_url"), None))
    return values, skipped


class PgSession:
    """The shared asking ledger (one reservation per call) and the guarded catalogue write."""

    def __init__(self, connection, actor, run_id):
        self.store, self.connection, self.run_id, self.reserved = Store(connection, actor), connection, run_id, 0

    async def reserve(self):
        await self.store.reserve(self.run_id)
        self.reserved += 1

    async def write(self, system: str, values: list[tuple], observed: datetime) -> int:
        from .pokewallet_one_piece_market import WRITE_SQL
        if not values:
            return 0
        async with self.store.transaction():
            await self.connection.executemany(WRITE_SQL, values)
            return int(await self.connection.fetchval(WRITTEN_SQL, system, [v[3] for v in values], SOURCE, observed))


async def sweep_pass(session, client, catalogue: Catalogue, units: list[dict], state: dict, budget: int, *,
                     clock, apply: bool, minimum: int, refs: Mapping[str, Mapping[str, Any]],
                     reset: datetime | None = None) -> dict:
    """Read and price ``units`` in order within ``budget`` calls. Always returns a report.

    A unit is started only when the calls left cover its expected pages; a unit whose read fails
    part-way writes nothing and keeps its old state (retried next pass)."""
    report = {"version": 1, "job": JOB, "status": "COMPLETE", "requests": 0, "listings": 0, "matched": 0,
              "priced": 0, "written": 0, "dry_run": not apply, "minimum_sellers": minimum, "units": {},
              "rejections": {}, "outcomes": {}, "skipped": {}}
    try:
        for unit in units:
            left = budget - session.reserved
            if left < pages_needed(state.get(unit["key"])):
                report.update(status="INCOMPLETE", stop_reason="REQUEST_LIMIT")
                break
            read = await read_unit(session, client, catalogue, unit, clock=clock)
            figures, priced = price_rows(read["observations"], now=read["observed"], minimum=minimum)
            values, skipped = write_values(refs, figures, unit, read["observed"])
            written = await session.write(unit["system"], values, read["observed"]) if apply else 0
            state[unit["key"]] = {"read_at": read["observed"].isoformat(), "pages": read["pages"],
                                  "total": read["total"], "matched": len(read["observations"]),
                                  "priced": len(figures), "written": written}
            report["units"][unit["key"]] = {"query": unit["query"], "pages": read["pages"], "total": read["total"],
                                            "truncated": read["truncated"], "listings": read["listings"],
                                            "matched": len(read["observations"]), "priced": len(figures),
                                            "two_seller": priced["outcomes"].get("READY_TWO_SELLERS", 0),
                                            "written": written}
            report["listings"] += read["listings"]
            report["matched"] += len(read["observations"])
            report["priced"] += len(figures)
            report["written"] += written
            for target, source in (("rejections", read["rejections"]), ("outcomes", priced["outcomes"]),
                                   ("rejections", priced["observations_rejected"]), ("skipped", skipped)):
                for code, count in source.items():
                    report[target][code] = report[target].get(code, 0) + count
    except EbayApiError as exc:
        report.update(status="STOPPED", stop_reason="EBAY_PROVIDER_ERROR", provider_status=exc.status_code)
        if exc.status_code == 429:
            report["resume_after"] = ebay_window.resume_after(getattr(exc, "retry_after_seconds", None),
                                                              clock(), reset).isoformat()
    except StopPass as exc:
        report.update(status="STOPPED", stop_reason=exc.code)
    except Exception as exc:  # noqa: BLE001 - the receipt must still be written
        report.update(status="FAILED", stop_reason="NARUTO_SET_SWEEP_FAILED", error_class=type(exc).__name__)
    report["requests"] = session.reserved
    return report


def _now():
    return datetime.now(timezone.utc)


async def run_once(pool, actor, settings, *, client=None, clock=_now, quota_reader=None, lock_name=None) -> dict:
    """One pass. Off: nothing is read, asked or written. Never raises (but on cancel)."""
    if not enabled():
        return {"status": "DISABLED"}
    from .database_capacity import operator_bulk_hold_requested
    from .db import user_connection
    from .access_control import require_platform_admin
    from .reference_asking_backfill import LOCK_NAME
    if operator_bulk_hold_requested():
        return {"status": "BULK_HOLD"}
    if not ebay_shares.enabled():
        return {"status": "SHARES_OFF"}          # calls come only from a named share
    if ebay_shares.configured()["shares"].get(ebay_shares.NARUTO, 0) < 1:
        return {"status": "SHARE_ZERO"}
    actor = UUID(str(actor))
    now = clock()
    minimum, apply = min_sellers(), apply_enabled()
    try:
        async with user_connection(pool, actor, "naruto-set-sweep-" + str(uuid4())) as connection:
            await require_platform_admin(connection)
            cooling = await connection.fetchval(COOL_DOWN_SQL, JOB, now - timedelta(days=2))
            if cooling is not None and cooling > now:
                return {"status": "COOLING_DOWN", "resume_after": cooling.isoformat()}
            last = await connection.fetchrow(LAST_RECEIPT_SQL, RECEIPT_SOURCE)
            refs = [dict(row) for row in await connection.fetch(READ_SQL)]
    except Exception as exc:  # noqa: BLE001 - state or catalogue unreadable: no call
        return {"status": "SKIPPED", "stop_reason": "STATE_UNREADABLE", "error_class": type(exc).__name__}
    prior = (last["report"] if last else None) or {}
    if isinstance(prior, str):
        try:
            prior = json.loads(prior)
        except ValueError:
            return {"status": "SKIPPED", "stop_reason": "STATE_UNREADABLE"}
    state = dict(prior.get("unit_state") or {}) if isinstance(prior, Mapping) else {}
    if apply and isinstance(prior, Mapping) and prior.get("dry_run"):
        state = {}          # dry run to apply: every unit is read again and written
    catalogue = Catalogue(refs)
    units = plan_units(catalogue, state, now)
    if not units:
        return {"status": "NOTHING_DUE", "units": len(catalogue.units)}
    if client is None:
        from .reference_asking_schedule import browse_client
        client = browse_client(settings)
    if quota_reader is None:
        from .reference_asking_backfill import read_browse_quota as quota_reader
    try:
        window = ebay_window.browse_window(await quota_reader(client), now)
    except StopPass as exc:
        return {"status": "SKIPPED", "stop_reason": exc.code}
    except Exception as exc:  # noqa: BLE001 - an unreadable allowance means no call
        return {"status": "SKIPPED", "stop_reason": "BROWSE_QUOTA_UNREADABLE", "error_class": type(exc).__name__}
    try:
        async with user_connection(pool, actor, "naruto-set-sweep-" + str(uuid4())) as connection:
            usage = await ebay_shares.read_usage(connection, ebay_shares.window_start(window))
    except Exception:  # noqa: BLE001 - ShareRefused or the database: no call
        return {"status": "SKIPPED", "stop_reason": "SHARE_COUNTER_UNREADABLE"}
    budget, plan = ebay_shares.paced_allowance(ebay_shares.NARUTO, window, usage, now,
                                               pass_max_calls=PASS_MAX_CALLS, pace_seconds=LOOP_SECONDS)
    plan["shares"] = ebay_shares.summary()
    if budget < pages_needed(state.get(units[0]["key"])):
        return {"status": plan.get("reason") or "WAITING_FOR_UNIT_CALLS", "budget": budget, **plan}
    by_id = {ref["provider_id"]: ref for ref in refs}
    lock_name = lock_name or LOCK_NAME
    async with pool.acquire() as connection:
        if not await connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", lock_name):
            return {"status": "SKIPPED", "stop_reason": "ASKING_COLLECTOR_RUNNING"}
        try:
            run_id = uuid4()
            session = PgSession(connection, actor, run_id)
            try:
                await session.store.open_run(run_id, {"version": 1, "job": JOB, "status": "RUNNING",
                                                      "units": [unit["key"] for unit in units[:10]], "plan": plan})
            except StopPass as exc:
                return {"status": "STOPPED", "stop_reason": exc.code}
            report = await sweep_pass(session, client, catalogue, units, state, budget, clock=clock, apply=apply,
                                      minimum=minimum, refs=by_id, reset=window["reset"])
            report.update(run_id=str(run_id), plan=plan)
            ledger_report = {k: v for k, v in report.items() if k not in ("units",)}
            try:
                await session.store.finish(run_id, report["status"], ledger_report)
            except Exception as exc:  # noqa: BLE001
                report["ledger_receipt_error"] = type(exc).__name__
            receipt = dict(report, unit_state=state)
            try:
                async with session.store.transaction():
                    await connection.fetchval(RECEIPT_SQL, RECEIPT_SOURCE,
                                              "COMPLETE" if report["status"] == "COMPLETE" else "INCOMPLETE"
                                              if report["status"] in ("INCOMPLETE", "STOPPED") else "FAILED",
                                              len(report["units"]), report["written"],
                                              json.dumps(receipt, ensure_ascii=False, default=str))
            except Exception as exc:  # noqa: BLE001
                report["receipt_persistence_error"] = type(exc).__name__
        finally:
            await connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", lock_name)
    log.warning("NARUTO_SET_SWEEP %s", json.dumps({k: report.get(k) for k in (
        "status", "stop_reason", "requests", "listings", "matched", "priced", "written", "dry_run")}, sort_keys=True))
    return report


async def run_loop(pool, settings, actor) -> None:
    """Started from main.py. Quiet while the switch is off."""
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        try:
            if enabled():
                await run_once(pool, actor, settings)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a background loop must keep running
            log.error("NARUTO_SET_SWEEP_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_SECONDS)
