"""Explicit, resumable official-Browse backfill of separate asking estimates.

No scheduler, inventory/store writes, retry loop, seller names or raw responses.
Each Browse reservation and cursor commit precedes HTTP; uncertain attempts are
skipped on resume. Price history and its cache replacement share one transaction.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
import time
from uuid import UUID, uuid4

import httpx

from .access_control import require_platform_admin
from .database_capacity import check_database_capacity
from .ebay_official_client import EbayApiError
from .reference_applicability import DIGITAL_REFERENCE_SQL
from .reference_asking_funnel import begin_funnel, record_estimate
from .reference_multi_query_search import (
    EARLY_STOP_PLAUSIBLE, MAX_CANDIDATE_SUMMARIES, MAX_DETAILS_PER_REFERENCE,
    build_reference_search_plan,
)
from .reference_asking_display import (
    ASKING_SETS_SQL, asking_cache_join, matching_reference_evidence, reference_number_alias as _number_alias,
)
from .reference_asking_estimator import (
    _GRADE_RE, _MULTI_RE, _aspects, _kayou_number_aspect, _names_in_title, _number_matches, _text, english_twin,
    graded_trigger,
    _LANGUAGES, _SET_CODES, _SPECIAL_MARKERS, _condition_matches,
    _explicitly_denies, _listing_finish, _matches, _phrase, _reference_spec,
    _variant_markers, _UNKNOWN_LANGUAGE_ACCEPTS, NARUTO_SYSTEMS, UNKNOWN_LANGUAGE,
    estimate_reference_asking_price, reference_asking_eligibility,
)

KEYS = ("provider", "system_code", "language", "provider_id")
IDENTITY = ("name", "set_id", "card_number", "set_name", "finish", "rarity")
CONTEXT = "CONFIGURED_SHOP_POSTCODE_BENCHMARK"
# eBay's Browse allowance for this application is 5,000 calls a day; HEADROOM
# keeps 500 of them for other use (owner decision, 28 Nov 2026). The database
# enforces the same daily ceiling (reference_asking_budget_4500 migration).
MAX_DAILY = 4500
# Dedicated one-search-per-reference mode has a separate, explicit upper cap.
# Provider-reported remaining calls and HEADROOM below remain authoritative.
ONE_CALL_DAILY_LIMIT = 5000
ONE_CALL_STRATEGY = "ONE_CALL_SEARCH_V1"
HEADROOM = 500
MAX_SCAN = 20000
QUOTA_REFRESH_REQUESTS = 100
MAX_ITEM_DETAILS_PER_CARD = 6
MAX_TARGET_REFERENCES = 25
MAX_RUN_SECONDS = 45 * 60
LOCK_NAME = "tcg.reference_asking_backfill"
GAMES = {"POKEMON_TCG": "Pokemon", "ONE_PIECE_CARD_GAME": "One Piece",
         "DRAGON_BALL_SUPER_FUSION_WORLD": "Fusion World",
         "DRAGON_BALL_SUPER_MASTERS": "Dragon Ball Super",
         "NARUTO_BANDAI_LEGACY": "Naruto Bandai", "NARUTO_KAYOU": "Naruto Kayou"}
# What UK sellers type for the game, where it differs from GAMES: the Bandai game is titled
# "Naruto CCG" or just "Naruto", rarely "Naruto Bandai", and eBay needs every query word.
SEARCH_GAME_WORDS = {"NARUTO_BANDAI_LEGACY": "Naruto"}

# These p/b joins preserve the current catalogue coverage identity guards. A
# stale row's existence is not evidence, and an available guide must not be
# replaced merely because the primary market-price row is missing.
# Sets whose printing groups are counted for the asking-cache join. Counting
# every set that holds any cached asking price walked 5,801 cards (3.4 s warm,
# past the 15 s limit under load: 4 of 12 scheduled runs failed on 29 Nov
# 2026) and grows with every new estimate. A scheduled run names its cards
# ($9), so only those cards' sets are counted; a card with no cached asking row
# cannot match alias a anyway. Without $9 the scope is unchanged.
CANDIDATE_ASKING_SETS_SQL = f"""select target_ref.provider,target_ref.system_code,target_ref.language,target_ref.set_id
   from jsonb_array_elements($9::jsonb) target_key
   join tcg.reference_cards target_ref
     on (target_ref.provider,target_ref.system_code,target_ref.language,target_ref.provider_id)=
        (target_key->>0,target_key->>1,target_key->>2,target_key->>3)
   where exists (select 1 from tcg.reference_asking_prices cached
     where (cached.provider,cached.system_code,cached.language,cached.provider_id)=
       (target_ref.provider,target_ref.system_code,target_ref.language,target_ref.provider_id))
  union
  select * from ({ASKING_SETS_SQL}) every_asking_set where $9::jsonb is null"""
# CURRENT_SQL re-reads one card ($1-$4) before writing: only its own set.
CURRENT_ASKING_SETS_SQL = """select provider,system_code,language,set_id from tcg.reference_cards
   where (provider,system_code,language,provider_id)=($1,$2,$3,$4)"""


def from_sql(sets_sql):
    return f"""from tcg.reference_cards r
join tcg.reference_sets s using(provider,system_code,language,set_id)
left join tcg.reference_market_prices p
 on (p.provider,p.system_code,p.language,p.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 and (coalesce(p.quotes->0->>'match_basis','')<>'CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID'
      or r.rarity is not distinct from p.quotes->0->>'reference_rarity')
 and (coalesce(p.quotes->0->>'source','')<>'CARDMARKET_BULK_SINGLES'
      or p.quotes->0->'reference_identity'=jsonb_build_object(
       'name',r.name,'set_id',r.set_id,'card_number',r.card_number,'set_name',s.name))
left join tcg.reference_catalogue_prices b
 on (b.provider,b.system_code,b.language,b.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 and b.pricing_updated_at>=now()-interval '7 days'
 and b.quotes->0->'reference_identity'=jsonb_build_object(
  'name',r.name,'set_id',r.set_id,'card_number',r.card_number,'set_name',s.name)
{asking_cache_join(sets_sql=sets_sql)}
"""


NEEDS_PRICE = """not (coalesce(p.market_value_minor>0 and p.pricing_updated_at>=now()-interval '7 days',false)
 or coalesce(b.market_value_minor>0,false) or a.provider_id is not null)"""


GROUP_COUNT = f"""(select count(*)::integer from tcg.reference_cards other
 where (other.provider,other.system_code,other.language,other.set_id)=
       (r.provider,r.system_code,r.language,r.set_id)
 and {_number_alias('other')}={_number_alias('r')}) as reference_group_count"""
# English records with the same collector number as a Japanese One Piece or
# Fusion World card: UK sellers title Japanese cards with the English name and
# release (estimator.english_twin). An index lookup on (system_code, language,
# number_key); null for every other card.
ENGLISH_TWINS = """(case when r.language='Japanese'
   and r.system_code in ('ONE_PIECE_CARD_GAME','DRAGON_BALL_SUPER_FUSION_WORLD') then (
 select jsonb_agg(distinct jsonb_build_object('name',e.name,'set_name',es.name))
 from tcg.reference_cards e join tcg.reference_sets es using(provider,system_code,language,set_id)
 where e.system_code=r.system_code and e.language='English'
  and e.number_key=r.number_key and e.card_number=r.card_number) end) as english_twins"""
# Naruto only (14 Dec 2026): how many cards of the whole line print this number. One means the
# number alone names the release (estimator._line_unique_number). Null for every other game.
NARUTO_SQL_LIST = ",".join(f"'{code}'" for code in sorted(NARUTO_SYSTEMS))
LINE_NUMBER_COUNT = f"""(case when r.system_code in ({NARUTO_SQL_LIST}) then (
 select count(*)::integer from tcg.reference_cards line
 where line.system_code=r.system_code and line.language=r.language and line.number_key=r.number_key
  and upper(line.card_number)=upper(r.card_number)) end) as line_number_count"""
SELECT_COLUMNS = f"select r.*,s.name as set_name,{GROUP_COUNT},{ENGLISH_TWINS},{LINE_NUMBER_COUNT},({NEEDS_PRICE}) as needs_price, (a.provider_id is not null) as has_current_asking\n"
# "Unknown" language is asked about only for the two Naruto lines, and only when a run names its
# exact cards ($9): a broad run over the catalogue is unchanged.
CANDIDATES_SQL = SELECT_COLUMNS + from_sql(CANDIDATE_ASKING_SETS_SQL) + f"""where not ({DIGITAL_REFERENCE_SQL})
 and (r.language<>'Unknown' or ($9::jsonb is not null and r.system_code in ({NARUTO_SQL_LIST})))
 and (({NEEDS_PRICE}) or ($8::boolean and a.provider_id is null))
 and (r.provider,r.system_code,r.language,r.provider_id)>($1,$2,$3,$4)
 and ($6::text is null or r.system_code=$6) and ($7::text is null or r.language=$7)
 and ($9::jsonb is null or exists (
   select 1 from jsonb_array_elements($9::jsonb) target_key
   where (r.provider,r.system_code,r.language,r.provider_id)=
         (target_key->>0,target_key->>1,target_key->>2,target_key->>3)))
 order by r.provider,r.system_code,r.language,r.provider_id limit $5"""
# Plan CANDIDATES_SQL with its real values every time. Once a prepared
# statement falls back to a generic plan the planner cannot see the run's
# own keys ($9), so it walks every set instead of looking up the 25 cards:
# live on 1 Dec 2026, 1.1 s on a quiet database against 0.2 s with the
# values known, and past the 15 s limit while other jobs ran (19 of 98
# scheduled runs failed before any eBay call that day).
CUSTOM_PLAN_SQL = "set local plan_cache_mode = force_custom_plan"
CURRENT_SQL = SELECT_COLUMNS + from_sql(CURRENT_ASKING_SETS_SQL) + """where (r.provider,r.system_code,r.language,r.provider_id)=($1,$2,$3,$4)
 for update of r"""
SNAPSHOT_COLUMNS = ("provider", "system_code", "language", "provider_id", "snapshot_id", "reference_identity",
                    "estimate_minor", "estimate_high_minor", "currency", "listing_count", "seller_count",
                    "observed_at", "checked_at", "expires_at", "method_version", "evidence")
HISTORY_SQL = "/*asking:history*/ insert into tcg.reference_asking_history (" + ",".join((*SNAPSHOT_COLUMNS, "run_id", "actor_user_id")) + ") values (" + ",".join(f"${i}" for i in range(1, 19)) + ") returning snapshot_id"
CACHE_SQL = "/*asking:cache*/ insert into tcg.reference_asking_prices (" + ",".join(SNAPSHOT_COLUMNS) + ") select " + ",".join(SNAPSHOT_COLUMNS) + " from tcg.reference_asking_history where snapshot_id=$1 on conflict (provider,system_code,language,provider_id) do update set " + ",".join(f"{key}=excluded.{key}" for key in SNAPSHOT_COLUMNS if key not in KEYS) + " returning snapshot_id"


class BackfillStop(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def utcnow():
    return datetime.now(timezone.utc)


def cursor_for(reference):
    return [str(reference[key]) for key in KEYS]


def validated_cursor(value):
    if value is None:
        return ["", "", "", ""]
    if not isinstance(value, list) or len(value) != 4 or any(not isinstance(v, str) or len(v) > 512 for v in value):
        raise BackfillStop("INVALID_RESUME_CURSOR")
    return value


def identity_fingerprint(reference):
    material = {key: reference.get(key) for key in (*KEYS, *IDENTITY, "evidence", "reference_group_count")}
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def normalize_reference_keys(reference_keys):
    """Bound exact acquisition targets; never infer identity from a search term."""
    if reference_keys is None:
        return None
    if (not isinstance(reference_keys, (list, tuple))
            or not 1 <= len(reference_keys) <= MAX_TARGET_REFERENCES):
        raise ValueError(f"Select 1..{MAX_TARGET_REFERENCES} exact reference keys")
    normalized = []
    for key in reference_keys:
        if (not isinstance(key, (list, tuple)) or len(key) != len(KEYS)
                or any(not isinstance(part, str) or not part or len(part) > 512
                       or part != part.strip() or not part.isprintable() for part in key)
                or key[1] not in GAMES):
            raise ValueError("Each reference key must contain provider, supported system, language and provider ID")
        normalized.append(tuple(key))
    result = [list(key) for key in sorted(set(normalized))]
    if len(json.dumps(result, ensure_ascii=False).encode()) > 4000:
        raise ValueError("Reference selection is too large for the durable run scope")
    return result


def acquisition_scope(*, system_code=None, language=None, include_priced=False, reference_keys=None):
    if type(include_priced) is not bool:
        raise ValueError("include_priced must be a boolean")
    if system_code is not None and system_code not in GAMES:
        raise ValueError("Unsupported system filter")
    if language is not None and (not isinstance(language, str) or not language
            or len(language) > 64 or language != language.strip() or not language.isprintable()):
        raise ValueError("Invalid language filter")
    targets = normalize_reference_keys(reference_keys)
    if targets and any((system_code is not None and key[1] != system_code)
                       or (language is not None and key[2] != language) for key in targets):
        raise ValueError("Reference selection conflicts with the system or language filter")
    # Omit inactive options so pre-existing missing-only runs resume unchanged.
    scope = {"system_code": system_code, "language": language}
    if include_priced:
        scope["include_priced"] = True
    if targets is not None:
        scope["reference_keys"] = targets
    return scope


def benchmark_digest(postcode):
    if not isinstance(postcode, str) or not postcode.strip():
        raise BackfillStop("SHOP_DELIVERY_BENCHMARK_REQUIRED")
    return hashlib.sha256(("GB:" + re.sub(r"\s+", "", postcode.upper())).encode()).hexdigest()


def search_query(reference):
    # Provider checklist labels include long deck/marketing names that sellers
    # rarely repeat. Retrieve by game/card; the unchanged estimator
    # still requires exact set/printing proof before accepting any listing.
    # Language is often available only in item details. It remains mandatory
    # matching evidence, but including it in q hides those legitimate listings.
    # A Japanese One Piece/Fusion World card is searched by its English name:
    # UK sellers title it in English, and Japanese must still be stated.
    english_name, _ = english_twin(reference)
    game = SEARCH_GAME_WORDS.get(reference["system_code"]) or GAMES.get(reference["system_code"], "")
    parts = [game, english_name or reference["name"], reference["card_number"]]
    # A Bandai Naruto number reprinted in another set needs its set to be the one card.
    # Left out if it would pass eBay's 100-character limit; the matcher still requires the set.
    if (reference["system_code"] in NARUTO_SYSTEMS and reference.get("line_number_count") != 1
            and isinstance(reference.get("set_name"), str)
            and len(" ".join(" ".join(str(v) for v in (*parts, reference["set_name"]) if v).split())) <= 100):
        parts.append(reference["set_name"])
    value = " ".join(str(v).strip() for v in parts if v)
    value = " ".join(value.split())
    if not value or len(value) > 100:
        raise BackfillStop("QUERY_EXCEEDS_BROWSE_LIMIT")
    return value


def _summary_rank(row, reference, spec):
    """Reject explicit conflicts; absent detail-resolvable facts remain eligible."""
    title = _text(row.get("title"))
    aspects = _aspects(row)
    all_text = " ".join((title, _text(row.get("condition")), " ".join(aspects.values())))
    grade_text = re.sub(r"\bnot(?:\s+professionally)?\s+graded\b", "", all_text)
    if (_GRADE_RE.search(grade_text) or re.search(r"\bslabs\b", grade_text)
            or str(row.get("conditionId")) == "2750" or _MULTI_RE.search(all_text)):
        return None
    if any(aspects.get(key) not in (None, "", "no", "ungraded", "not graded", "not professionally graded")
           for key in ("professional grader", "grade", "certification number", "graded")):
        return None
    if (not _names_in_title(title, spec.get("names") or (reference["name"],))
            or not _number_matches(str(row.get("title", "")),
                                   _kayou_number_aspect(aspects.get("card number", ""), reference["card_number"],
                                                        spec["game"]),
                                   reference["card_number"])):
        return None
    language_text = " ".join((title, aspects.get("language", "")))
    languages = {language for language, aliases in _LANGUAGES.items()
                 if any(_phrase(language_text, alias) for alias in aliases)}
    if spec["language"] == UNKNOWN_LANGUAGE:
        if languages - _UNKNOWN_LANGUAGE_ACCEPTS.get(spec["game"], frozenset()):
            return None
    elif ((languages and languages != {spec["language"]})
            or _explicitly_denies(language_text, _LANGUAGES[spec["language"]])):
        return None
    set_text = " ".join((title, aspects.get("set", "")))
    options = spec["set_alternatives"]
    terms = tuple(term for option in options for term in option)
    if (_explicitly_denies(set_text, terms)
            or any(_phrase(set_text, term) for term in spec["set_conflicts"])
            or (aspects.get("set") and not any(all(_text(term) == aspects["set"] for term in option) for option in options))):
        return None
    for base, expanded in (("base set", "base set 2"), ("team rocket", "team rocket returns")):
        if any(_text(term) == base for term in spec["set_terms"]) and _phrase(set_text, expanded):
            return None
    allowed_codes = {match.group().casefold() for match in _SET_CODES.finditer(" ".join((*spec["set_terms"], reference["card_number"])))}
    if any(match.group().casefold() not in allowed_codes for match in _SET_CODES.finditer(str(row.get("title", "")))):
        return None
    if (_variant_markers(all_text) - spec["markers"]
            or any(_explicitly_denies(all_text, _SPECIAL_MARKERS[marker]) for marker in spec["markers"])
            or _explicitly_denies(title, spec["variant_terms"])):
        return None
    known_finish = _listing_finish(row, {**spec, "finish": None})
    if (known_finish is not None and spec["finish"] in {"normal", "holo", "reverse", "foil"}
            and known_finish != spec["finish"]):
        return None
    # This is only request ordering. Every fetched response is still assessed
    # independently, without borrowing any missing fact from its summary.
    return (_matches(row, reference, spec) is None, languages == {spec["language"]},
            any(all(_phrase(set_text, term) for term in option) for option in options),
            _listing_finish(row, spec) is not None, _condition_matches(all_text))


def item_detail_candidates(reference, summaries, *, limit=MAX_ITEM_DETAILS_PER_CARD):
    """Select bounded discovery IDs, never turn search metadata into evidence.

    The unchanged estimator requires the exact card name in the title. Requiring
    its number too avoids spending detail calls on broad same-name matches.
    Missing language, finish, set and condition may be supplied by getItem.
    Skip explicit conflicts and rank stronger identity hints first. Prefer
    distinct sellers, but do not infer seller identity when absent. The default
    remains six details; a bounded manual probe may request up to 24 within its
    separate global request budget.
    """
    if type(limit) is not int or not 1 <= limit <= 24:
        raise ValueError("Detail candidate limit must be an integer from 1 to 24")
    spec, reason = _reference_spec(reference)
    if reason is not None or spec is None:
        return []
    candidates, seen_items = [], set()
    for position, row in enumerate(summaries):
        if not isinstance(row, dict):
            continue
        item_id = row.get("itemId")
        match = re.fullmatch(r"v1\|([1-9][0-9]{0,19})\|(0|[1-9][0-9]{0,19})", item_id or "") if isinstance(item_id, str) else None
        if match is None or match[1] in seen_items:
            continue
        rank = _summary_rank(row, reference, spec)
        if rank is None:
            continue
        seen_items.add(match[1])
        seller = row.get("seller")
        username = seller.get("username") if isinstance(seller, dict) else None
        seller_key = username.strip().casefold() if isinstance(username, str) and username.strip() else item_id
        candidates.append((rank, position, item_id, seller_key))
    candidates.sort(key=lambda candidate: (tuple(-int(value) for value in candidate[0]), candidate[1]))
    distinct, repeated, seen_sellers = [], [], set()
    for _, _, item_id, seller in candidates:
        if seller in seen_sellers:
            repeated.append(item_id)
        else:
            seen_sellers.add(seller)
            distinct.append(item_id)
    return (distinct + repeated)[:limit]


def summary_seller_keys(summaries):
    """``{item_id: seller key}`` as item_detail_candidates counts sellers (the item id when unnamed)."""
    keys = {}
    for row in summaries:
        if not isinstance(row, dict) or not isinstance(row.get("itemId"), str):
            continue
        seller = row.get("seller")
        username = seller.get("username") if isinstance(seller, dict) else None
        keys.setdefault(row["itemId"], username.strip().casefold()
                        if isinstance(username, str) and username.strip() else row["itemId"])
    return keys


def three_sellers_reachable(reference, details, remaining_ids, seller_keys, *, observed, now):
    """Could the details still fetched for this card reach the three-seller rule? (15 Dec 2026)

    A price needs three distinct sellers in one finish after outliers. ``details`` already read
    count with every accepted (seller, finish) row before outliers (an outlier may come back once
    more listings move the median), and each remaining listing as one more seller unless the search
    named the same seller twice. When even that upper bound is under three, no further getItem call
    can change the outcome, so none is made. Over the last 7 days 72% of detail calls went to cards
    that ended without a price.
    """
    if details:
        interim = estimate_reference_asking_price(reference, details, observed_at=observed, now=now)
        counts = interim.get("finish_bucket_counts") or {}
        accepted = sum(counts.values()) + interim.get("rejection_counts", {}).get("PRICE_OUTLIER", 0)
        if interim.get("status") == "READY" or any(count >= 3 for count in counts.values()):
            return True
    else:
        accepted = 0
    remaining = {seller_keys.get(item_id, item_id) for item_id in remaining_ids}
    return accepted + len(remaining) >= 3


def bounded_item_detail(payload, item_id):
    """Keep only matcher inputs in memory, and bind them to the discovered ID.

    Never merge missing detail fields from the earlier search summary: the
    complete response is the current listing evidence. Descriptions, contact
    details and unrelated seller data are not retained or written to reports.
    """
    if not isinstance(payload, dict) or payload.get("itemId") != item_id:
        return None
    fields = ("itemId", "title", "condition", "conditionId", "conditionDescriptors",
              "localizedAspects", "localizedItemAspects", "price", "buyingOptions",
              "shippingOptions", "itemLocation", "currentBidPrice", "bidCount", "itemEndDate",
              "estimatedAvailabilities")
    row = {key: payload[key] for key in fields if key in payload}
    row["_evidence_acquisition"] = "GET_ITEM"
    seller = payload.get("seller")
    if isinstance(seller, dict) and isinstance(seller.get("username"), str):
        row["seller"] = {"username": seller["username"]}
    return row


BATCH_DETAIL_STRATEGY = "GET_ITEMS_BATCH_V1"
BATCH_DETAIL_SIZE = 20  # eBay's getItems limit


def batch_detail_ids(item_ids):
    """Distinct item IDs in order, in getItems-sized batches (one batch for the usual six)."""
    ordered = list(dict.fromkeys(item_ids))
    return [ordered[start:start + BATCH_DETAIL_SIZE] for start in range(0, len(ordered), BATCH_DETAIL_SIZE)]


def batch_item_details(payload, item_ids):
    """``{item_id: bounded detail or None}`` for every requested ID.

    The same evidence as one getItem per listing: each returned item goes through
    bounded_item_detail bound to its own ID. A listing eBay left out (ended, or in the
    payload's errors list) is None, exactly like an invalid single response, so it is
    never filled from the search summary or from another listing.
    """
    items = payload.get("items") if isinstance(payload, dict) else None
    by_id = {}
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("itemId"), str) and item["itemId"] not in by_id:
                by_id[item["itemId"]] = item
    return {item_id: bounded_item_detail(by_id.get(item_id), item_id) for item_id in item_ids}


def quota_windows(payload, *, now):
    """Validate every window of exact buy.browse, never the unrelated bulk API."""
    if not isinstance(payload, dict) or not isinstance(payload.get("rateLimits"), list):
        raise BackfillStop("INVALID_ANALYTICS_QUOTA")
    windows = []
    for group in payload["rateLimits"]:
        if not isinstance(group, dict):
            raise BackfillStop("INVALID_ANALYTICS_QUOTA")
        if str(group.get("apiContext", "")).lower() != "buy" or str(group.get("apiName", "")).lower() != "browse":
            continue
        resources = group.get("resources")
        if not isinstance(resources, list):
            raise BackfillStop("INVALID_ANALYTICS_QUOTA")
        for resource in resources:
            if not isinstance(resource, dict):
                raise BackfillStop("INVALID_ANALYTICS_QUOTA")
            if resource.get("name") != "buy.browse":
                continue
            rates = resource.get("rates")
            if not isinstance(rates, list) or not rates:
                raise BackfillStop("INVALID_ANALYTICS_QUOTA")
            for rate in rates:
                if not isinstance(rate, dict):
                    raise BackfillStop("INVALID_ANALYTICS_QUOTA")
                limit, remaining, count, window = (rate.get(k) for k in ("limit", "remaining", "count", "timeWindow"))
                if (any(type(v) is not int for v in (limit, remaining, count, window)) or limit < 1
                        or not 0 <= remaining <= limit or not 0 <= count <= limit or remaining + count > limit
                        or not 1 <= window <= 31_536_000):
                    raise BackfillStop("INVALID_ANALYTICS_QUOTA")
                try:
                    reset = datetime.fromisoformat(rate["reset"].replace("Z", "+00:00"))
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise BackfillStop("INVALID_ANALYTICS_QUOTA") from None
                if reset.tzinfo is None or reset <= now or (reset-now).total_seconds() > window + 300:
                    raise BackfillStop("INVALID_ANALYTICS_QUOTA")
                windows.append({"limit": limit, "remaining": remaining, "count": count,
                                "time_window_seconds": window, "reset": reset.isoformat()})
    if not windows or len(windows) > 20:
        raise BackfillStop("BROWSE_QUOTA_UNAVAILABLE")
    return windows


def allow_quota_request(windows, used, now):
    if not windows or any(datetime.fromisoformat(w["reset"]) <= now for w in windows):
        raise BackfillStop("QUOTA_WINDOW_EXPIRED")
    # ``headroom`` is set on a window only while fair shares are on (``shared_headroom``).
    if any(w["remaining"] - used - 1 < w.get("headroom", HEADROOM) for w in windows):
        raise BackfillStop("BROWSE_QUOTA_HEADROOM")


def conservative_quota_windows(windows, budget):
    """Retain durable provider-window allowances across every invocation."""
    total = budget["total_requests"]
    if type(total) is not int or total < 0:
        raise BackfillStop("INVALID_DURABLE_QUOTA")
    current = deepcopy(windows)
    for window in current:
        window["provider_remaining"] = window["remaining"]
    for receipt in budget["receipts"]:
        saved = receipt["report"]
        if isinstance(saved, str):
            saved = json.loads(saved)
        prior = saved.get("quota", {})
        marker = prior.get("global_requests_at_refresh")
        # Pre-upgrade snapshots have no global reservation anchor. Deduct all
        # recorded attempts, conservatively, until their provider window resets.
        if marker is None:
            used = total
        elif type(marker) is not int or not 0 <= marker <= total:
            raise BackfillStop("INVALID_DURABLE_QUOTA")
        else:
            used = total - marker
        for previous in prior.get("windows", []):
            for window in current:
                if (previous.get("reset"), previous.get("time_window_seconds")) == (
                        window["reset"], window["time_window_seconds"]):
                    remaining = previous.get("remaining")
                    if type(remaining) is not int:
                        raise BackfillStop("INVALID_DURABLE_QUOTA")
                    window["remaining"] = min(window["remaining"], remaining-used)
    return current


async def shared_headroom(store, windows, now):
    """Fair shares on (``ebay_shares``): each window's headroom is what the cards may not spend, so
    the other consumers' unspent minimums stay theirs until eBay's window releases them. The cards'
    own minimum is the rest of eBay's limit. A counter that cannot be read stops the run."""
    from . import ebay_shares
    reader = getattr(store, "share_usage", None)
    if reader is None:
        raise BackfillStop("SHARE_COUNTER_UNREADABLE")
    shares = []
    for window in windows:
        view = {"limit": window["limit"], "remaining": window["remaining"],
                "reset": datetime.fromisoformat(window["reset"]), "seconds": window["time_window_seconds"]}
        try:
            used = await reader(ebay_shares.window_start(view))
        except Exception as exc:  # noqa: BLE001 - ShareRefused or the database
            raise BackfillStop("SHARE_COUNTER_UNREADABLE") from exc
        allowed, detail = ebay_shares.allowance(ebay_shares.CARDS, view, used, now)
        window["headroom"] = max(0, window["remaining"] - allowed)
        shares.append(detail)
    return shares


async def refreshed_quota(store, client, *, quota_reader, clock):
    from . import ebay_shares
    payload = await quota_reader(client)
    windows = quota_windows(payload, now=clock())
    budget = await store.quota_budget(windows)
    windows = conservative_quota_windows(windows, budget)
    extra = {}
    if ebay_shares.enabled():
        extra = {"shares": {**ebay_shares.summary(), "windows": await shared_headroom(store, windows, clock())}}
    return {"resource": "buy.browse", "headroom": HEADROOM, **extra,
            "windows": windows,
            "global_requests_at_refresh": budget["total_requests"],
            # Read from the same analytics answer; recorded so the true bulk allowance is known.
            "bulk": bulk_quota(payload)}


BULK_RESOURCE = "buy.browse.item.bulk"
BULK_HEADROOM = 5


def bulk_quota(payload):
    """eBay's separate getItems allowance from the analytics answer: the tightest window, or None.

    eBay restricts bulk getItems to selected partners, so this is often absent or tiny. Never
    raises: an unreadable bulk entry only means batches are not used (one getItem per listing).
    """
    tightest = None
    groups = payload.get("rateLimits") if isinstance(payload, dict) else None
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict) or str(group.get("apiName", "")).lower() != "browse":
            continue
        for resource in group.get("resources") or []:
            if not isinstance(resource, dict) or resource.get("name") != BULK_RESOURCE:
                continue
            for rate in resource.get("rates") or []:
                limit = rate.get("limit") if isinstance(rate, dict) else None
                remaining = rate.get("remaining") if isinstance(rate, dict) else None
                if type(limit) is not int or type(remaining) is not int or not 0 <= remaining <= limit:
                    return None
                if tightest is None or remaining < tightest["remaining"]:
                    tightest = {"limit": limit, "remaining": remaining}
    return tightest


def bulk_allows(bulk, used):
    """Room for one more getItems call, keeping BULK_HEADROOM of eBay's bulk allowance."""
    return isinstance(bulk, dict) and bulk.get("remaining", 0) - used - 1 >= BULK_HEADROOM


async def read_browse_quota(client):
    token = await client.application_token()
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as http:
            response = await http.get("https://api.ebay.com/developer/analytics/v1_beta/rate_limit/",
                params={"api_context": "buy", "api_name": "browse"},
                headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        if response.status_code != 200:
            raise BackfillStop("ANALYTICS_HTTP_" + str(response.status_code))
        if len(response.content) > 1_000_000:
            raise BackfillStop("INVALID_ANALYTICS_QUOTA")
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise BackfillStop("ANALYTICS_UNAVAILABLE") from None


def compact_evidence(estimate, reference, digest):
    comparables = estimate.get("comparables", [])
    if not isinstance(comparables, list) or not 3 <= len(comparables) <= 100:
        raise BackfillStop("INVALID_ESTIMATE_SAMPLE")
    rows = [{key: row[key] for key in ("item_id", "seller_hash", "price_gbp_minor", "shipping_gbp_minor")}
            | {"title": str(row.get("title", ""))[:80],
               "listing_evidence": row.get("listing_evidence", {})} for row in comparables]
    evidence = {"source": "EBAY_OFFICIAL_BROWSE", "shipping_basis": "ITEM_PLUS_SHIPPING",
        "matching_reference_evidence": matching_reference_evidence(reference),
        "reference_group_count": reference["reference_group_count"],
        "shipping_context": CONTEXT, "benchmark_digest": digest, "condition": "Near Mint",
        "finish": estimate["selected_finish"], "confidence": estimate["confidence"],
        "physical_valuation_eligible": False, "observed_at": estimate["observed_at"],
        "method_version": estimate["method_version"], "reference_identity": estimate["identity"],
        "match_proof": comparables[0].get("match_proof", {}), "comparables": rows,
        "estimate_low_minor": estimate["estimate_low_minor"], "estimate_minor": estimate["estimate_minor"],
        "estimate_high_minor": estimate["estimate_high_minor"], "sample_count": estimate["sample_count"],
        "seller_count": estimate["seller_count"], "query": search_query(reference)}
    # Include JSONB's whitespace overhead in the bound, keeping every member
    # used for the median instead of silently truncating the audit sample.
    if len(json.dumps(evidence, ensure_ascii=False).encode()) > 32_000:
        raise BackfillStop("EVIDENCE_SIZE_LIMIT")
    return evidence


LINE_FIELDS = ("targets", "requests", "searched", "priced", "insufficient")
MAX_RECEIPT_LINES = 8


def line_receipt(report, system_code):
    """This run's counters for one product line (system code).

    ``searched`` cards end as ``priced`` or ``insufficient`` (no price this
    time; the reasons stay in ``rejections``). The block is bounded so it
    cannot push the receipt past its size limit: after MAX_RECEIPT_LINES
    codes the rest are counted together as OTHER, and the review examples
    give up the bytes it uses (``add_review_examples``).
    """
    lines = report.setdefault("by_line", {})
    name = str(system_code)[:64]
    if name not in lines and len(lines) >= MAX_RECEIPT_LINES:
        name = "OTHER"
    return lines.setdefault(name, dict.fromkeys(LINE_FIELDS, 0))


def begin_line_receipts(report):
    """Start the per-line block; a resumed run keeps the counts it has."""
    if "by_line" in report:
        return
    report["by_line"] = {}
    for key in (report.get("scope") or {}).get("reference_keys") or []:
        line_receipt(report, key[1])["targets"] += 1


def _bump(report, key, count=1):
    report["rejections"][key] = report["rejections"].get(key, 0) + count


# 7 Dec 2026: which evidence marks a listing as graded. Raw-looking listings ("Squirtle ... Regular
# HP", "Raichu EX ... Mint") were rejected as slabs; the rule stays unchanged until these show why.
GRADED_TRIGGER_KINDS = 20
GRADED_TRIGGER_EXAMPLES = 5


def record_graded_triggers(report, rows):
    """Count graded triggers by kind and keep a few examples; never changes a decision."""
    for candidate in rows:
        trigger = graded_trigger(candidate)
        if not trigger:
            continue
        kind = trigger.split("=", 1)[0].casefold()
        counts = report.setdefault("graded_triggers", {})
        if kind in counts or len(counts) < GRADED_TRIGGER_KINDS:
            counts[kind] = counts.get(kind, 0) + 1
        examples = report.setdefault("graded_trigger_examples", [])
        if len(examples) < GRADED_TRIGGER_EXAMPLES:
            examples.append({"title": str(candidate.get("title", ""))[:80], "trigger": trigger,
                             "acquisition": candidate.get("_evidence_acquisition", "SEARCH_SUMMARY")})


def add_review_examples(report, reference, summaries, estimate, observed):
    """Tiny public review samples; never raw sellers or a partial median history."""
    identity = {key: reference.get(key) for key in (*KEYS, "name", "card_number", "set_name")}
    field = "preview" if estimate["status"] == "READY" else "rejection_examples"
    current = report.get(field, [])
    if estimate["status"] == "READY":
        if len(current) >= 3:
            return
        example = {"reference": identity, "estimate_minor": estimate["estimate_minor"],
                   "finish": estimate["selected_finish"], "confidence": estimate["confidence"],
                   "sample_count": estimate["sample_count"], "comparables": [
                       {"item_id": str(row["item_id"])[:80], "title": str(row["title"])[:80],
                        "price_gbp_minor": row["price_gbp_minor"], "shipping_gbp_minor": row["shipping_gbp_minor"]}
                       for row in estimate["comparables"][:3]]}
    else:
        rows = [row for row in summaries if isinstance(row, dict)]
        record_graded_triggers(report, rows)
        row = next(iter(rows), {})
        # Empty searches are already counted; retain the bounded examples for
        # actual listings whose details can explain a matching failure.
        if not row:
            return
        detailed_reasons = {item.get("reason") for item in current
            if item.get("listing_evidence", {}).get("acquisition") == "GET_ITEM"}
        # Use the small receipt budget to show different actual failures.
        # A repeated missing-language example must not conceal a later finish
        # or set mismatch from the same set of retrieved listing details.
        single = None
        for candidate in rows:
            if candidate.get("_evidence_acquisition") != "GET_ITEM":
                continue
            candidate_estimate = estimate_reference_asking_price(
                reference, [candidate], observed_at=observed, now=observed)
            reason = next(iter(candidate_estimate["rejection_counts"]), candidate_estimate["status"])
            if reason not in detailed_reasons:
                row, single = candidate, candidate_estimate
                break
        if single is None:
            single = estimate_reference_asking_price(reference, [row], observed_at=observed, now=observed)
        reason = next(iter(single["rejection_counts"]), single["status"])
        if row.get("_evidence_acquisition") == "GET_ITEM" and reason in detailed_reasons:
            return
        # A full listing's actual fields are more useful than a discovery-only
        # rejection. Replace a summary sample rather than hiding detail proof
        # behind the first three missing-language/opaque-number summaries.
        if len(current) >= 3:
            if row.get("_evidence_acquisition") != "GET_ITEM":
                return
            replace = next((index for index, item in enumerate(current)
                if item.get("listing_evidence", {}).get("acquisition") != "GET_ITEM"), None)
            if replace is None:
                seen_reasons = set()
                for index, item in enumerate(current):
                    if item.get("reason") in seen_reasons:
                        replace = index
                        break
                    seen_reasons.add(item.get("reason"))
            if replace is None:
                return
            current = [item for index, item in enumerate(current) if index != replace]
        aspects = _aspects(row)
        example = {"reference": identity, "item_id": str(row.get("itemId", ""))[:80],
                   "title": str(row.get("title", ""))[:80],
                   "reason": reason,
                   "listing_evidence": {
                       "acquisition": row.get("_evidence_acquisition", "SEARCH_SUMMARY"),
                       "condition": row.get("condition"), "condition_id": row.get("conditionId"),
                       "aspects": {key: aspects[key] for key in
                                   ("game", "language", "card number", "set", "finish", "card condition")
                                   if key in aspects}}}
        if reason == "GRADED_OR_SLAB":
            example["listing_evidence"]["graded_trigger"] = graded_trigger(row)
    proposed = deepcopy(report)
    proposed[field] = [*current, example]
    # The per-line block shares the examples' 8,000 bytes, so the receipt's
    # largest possible size is what it was before that block existed.
    room = 8000 - len(json.dumps(report.get("by_line", {}), ensure_ascii=False).encode())
    if len(json.dumps({k: proposed.get(k, []) for k in ("preview", "rejection_examples")}, ensure_ascii=False).encode()) <= room:
        report[field] = proposed[field]


class SqlBackfillStore:
    def __init__(self, connection, actor, *, clock=utcnow):
        self.connection, self.actor, self.clock = connection, actor, clock

    @asynccontextmanager
    async def transaction(self, *, readonly=False):
        async with self.connection.transaction(readonly=readonly):
            await self.connection.execute("select set_config('tcg.user_id',$1,true)", str(self.actor))
            await self.connection.execute("select set_config('tcg.request_id',$1,true)", "asking-backfill-" + str(uuid4()))
            await require_platform_admin(self.connection)
            yield

    async def capacity(self):
        state = await check_database_capacity(self.connection)
        if not state.refresh_allowed:
            raise BackfillStop(state.reason)

    async def candidates(self, cursor, scope, limit=100):
        async with self.transaction(readonly=True):
            await self.connection.execute(CUSTOM_PLAN_SQL)
            rows = await self.connection.fetch(CANDIDATES_SQL, *validated_cursor(cursor), limit,
                                                scope.get("system_code"), scope.get("language"),
                                                scope.get("include_priced", False), scope.get("reference_keys"))
        return [dict(r) for r in rows]

    async def quota_budget(self, windows):
        # One snapshot pairs the monotone all-time reservation total with active
        # window receipts. The caller also holds the session backfill lock.
        resets = sorted({window["reset"] for window in windows})
        async with self.transaction(readonly=True):
            row = await self.connection.fetchrow("""
                select coalesce(sum(requests),0)::bigint as total_requests,
                  coalesce(jsonb_agg(jsonb_build_object('report',report)) filter (
                    where exists (
                      select 1 from jsonb_array_elements(
                        case when jsonb_typeof(report#>'{quota,windows}')='array'
                             then report#>'{quota,windows}' else '[]'::jsonb end
                       ) as quota_window
                      where quota_window->>'reset'=any($1::text[])
                    )
                  ),'[]'::jsonb) as receipts
                from tcg.reference_asking_runs
                """, resets)
        receipts = row["receipts"]
        if isinstance(receipts, str):
            receipts = json.loads(receipts)
        return {"total_requests": int(row["total_requests"]), "receipts": receipts}

    async def share_usage(self, start):
        """Calls by consumer since ``start`` (eBay's window), for fair shares (``ebay_shares``)."""
        from . import ebay_shares
        async with self.transaction(readonly=True):
            return await ebay_shares.read_usage(self.connection, start)

    async def open_run(self, run_id, resume_run, *, apply, scope, digest, limit):
        async with self.transaction():
            prior = None
            # Called under the collector's advisory lock, so no other run of
            # this actor is live: a RUNNING row here was cut off by a restart.
            await self.connection.execute(
                "update tcg.reference_asking_runs set status='STOPPED',finished_at=clock_timestamp() "
                "where actor_user_id=$1 and status='RUNNING' and id is distinct from $2",
                self.actor, resume_run)
            if resume_run:
                prior = await self.connection.fetchrow("select * from tcg.reference_asking_runs where id=$1 for update", resume_run)
                if not prior or prior["actor_user_id"] != self.actor:
                    raise BackfillStop("RESUME_RUN_UNAVAILABLE")
                saved = prior["report"]
                if isinstance(saved, str):
                    saved = json.loads(saved)
                if (not isinstance(saved, dict) or saved.get("version") != 1 or saved.get("apply") != apply
                        or saved.get("scope") != scope or saved.get("benchmark_digest") != digest):
                    raise BackfillStop("RESUME_SCOPE_OR_MODE_CHANGED")
                validated_cursor(saved.get("cursor"))
                if prior["status"] == "RUNNING" and prior["budget_day"] == self.clock().date():
                    report = deepcopy(saved)
                    report.update(run_id=str(prior["id"]), status="RUNNING", max_queries=limit,
                                  session_requests=0, requests=int(prior["requests"]))
                    if report.get("pending"):
                        _bump(report, "PRIOR_AMBIGUOUS_ATTEMPT_SKIPPED")
                        report["pending"] = None
                    return report
                if prior["status"] == "RUNNING":
                    await self.capacity()
                    await self.connection.execute("update tcg.reference_asking_runs set status='STOPPED',finished_at=clock_timestamp() where id=$1", prior["id"])
            report = {"version": 1, "run_id": str(run_id), "status": "RUNNING", "apply": apply,
                "scope": scope, "benchmark_digest": digest, "shipping_context": CONTEXT,
                "max_queries": limit, "requests": 0, "session_requests": 0, "cursor": saved.get("cursor") if prior else None,
                "budget_day": self.clock().date().isoformat(),
                "previous_run_id": str(resume_run) if prior else None, "pending": None,
                "stats": {"scanned": 0, "collected": 0, "matched": 0, "written": 0, "summaries_seen": 0},
                "rejections": {}, "database_price_writes": 0, "inventory_writes": 0, "store_price_writes": 0}
            await self.capacity()
            await self.connection.execute("insert into tcg.reference_asking_runs(id,actor_user_id,report) values($1,$2,$3::jsonb)", run_id, self.actor, report)
            return report

    async def save(self, report):
        if len(json.dumps(report, ensure_ascii=False).encode()) > 15_500:
            raise BackfillStop("RUN_REPORT_SIZE_LIMIT")
        await self.capacity()
        saved = await self.connection.fetchval("update tcg.reference_asking_runs set report=$2::jsonb where id=$1 and status='RUNNING' returning id", UUID(report["run_id"]), report)
        if saved is None:
            raise BackfillStop("RUN_NO_LONGER_ACTIVE")

    async def checkpoint(self, report):
        async with self.transaction():
            await self.save(report)

    async def reserve(self, report, reference):
        if report.get("budget_day") != self.clock().date().isoformat():
            raise BackfillStop("UTC_DAY_CHANGED_RESUME_REQUIRED")
        updated = deepcopy(report)
        updated.update(cursor=cursor_for(reference), pending=cursor_for(reference))
        async with self.transaction():
            daily = await self.connection.fetchval("select coalesce(sum(requests),0)::integer from tcg.reference_asking_runs where budget_day=(clock_timestamp() at time zone 'UTC')::date")
            cap = ONE_CALL_DAILY_LIMIT if report.get("discovery_strategy") == ONE_CALL_STRATEGY else MAX_DAILY
            if daily >= cap:
                raise BackfillStop("DAILY_BROWSE_BUDGET_EXHAUSTED")
            await self.capacity()
            used = await self.connection.fetchval("select tcg.reserve_reference_asking_request($1)", UUID(report["run_id"]))
            updated.update(requests=int(used), session_requests=report["session_requests"] + 1)
            await self.save(updated)
        return updated  # Committed before the caller can make its HTTP request.

    async def result(self, report, reference, estimate):
        updated = deepcopy(report)
        updated["pending"] = None
        async with self.transaction():
            if estimate["status"] == "READY" and report["apply"]:
                current = await self.connection.fetchrow(CURRENT_SQL, *cursor_for(reference))
                reason = None
                if current is None or identity_fingerprint(dict(current)) != identity_fingerprint(reference):
                    reason = "REFERENCE_IDENTITY_CHANGED"
                elif current.get("has_current_asking") is True or (not current["needs_price"] and not (
                        report["scope"].get("include_priced") is True
                        and current.get("has_current_asking") is False)):
                    reason = "CURRENT_EVIDENCE_ALREADY_AVAILABLE"
                elif reference_asking_eligibility(dict(current)):
                    reason = "REFERENCE_NO_LONGER_ELIGIBLE"
                if reason:
                    _bump(updated, reason)
                else:
                    observed = datetime.fromisoformat(estimate["observed_at"])
                    expires = datetime.fromisoformat(estimate["expires_at"])
                    checked = self.clock()
                    if not observed <= checked < expires:
                        raise BackfillStop("ESTIMATE_EXPIRED_BEFORE_WRITE")
                    evidence = compact_evidence(estimate, reference, report["benchmark_digest"])
                    snapshot_id = uuid4()
                    values = (*cursor_for(reference), snapshot_id, {k: reference.get(k) for k in IDENTITY},
                        estimate["estimate_minor"], estimate["estimate_high_minor"], "GBP", estimate["sample_count"],
                        estimate["seller_count"], observed, checked, expires, estimate["method_version"], evidence,
                        UUID(report["run_id"]), self.actor)
                    await self.capacity()
                    await self.connection.fetchval(HISTORY_SQL, *values)
                    await self.capacity()
                    await self.connection.fetchval(CACHE_SQL, snapshot_id)
                    updated["stats"]["written"] += 1
                    if "funnel" in updated:
                        updated["funnel"]["estimates_persisted"] += 1
                    updated["database_price_writes"] += 1
            await self.save(updated)
        return updated

    async def finish(self, report):
        async with self.transaction():
            await self.save(report)
            await self.capacity()
            await self.connection.execute("update tcg.reference_asking_runs set status=$2,finished_at=clock_timestamp() where id=$1 and status='RUNNING'", UUID(report["run_id"]), report["status"])


async def execute_backfill(store, client, report, *, quota_reader=read_browse_quota,
                           checkpoint=lambda report: None, clock=utcnow, sleep=asyncio.sleep,
                           monotonic=time.monotonic, multi_query=False, one_call=False,
                           observe=None, batch_details=False):
    """Orchestration separated from SQL so failure/commit ordering is testable.

    The opt-in Lovable-derived plan discovers more eBay summaries, but every
    Browse call still uses the existing durable quota reservation, and all
    final matches use the unchanged deterministic estimator.
    """
    windows, session_used, next_request, scanned = [], 0, 0.0, 0
    quota_baseline = 0
    deadline = monotonic() + (4 * 60 * 60 if one_call else MAX_RUN_SECONDS)
    scan_limit = 100_000 if one_call else MAX_SCAN
    detail_cache = {}
    begin_funnel(report)
    begin_line_receipts(report)
    named_targets = (report.get("scope") or {}).get("reference_keys") is not None
    for key in ("search_requests", "detail_requests", "details_observed", "detail_cache_hits"):
        report["stats"].setdefault(key, 0)
    if batch_details:
        report["detail_strategy"] = BATCH_DETAIL_STRATEGY
        for key in ("batch_detail_requests", "details_in_batches", "batch_fallback_no_bulk_allowance"):
            report["stats"].setdefault(key, 0)
    bulk_used = {"quota": (), "used": 0}  # getItems calls since the last quota read
    if one_call:
        report["discovery_strategy"] = ONE_CALL_STRATEGY
        report["stats"].setdefault("summary_only_ready", 0)
        report["stats"].setdefault("summary_only_rejected", 0)
    if multi_query:
        report["discovery_strategy"] = "LOVABLE_MULTI_QUERY_RAILWAY_V2_EFFICIENT"
        report["stats"].setdefault("search_variants_used", 0)
        report["stats"].setdefault("distinct_summaries", 0)

    async def request(reference, operation, kind, *, first_search=True):
        """One shared reservation/rate/deadline path for *every* Browse GET."""
        nonlocal report, session_used, next_request, windows, quota_baseline
        if session_used >= report["max_queries"] or monotonic() >= deadline:
            return False, None
        delay = next_request - monotonic()
        if delay > 0:
            await sleep(delay)
        if monotonic() >= deadline:
            return False, None
        if session_used - quota_baseline >= QUOTA_REFRESH_REQUESTS:
            report["quota"] = await refreshed_quota(store, client, quota_reader=quota_reader, clock=clock)
            windows, quota_baseline = report["quota"]["windows"], session_used
            report["quota"]["session_requests_at_refresh"] = quota_baseline
            await store.checkpoint(report)
            checkpoint(report)
        if monotonic() >= deadline:
            return False, None
        allow_quota_request(windows, session_used - quota_baseline, clock())
        # Persist the call classification with its durable charge. A failed or
        # interrupted GET still consumes the slot and retains the card cursor.
        updated = deepcopy(report)
        updated["stats"][kind] += 1
        line = line_receipt(updated, reference["system_code"])
        line["requests"] += 1
        if kind == "search_requests" and first_search:
            updated["funnel"]["references_searched"] += 1
            # A run without named cards counts each card it asks about.
            line["targets"] += 0 if named_targets else 1
        report = await store.reserve(updated, reference)
        checkpoint(report)
        session_used += 1
        next_request = monotonic() + 1.0
        return True, await operation()

    try:
        report["quota"] = await refreshed_quota(store, client, quota_reader=quota_reader, clock=clock)
        windows = report["quota"]["windows"]
        await store.checkpoint(report)
        checkpoint(report)
        while session_used < report["max_queries"] and scanned < scan_limit and monotonic() < deadline:
            rows = await store.candidates(report.get("cursor"), report["scope"], min(100, scan_limit-scanned))
            if not rows:
                report["status"] = "COMPLETE"
                break
            for reference in rows:
                if session_used >= report["max_queries"] or scanned >= scan_limit or monotonic() >= deadline:
                    break
                scanned += 1
                report["stats"]["scanned"] += 1
                reason = reference_asking_eligibility(reference)
                try:
                    query = search_query(reference) if reason is None else None
                except BackfillStop as exc:
                    reason = exc.code
                if reason:
                    report["cursor"] = cursor_for(reference)
                    _bump(report, reason)
                    continue
                if one_call:
                    # Exactly one quota-reserved Browse search per distinct
                    # eligible canonical reference: no getItem, no retries.
                    # The unchanged estimator may accept *only* complete,
                    # explicit identity/condition/shipping evidence available
                    # in the official summary. Its audit retains
                    # acquisition=SEARCH_SUMMARY and never invents sold data.
                    performed, payload = await request(
                        reference,
                        lambda: client.search_items(
                            query=query, limit=40,
                            item_location_country="GB", fixed_price_only=True),
                        "search_requests",
                    )
                    if not performed:
                        break
                    observed = clock()
                    summaries = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
                    if not isinstance(summaries, list) or len(summaries) > 40:
                        raise BackfillStop("INVALID_BROWSE_SUMMARIES")
                    report["stats"]["collected"] += 1
                    line_receipt(report, reference["system_code"])["searched"] += 1
                    report["stats"]["summaries_seen"] += len(summaries)
                    report["funnel"]["searches_returning_listings"] += bool(summaries)
                    report["funnel"]["candidates_discovered"] += len(summaries)
                    estimate = estimate_reference_asking_price(
                        reference, summaries, observed_at=observed, now=clock())
                    # Exact title/condition/grade evidence is a prerequisite,
                    # but expensive cards still require human review when
                    # based only on the one-call listing summaries.
                    if (estimate["status"] == "READY"
                            and (estimate.get("estimate_minor") or 0) >= 15_000):
                        estimate["status"] = "HIGH_VALUE_SUMMARY_REVIEW"
                    outcomes = report["funnel"]["reference_outcomes"]
                    status = estimate["status"]
                    outcomes[status] = outcomes.get(status, 0) + 1
                    report["funnel"]["summary_rows_evaluated"] = (
                        report["funnel"].get("summary_rows_evaluated", 0) + len(summaries))
                    line_receipt(report, reference["system_code"])[
                        "priced" if status == "READY" else "insufficient"] += 1
                    if status == "READY":
                        report["stats"]["matched"] += 1
                        report["stats"]["summary_only_ready"] += 1
                        report["funnel"]["estimates_generated"] += 1
                    else:
                        report["stats"]["summary_only_rejected"] += 1
                        _bump(report, status)
                    for code, count in estimate.get("rejection_counts", {}).items():
                        _bump(report, "SUMMARY_" + code, count)
                    # Persist a durable cursor/receipt after every search, even
                    # when no card can be priced from summary evidence.
                    report = await store.result(report, reference, estimate)
                    checkpoint(report)
                    continue
                if multi_query:
                    # Port of Lovable's diverse retrieval; no calls originate from
                    # Lovable itself. Each search and detail consumes one durable
                    # Railway reservation. Summary rows never prove identity.
                    queries = build_reference_search_plan(reference)
                    if not queries:
                        report["cursor"] = cursor_for(reference)
                        _bump(report, "MULTI_QUERY_IDENTITY_REQUIRED")
                        continue
                    summaries = []
                    seen_ids = set()
                    observed = clock()
                    performed_searches = 0
                    for query_variant in queries:
                        performed, payload = await request(
                            reference,
                            lambda q=query_variant: client.search_items(
                                query=q, limit=40, item_location_country="GB",
                                fixed_price_only=True),
                            "search_requests", first_search=performed_searches == 0,
                        )
                        if not performed:
                            break
                        performed_searches += 1
                        results = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
                        if not isinstance(results, list) or len(results) > 40:
                            raise BackfillStop("INVALID_BROWSE_SUMMARIES")
                        report["stats"]["summaries_seen"] += len(results)
                        report["funnel"]["searches_returning_listings"] += bool(results)
                        report["funnel"]["candidates_discovered"] += len(results)
                        observed = min(observed, clock())
                        for row in results:
                            if not isinstance(row, dict):
                                continue
                            item_id = row.get("itemId")
                            if not isinstance(item_id, str) or item_id in seen_ids:
                                continue
                            seen_ids.add(item_id)
                            if len(summaries) < MAX_CANDIDATE_SUMMARIES:
                                summaries.append(row)
                        # Summary plausibility is insufficient: the first 40
                        # listings may all be wrong-set/graded/Japanese cards.
                        # Stop early only when >=5 independent sellers have
                        # already passed the existing *full* identity+condition
                        # matcher on their discovery summaries. Even then, the
                        # saved estimate still requires independently fetched
                        # getItem details and three post-outlier sellers.
                        spec, spec_reason = _reference_spec(reference)
                        exact_sellers = set()
                        if spec_reason is None:
                            for candidate in summaries:
                                if _matches(candidate, reference, spec) is not None:
                                    continue
                                seller = candidate.get("seller")
                                name = seller.get("username") if isinstance(seller, dict) else None
                                if isinstance(name, str) and name.strip():
                                    exact_sellers.add(name.strip().casefold())
                        if len(exact_sellers) >= EARLY_STOP_PLAUSIBLE:
                            break
                    if not performed_searches:
                        break
                    report["stats"]["search_variants_used"] += performed_searches
                    report["stats"]["distinct_summaries"] += len(summaries)
                    detail_limit = MAX_DETAILS_PER_REFERENCE
                else:
                    performed, payload = await request(reference, lambda: client.search_items(
                        query=query, limit=100, item_location_country="GB",
                        fixed_price_only=True), "search_requests")
                    if not performed:
                        break
                    observed = clock()
                    summaries = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
                    if not isinstance(summaries, list) or len(summaries) > 100:
                        raise BackfillStop("INVALID_BROWSE_SUMMARIES")
                    report["stats"]["summaries_seen"] += len(summaries)
                    report["funnel"]["searches_returning_listings"] += bool(summaries)
                    report["funnel"]["candidates_discovered"] += len(summaries)
                    detail_limit = MAX_ITEM_DETAILS_PER_CARD
                report["stats"]["collected"] += 1
                line_receipt(report, reference["system_code"])["searched"] += 1
                # Search fields are discovery/diagnostics only. Missing item
                # aspects are retrieved through getItem before any acceptance.
                diagnostic = estimate_reference_asking_price(reference, summaries, observed_at=observed, now=observed)
                for code, count in diagnostic["rejection_counts"].items():
                    _bump(report, "SUMMARY_" + code, count)
                details = []
                selected_ids = item_detail_candidates(reference, summaries, limit=detail_limit)
                report["funnel"]["selected_detail_candidates"] += len(selected_ids)
                seller_keys = summary_seller_keys(summaries)
                if selected_ids and not three_sellers_reachable(reference, [], selected_ids, seller_keys,
                                                                observed=observed, now=observed):
                    # Fewer than three sellers' listings survive the summary check: no detail
                    # read can make a price, so none is paid for. The card ends as before.
                    report["stats"]["detail_calls_avoided_unreachable"] = (
                        report["stats"].get("detail_calls_avoided_unreachable", 0) + len(selected_ids))
                    selected_ids = []
                uncached = [item_id for item_id in selected_ids if item_id not in detail_cache]
                # Each charged call saves a copy of the report, so a quota read is told apart
                # by its own markers, not by object identity.
                quota_read = ((report.get("quota") or {}).get("global_requests_at_refresh"),
                              (report.get("quota") or {}).get("session_requests_at_refresh"))
                if bulk_used["quota"] != quota_read:
                    bulk_used.update(quota=quota_read, used=0)
                batch_room = batch_details and bulk_allows((report.get("quota") or {}).get("bulk"),
                                                           bulk_used["used"])
                if batch_details and uncached and not batch_room:
                    report["stats"]["batch_fallback_no_bulk_allowance"] += 1
                if batch_room and uncached:
                    # getItems (TCG_ASKING_BATCH_DETAILS_ENABLED): every selected listing in
                    # one call (20 per batch), each batch reserved on the same durable ledger
                    # as one Browse call, before the request. The per-listing loop below then
                    # reads the same bounded evidence from the cache.
                    for batch in batch_detail_ids(uncached):
                        if not bulk_allows(report["quota"].get("bulk"), bulk_used["used"]):
                            break
                        performed, payload = await request(
                            reference, lambda ids=tuple(batch): client.get_items(list(ids)), "detail_requests")
                        if not performed:
                            break
                        acquired = clock()
                        bulk_used["used"] += 1
                        report["stats"]["batch_detail_requests"] += 1
                        report["stats"]["details_in_batches"] += len(batch)
                        for item_id, detail in batch_item_details(payload, batch).items():
                            detail_cache[item_id] = (detail, acquired)
                            report["stats"]["details_observed"] += int(detail is not None)
                            report["funnel"]["full_details_retrieved"] += int(detail is not None)
                    # Out of calls or time: the loop below finds no cached detail, asks once,
                    # is refused by the same limit, and the card is recorded as before.
                for position, item_id in enumerate(selected_ids):
                    if item_id in detail_cache:
                        detail, acquired = detail_cache[item_id]
                        report["stats"]["detail_cache_hits"] += 1
                    else:
                        if details and not three_sellers_reachable(
                                reference, details, selected_ids[position:], seller_keys,
                                observed=observed, now=clock()):
                            report["stats"]["detail_calls_avoided_unreachable"] = (
                                report["stats"].get("detail_calls_avoided_unreachable", 0)
                                + sum(1 for later in selected_ids[position:] if later not in detail_cache))
                            break
                        performed, payload = await request(reference, lambda: client.get_item(item_id), "detail_requests")
                        if not performed:
                            break
                        acquired = clock()
                        detail = bounded_item_detail(payload, item_id)
                        # Even an invalid response is cached to avoid repeating
                        # a charged ambiguous call during this invocation.
                        detail_cache[item_id] = (detail, acquired)
                        report["stats"]["details_observed"] += int(detail is not None)
                        report["funnel"]["full_details_retrieved"] += int(detail is not None)
                    if detail is None:
                        _bump(report, "DETAIL_ITEM_ID_MISMATCH")
                        continue
                    # Reusing a response never renews its evidence lifetime.
                    observed = min(observed, acquired)
                    details.append(detail)
                    # Do not spend more getItem calls once the unchanged
                    # estimator confirms a READY value from >=3 fully fetched
                    # independent sellers. This is the *same* condition used
                    # for persistence, not summary plausibility.
                    if multi_query and len(details) >= 3:
                        interim = estimate_reference_asking_price(
                            reference, details, observed_at=observed, now=clock())
                        if interim["status"] == "READY":
                            report["stats"]["detail_calls_avoided_after_ready"] = (
                                report["stats"].get("detail_calls_avoided_after_ready", 0)
                                + len(selected_ids) - len(details))
                            break
                estimate = estimate_reference_asking_price(reference, details, observed_at=observed, now=clock())
                if observe is not None:
                    # Diagnostics only: the caller sees what was read and
                    # decided. It cannot change the estimate or the receipt.
                    observe(reference, tuple(details), estimate, observed)
                record_estimate(report, estimate)
                line_receipt(report, reference["system_code"])[
                    "priced" if estimate["status"] == "READY" else "insufficient"] += 1
                if estimate["status"] == "READY":
                    report["stats"]["matched"] += 1
                else:
                    _bump(report, estimate["status"])
                for code, count in estimate["rejection_counts"].items():
                    _bump(report, code, count)
                add_review_examples(report, reference, details or summaries, estimate, observed)
                report = await store.result(report, reference, estimate)
                checkpoint(report)
            else:
                continue
            break
        if report["status"] == "RUNNING":
            reason = ("REQUEST_LIMIT" if session_used >= report["max_queries"] else
                      "SCAN_LIMIT" if scanned >= scan_limit else "TIME_LIMIT")
            report.update(status="INCOMPLETE", stop_reason=reason)
    except BackfillStop as exc:
        report.update(status="STOPPED", stop_reason=exc.code)
    except EbayApiError as exc:
        report.update(status="STOPPED", stop_reason="EBAY_PROVIDER_ERROR",
                      provider_status=exc.status_code, retry_after_seconds=exc.retry_after_seconds)
    except Exception as exc:
        report.update(status="FAILED", stop_reason="BACKFILL_OPERATION_FAILED", error_class=type(exc).__name__)
    report["finished_at"] = clock().isoformat()
    try:
        await store.finish(report)
    except Exception as exc:
        report["receipt_persistence_error"] = type(exc).__name__
    checkpoint(report)
    return report


async def backfill_reference_asking(pool, actor, client=None, *, run=False, apply=False, max_queries=25,
                                    resume_run=None, run_id=None, system_code=None, language=None,
                                    include_priced=False, reference_keys=None,
                                    postcode=None, checkpoint=lambda report: None, clock=utcnow,
                                    quota_reader=read_browse_quota, multi_query=False,
                                    one_call=False, auto_continue=False, observe=None,
                                    batch_details=False):
    if (type(multi_query) is not bool or type(one_call) is not bool or type(auto_continue) is not bool
            or type(batch_details) is not bool):
        raise ValueError("search modes, auto_continue and batch_details must be booleans")
    if batch_details and one_call:
        raise ValueError("ONE_CALL_MODE_CONFLICT")
    if (multi_query and one_call) or (auto_continue and (not one_call or not run or resume_run is not None)):
        raise ValueError("ONE_CALL_MODE_CONFLICT")
    max_allowed = ONE_CALL_DAILY_LIMIT if one_call else MAX_DAILY
    if type(max_queries) is not int or not 1 <= max_queries <= max_allowed or (apply and not run):
        raise ValueError(f"Use 1..{max_allowed} queries and explicit --run with --apply")
    scope = acquisition_scope(system_code=system_code, language=language,
                              include_priced=include_priced, reference_keys=reference_keys)
    actor = UUID(str(actor))
    run_id = UUID(str(run_id)) if run_id else uuid4()
    resume_run = UUID(str(resume_run)) if resume_run else None
    async with pool.acquire() as connection:
        store = SqlBackfillStore(connection, actor, clock=clock)
        if not run:
            if resume_run:
                raise ValueError("--resume-run requires --run")
            eligible, rejected = [], {}
            cursor, scanned = None, 0
            scan_limit = min(MAX_SCAN, max_queries * 20)
            while scanned < scan_limit and len(eligible) < max_queries:
                rows = await store.candidates(cursor, scope, min(100, scan_limit-scanned))
                if not rows:
                    break
                for reference in rows:
                    cursor = cursor_for(reference)
                    scanned += 1
                    reason = reference_asking_eligibility(reference)
                    try:
                        query = search_query(reference) if reason is None else None
                    except BackfillStop as exc:
                        reason = exc.code
                    if reason:
                        rejected[reason] = rejected.get(reason, 0) + 1
                        continue
                    eligible.append({"reference": dict(zip(KEYS, cursor_for(reference))), "query": query})
                    if len(eligible) == max_queries:
                        break
            report = {"status": "PLAN_ONLY", "run_id": str(run_id), "requests": 0, "database_writes": 0,
                      "max_queries": max_queries, "scope": scope, "candidates": eligible, "rejections": rejected}
            checkpoint(report)
            return report
        if client is None:
            raise BackfillStop("OFFICIAL_EBAY_CLIENT_REQUIRED")
        if auto_continue:
            # Continue at last inspected reference across days without
            # repeatedly spending the daily budget on the same failures.
            # A COMPLETE previous run exhausted the eligible catalogue;
            # start a fresh full pass only then.
            async with store.transaction(readonly=True):
                previous = await connection.fetchrow("""
                    select id,status from tcg.reference_asking_runs
                    where actor_user_id=$1
                      and report->>'discovery_strategy'=$2
                      and report->'scope'=$3::jsonb
                    order by started_at desc limit 1
                """, actor, ONE_CALL_STRATEGY, json.dumps(scope))
            if previous and previous["status"] != "COMPLETE":
                resume_run = previous["id"]
        digest = benchmark_digest(postcode)
        locked = await connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", LOCK_NAME)
        if not locked:
            raise BackfillStop("BACKFILL_ALREADY_RUNNING")
        try:
            report = await store.open_run(run_id, resume_run, apply=apply, scope=scope, digest=digest, limit=max_queries)
            checkpoint(report)
            desired_strategy = (ONE_CALL_STRATEGY if one_call else
                                "LOVABLE_MULTI_QUERY_RAILWAY_V2_EFFICIENT" if multi_query else
                                "LEGACY_SINGLE_QUERY")
            saved_strategy = report.get("discovery_strategy", "LEGACY_SINGLE_QUERY")
            if resume_run and saved_strategy != desired_strategy:
                raise BackfillStop("DISCOVERY_STRATEGY_MISMATCH")
            report["discovery_strategy"] = desired_strategy
            return await execute_backfill(store, client, report, quota_reader=quota_reader,
                                          checkpoint=checkpoint, clock=clock,
                                          multi_query=multi_query, one_call=one_call,
                                          observe=observe, batch_details=batch_details)
        finally:
            await connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", LOCK_NAME)


