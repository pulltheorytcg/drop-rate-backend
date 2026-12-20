"""Catalogue-wide coverage receipts: missing evidence is never a zero price."""
import asyncio
import logging
import time
from uuid import uuid4

from fastapi.encoders import jsonable_encoder

from .db import user_connection
from .reference_applicability import DIGITAL_REFERENCE_SQL
from .reference_asking_display import asking_cache_join
from .catalogue_coverage_context import read_catalogue_context

logger = logging.getLogger(__name__)


class SharedCoverageCache:
    """Briefly reuse the *global* price-coverage report, never owner data.

    The full 70k-card, exact-evidence aggregation is expensive on a small PG
    instance. Coalesce concurrent readers and cap staleness at two minutes;
    failed queries are never cached, and a cancelled HTTP request does not
    cancel a refresh that other authorised readers are awaiting.
    """

    def __init__(self, *, ttl_seconds=120, clock=time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._value = None
        self._expires_at = 0
        self._pending = None
        self._lock = asyncio.Lock()

    async def get(self, load):
        if self._value is not None and self.clock() < self._expires_at:
            return self._value
        async with self._lock:
            if self._value is not None and self.clock() < self._expires_at:
                return self._value
            if self._pending is None:
                self._pending = asyncio.create_task(self._refresh(load))
            pending = self._pending
        return await asyncio.shield(pending)

    async def _refresh(self, load):
        try:
            value = await load()
            self._value = value
            self._expires_at = self.clock() + self.ttl_seconds
            return value
        finally:
            async with self._lock:
                if self._pending is asyncio.current_task():
                    self._pending = None


_shared_coverage_cache = SharedCoverageCache()


async def shared_price_coverage(pool, user_id, request_id):
    """Use only after the request's normal authentication and access checks."""
    async def load():
        started = time.perf_counter()
        async with user_connection(pool, user_id, request_id) as connection:
            # A cold global scan can exceed the ordinary 15-second budget on
            # the small production database. Match the bounded daily report;
            # SET LOCAL ends with this transaction and the shared cache still
            # coalesces concurrent readers into one scan.
            await connection.execute("select set_config('statement_timeout','45000',true)")
            rows = await connection.fetch(COVERAGE_SQL, timeout=50)
            context = await read_catalogue_context(connection, rows)
        items = [dict(row) for row in rows]
        duration_ms = round((time.perf_counter() - started) * 1000)
        if duration_ms >= 500:
            logger.info('CATALOGUE_COVERAGE_REFRESH_TIMING duration_ms=%s groups=%s',
                        duration_ms, len(items))
        return jsonable_encoder({
            'scope': 'SQL_REFERENCE_CARDS_AND_SEALED_PRODUCTS',
            **context,
            'items': items,
            'total': sum(row['products'] for row in items),
            'summary': coverage_summary(items, context['catalogue']),
        })

    return await _shared_coverage_cache.get(load)

# Cards with a current eBay asking price, found from the (small) asking cache
# first and read back by primary key. The shared eligibility text is unchanged.
# Joining asking_cache_join() straight onto the 70k-card scan let the planner
# estimate its printing-group count as one row and merge it on game/language
# only: 167 million rejected row pairs, 94 s against the 45 s budget
# (live EXPLAIN ANALYZE, 29 Nov 2026). Every daily pass then failed before the
# Cardmarket download from 00:08 UTC that day.
# The cached cards are materialised first: with the group count estimated as
# one row the planner otherwise drives from all ~9,600 groups (17 s).
ASKING_REFS_SQL = '''select r.* from tcg.reference_asking_prices cached
 join tcg.reference_cards r
   on (r.provider,r.system_code,r.language,r.provider_id)=
      (cached.provider,cached.system_code,cached.language,cached.provider_id)'''
ASKING_CURRENT_SQL = f'''select r.provider,r.system_code,r.language,r.provider_id,a.estimate_minor
 from asking_refs r
 left join tcg.reference_sets s using(provider,system_code,language,set_id)
 {asking_cache_join()}
 where a.provider_id is not null'''

ASKING_CURRENT_CTES = f'''with asking_refs as materialized ({ASKING_REFS_SQL}
), asking_current as materialized ({ASKING_CURRENT_SQL}
)'''

COVERAGE_SQL = f'''{ASKING_CURRENT_CTES}, coverage as (
 select 'CARD'::text as kind,r.system_code,r.language,
   case when {DIGITAL_REFERENCE_SQL} then 'NOT_APPLICABLE_DIGITAL'
        when p.market_value_minor>0 and (p.pricing_updated_at>=now()-interval '7 days' and p.expires_at>now())
          and p.quotes->0->>'source'='CARDMARKET_BULK_SINGLES' then 'MIXED_LANGUAGE_GUIDE'
        -- A GBP guide or provider check is not verified market value. Only
        -- source-dated, physically eligible language-matched quotes qualify;
        -- catalogue coverage is at least ONE quote, not all finish/grade variants.
        when exists (
          select 1 from jsonb_array_elements(coalesce(p.quotes,'[]'::jsonb)) q
          where q->>'physical_valuation_eligible'='true'
            and q->>'reference_language'=r.language
            and (q->>'price_gbp_minor')~'^[0-9]+$'
            and (q->>'price_gbp_minor')::bigint>0
            and (q->>'observed_at')::timestamptz>=now()-interval '14 days'
        ) then 'REFERENCE_AVAILABLE'
        when p.market_value_minor>0 and (p.pricing_updated_at>=now()-interval '7 days' and p.expires_at>now()) then 'MIXED_LANGUAGE_GUIDE'
        -- Founder-approved asking-based market model: exact UK Browse listings,
        -- independent sellers and unchanged printing identity. Not sold proof.
        when ak.provider_id is not null then 'ASKING_BASED_MARKET_VALUE'
        when p.market_value_minor>0 and (p.expires_at is null or p.expires_at<=now()) then 'STALE_EVIDENCE'
        when b.market_value_minor>0 and (b.expires_at is null or b.expires_at<=now()) then 'STALE_EVIDENCE'
        when b.market_value_minor>0
          and b.quotes->0->>'source'='DROP_RATE_COMPUTED_MARKET_V1'
          and (b.pricing_updated_at>=now()-interval '7 days' and b.expires_at>now())
          and b.expires_at>now() then 'DROP_RATE_CALCULATED_VALUE'
        when b.market_value_minor>0
          and (b.quotes->0->>'source'='DROP_RATE_COMPUTED_MARKET_V1'
               or b.pricing_updated_at<now()-interval '7 days')
          then 'STALE_EVIDENCE'
        when b.market_value_minor>0 and (b.pricing_updated_at>=now()-interval '7 days' and b.expires_at>now()) then 'MIXED_LANGUAGE_GUIDE'
        when p.quotes<>'[]'::jsonb and (p.pricing_updated_at>=now()-interval '7 days' and p.expires_at>now()) then 'US_CONTEXT_ONLY'
        when p.checked_at is not null and (p.expires_at is null or p.expires_at<=now()) then 'STALE_EVIDENCE'
        when p.pricing_updated_at<now()-interval '7 days' then 'STALE_EVIDENCE'
        -- These languages/games have no licensed exact GBP source in the
        -- connected daily adapters. A different-language guide is not proof.
        when r.system_code in ('NARUTO_BANDAI_LEGACY','NARUTO_KAYOU')
          or (r.language='Japanese' and r.system_code in
             ('ONE_PIECE_CARD_GAME','DRAGON_BALL_SUPER_FUSION_WORLD'))
          then 'SOURCE_ACCESS_REQUIRED'
        when r.provider='TCGdex' and r.language in ('English','Japanese') and p.checked_at is null then 'AWAITING_DAILY_REFRESH'
        when r.provider='TCGdex' and r.language in ('English','Japanese') then 'EXACT_QUOTE_UNAVAILABLE'
        else 'PROVIDER_MAPPING_REQUIRED' end as status,
   greatest(p.checked_at,b.checked_at) as checked_at,
   (ak.provider_id is not null) as asking_estimate_available,
   (nullif(btrim(r.provider_id),'') is not null and nullif(btrim(r.name),'') is not null
    and nullif(btrim(r.set_id),'') is not null and nullif(btrim(r.card_number),'') is not null
    and nullif(btrim(r.source_url),'') is not null) as reference_complete,
   (nullif(btrim(r.image_url),'') is not null) as artwork_url_available,
   p.market_value_minor as p_minor,b.market_value_minor as b_minor,ak.estimate_minor as ak_minor
 from tcg.reference_cards r left join tcg.reference_sets s using(provider,system_code,language,set_id)
 left join tcg.reference_market_prices p
 on (p.provider,p.system_code,p.language,p.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 and (coalesce(p.quotes->0->>'match_basis','')<>'CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID'
      or r.rarity is not distinct from p.quotes->0->>'reference_rarity')
 and (coalesce(p.quotes->0->>'source','')<>'CARDMARKET_BULK_SINGLES'
      or p.quotes->0->'reference_identity'=jsonb_build_object(
        'name',r.name,'set_id',r.set_id,'card_number',r.card_number,'set_name',s.name))
 left join tcg.reference_catalogue_prices b
 on (b.provider,b.system_code,b.language,b.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 and b.quotes->0->'reference_identity'=jsonb_build_object(
  'name',r.name,'set_id',r.set_id,'card_number',r.card_number,'set_name',s.name)
 left join asking_current ak
 on (ak.provider,ak.system_code,ak.language,ak.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 union all
 select 'SEALED',r.system_code,r.language,
   case when p.market_value_minor>0 and (p.pricing_updated_at>=now()-interval '7 days' and p.expires_at>now()) then 'MIXED_LANGUAGE_GUIDE'
        when p.pricing_updated_at<now()-interval '7 days' then 'STALE_EVIDENCE'
        when r.system_code not in ('POKEMON_TCG','ONE_PIECE_CARD_GAME',
             'DRAGON_BALL_SUPER_MASTERS','DRAGON_BALL_SUPER_FUSION_WORLD') then 'PROVIDER_FEED_REQUIRED'
        when nullif(r.evidence->>'cardmarket_product_id','') is null then 'PROVIDER_MAPPING_REQUIRED'
        when p.checked_at is null then 'AWAITING_DAILY_REFRESH' else 'EXACT_QUOTE_UNAVAILABLE' end,p.checked_at,false,
   (nullif(btrim(r.provider_id),'') is not null and nullif(btrim(r.name),'') is not null
    and nullif(btrim(r.set_id),'') is not null and nullif(btrim(r.source_url),'') is not null),
   (nullif(btrim(r.image_url),'') is not null),
   p.market_value_minor,null::bigint,null::bigint
 from tcg.reference_sealed_products r left join tcg.reference_sealed_market_prices p using(provider,system_code,language,provider_id)
)
select kind,system_code,language,status,count(*)::int as products,min(checked_at) as oldest_check,
 count(*) filter(where asking_estimate_available)::int as asking_estimates,
 count(*) filter(where artwork_url_available)::int as artwork_urls,
 count(*) filter(where not reference_complete)::int as incomplete_references,
 -- Scoreboard only: counted values of one pound or more. The value is the one
 -- behind the status (a guide reached through b implies p has no value).
 count(*) filter(where (status='REFERENCE_AVAILABLE' and p_minor>=100)
   or (status='MIXED_LANGUAGE_GUIDE' and coalesce(nullif(p_minor,0),b_minor)>=100)
   or (status='ASKING_BASED_MARKET_VALUE' and ak_minor>=100))::int as priced_at_100_minor_or_more
from coverage group by kind,system_code,language,status order by kind,system_code,language,status'''

# Availability is global by source/printing, not by owner or the cards anybody
# happens to have scanned. Do not count USD context, stale prices or unresolved
# mappings as verified GBP market values.
# Explicitly track own validated model calculations; never report these as sold.
# MIXED_LANGUAGE_GUIDE and asking estimates are not confirmed market values.
# REFERENCE_AVAILABLE means at least one qualifying quote, not all variants.
PRICED_REFERENCE_STATUSES = frozenset({"REFERENCE_AVAILABLE", "ASKING_BASED_MARKET_VALUE"})
PROVISIONAL_REFERENCE_STATUSES = frozenset({"DROP_RATE_CALCULATED_VALUE"})
# Owner decision A1 (1 Dec 2026): an all-language guide is shown labelled
# "all languages" and counted separately, never as an exact price.
GUIDE_REFERENCE_STATUSES = frozenset({"MIXED_LANGUAGE_GUIDE"})
PHYSICAL_CARD_COVERAGE_TARGET_BPS = 8900  # Current founder goal: 89%, exact integer threshold
# Actions describe the needed evidence, not a guarantee that it can be bought
# or that a source permits redistribution in a user-facing marketplace.
UNPRICED_REFERENCE_ACTIONS = {
    "MIXED_LANGUAGE_GUIDE": "Indicative or mixed-language guide only; obtain exact-print eligible GBP evidence, never promote RRP.",
    "NOT_APPLICABLE_DIGITAL": "Digital TCG Pocket reference; physical resale pricing does not apply.",
    "SOURCE_ACCESS_REQUIRED": "Obtain permitted exact-print GBP market data for this game and language.",
    "PROVIDER_FEED_REQUIRED": "Obtain an approved provider feed covering this game and product type.",
    "PROVIDER_MAPPING_REQUIRED": "Resolve an exact provider product/printing mapping; do not infer parallels.",
    "EXACT_QUOTE_UNAVAILABLE": "Collect eligible recent quotes for the exact printing and language.",
    "AWAITING_DAILY_REFRESH": "Run or verify the existing daily reference refresh.",
    "STALE_EVIDENCE": "Refresh expired market evidence without rewriting price history.",
    "US_CONTEXT_ONLY": "Find a supported GBP/UK reference; USD listings alone are not GBP market value.",
    "DROP_RATE_CALCULATED_VALUE": "An internal provisional baseline is available; collect permitted exact-print market evidence before counting it toward 89%.",
}


def coverage_by_line(by_game, at_100, catalogue=None):
    """Three tiers per product line and language: exact, guide, none.

    Additive scoreboard. SQL lines come from the grouped coverage rows;
    storage-file lines and unpublished games from the catalogue context.
    A count that was not measured is None, never zero.
    """
    lines = []
    for (kind, system, language), stats in sorted(by_game.items()):
        counts = stats["status_counts"]
        stored = stats["total"] - counts.get("NOT_APPLICABLE_DIGITAL", 0)
        if kind != "CARD" or stored <= 0:
            continue
        guide = sum(counts.get(status, 0) for status in GUIDE_REFERENCE_STATUSES)
        lines.append({
            "system_code": system, "language": language, "source": "REFERENCE_CARDS",
            "status": "MEASURED", "stored": stored, "released": stored,
            "exact": stats["priced"], "guide": guide, "none": stored - stats["priced"] - guide,
            "priced_at_100_minor_or_more": at_100.get((system, language)),
            "none_by_reason": {status: count for status, count in sorted(counts.items())
                               if count > 0 and status != "NOT_APPLICABLE_DIGITAL"
                               and status not in PRICED_REFERENCE_STATUSES
                               and status not in GUIDE_REFERENCE_STATUSES},
        })
    if not catalogue or not catalogue.get("r2_reader_enabled"):
        return lines
    stored_lines = {}
    for source in catalogue.get("published_sources", ()):
        line = stored_lines.setdefault((source["system_code"], source["language"]), {
            "system_code": source["system_code"], "language": source["language"],
            "source": "STORAGE_FILE", "status": "MEASURED", "stored": 0, "released": 0,
            "exact": 0, "guide": 0, "none": 0, "priced_at_100_minor_or_more": 0,
            "none_by_reason": {"NO_CARDMARKET_LINK": 0, "FINISH_NOT_PRICED": 0, "NO_SOURCE": 0}})
        line["stored"] += source["stored_references"]
        line["released"] += source["released_references"]
        # Football checklist rows with their own printing's figure (football_prices.py) are exact.
        line["exact"] += source.get("exact_prices") or 0
        if source.get("exact_at_100_minor_or_more") and line["priced_at_100_minor_or_more"] is not None:
            line["priced_at_100_minor_or_more"] += source["exact_at_100_minor_or_more"]
        if source["cardmarket_guides"] is None:
            line["status"] = "NOT_MEASURED"
        reasons = source["none_by_reason"] or {}
        for name, target in (("guide", "cardmarket_guides"), ("none", "without_value"),
                             ("priced_at_100_minor_or_more", "guides_at_100_minor_or_more")):
            line[name] = None if line[name] is None or source[target] is None else line[name] + source[target]
        for reason in line["none_by_reason"]:
            value, total = reasons.get(reason, 0), line["none_by_reason"][reason]
            line["none_by_reason"][reason] = (
                None if source["cardmarket_guides"] is None or value is None or total is None else total + value)
    lines.extend(line for _, line in sorted(stored_lines.items()))
    lines.extend({
        "system_code": game["system_code"], "language": None, "source": "NOT_PUBLISHED",
        "status": "NOT_PUBLISHED", "stored": 0, "released": 0, "exact": 0, "guide": 0, "none": 0,
        "priced_at_100_minor_or_more": 0, "none_by_reason": {},
    } for game in catalogue.get("unpublished_tcg_games", ()))
    return lines


def pictures_by_line(by_game, artwork, catalogue=None):
    """Pictures per product line and language. Additive scoreboard beside ``by_line``.

    SQL lines count physical printings with a picture address (digital-only
    printings are outside the line); storage-file lines come from the catalogue
    context (switch TCG_CATALOGUE_PICTURE_COVERAGE_ENABLED). Not measured is
    None, never zero.
    """
    lines = []
    for (kind, system, language), stats in sorted(by_game.items()):
        stored = stats["total"] - stats["status_counts"].get("NOT_APPLICABLE_DIGITAL", 0)
        if kind != "CARD" or stored <= 0:
            continue
        found = artwork.get((system, language))
        lines.append({"system_code": system, "language": language, "source": "REFERENCE_CARDS",
                      "status": "NOT_MEASURED" if found is None else "MEASURED", "released": stored,
                      "with_picture": found, "without_picture": None if found is None else stored - found,
                      "percent": None if found is None else round(100 * found / stored, 1)})
    stored_lines = {}
    for source in catalogue["storage_file_pictures"]:
        line = stored_lines.setdefault((source["system_code"], source["language"]), {
            "system_code": source["system_code"], "language": source["language"],
            "source": "STORAGE_FILE", "status": "MEASURED", "released": 0,
            "with_picture": 0, "without_picture": 0, "percent": None, "reasons": []})
        line["released"] += source["released"]
        if source["with_picture"] is None:
            line["status"] = "NOT_MEASURED"
            line["with_picture"] = line["without_picture"] = None
        elif line["with_picture"] is not None:
            line["with_picture"] += source["with_picture"]
            line["without_picture"] += source["without_picture"]
        if source.get("reason"):
            line["reasons"].append(source["reason"])
    for _, line in sorted(stored_lines.items()):
        if line["with_picture"] is not None and line["released"]:
            line["percent"] = round(100 * line["with_picture"] / line["released"], 1)
        lines.append(line)
    return lines


def coverage_summary(rows, catalogue=None):
    """Global, owner-independent evidence coverage and actionable missing reasons.

    All counts refer to global reference identities, never physical inventory
    copies. A reported market guide is not a sold-price/grade-specific valuation.
    ``catalogue`` (the catalogue context) only adds storage-file lines to the
    additive ``by_line`` block; every other block is computed from ``rows``.
    """
    groups = {kind: {"total": 0, "priced": 0, "missing": 0} for kind in ("CARD", "SEALED")}
    by_game = {}
    by_status = {}
    digital_cards = 0
    provisional_cards = 0
    asking_backed_cards = 0
    asking_by_game = {}
    at_100 = {}
    artwork = {}
    for row in rows:
        kind = row["kind"]
        if kind not in groups:
            continue
        count = int(row["products"])
        if count < 0:
            raise ValueError("Invalid catalogue coverage count")
        status = str(row["status"])
        if kind == "CARD" and status == "NOT_APPLICABLE_DIGITAL":
            digital_cards += count
        if kind == "CARD" and status in PROVISIONAL_REFERENCE_STATUSES:
            provisional_cards += count
        if kind == "CARD" and status == "ASKING_BASED_MARKET_VALUE":
            asking_backed_cards += count
        priced = count if status in PRICED_REFERENCE_STATUSES else 0
        if kind == "CARD":
            # Rows read before this count existed stay "not measured".
            cohort = (row["system_code"], row["language"])
            value = row.get("priced_at_100_minor_or_more")
            if value is not None and (type(value) is not int or not 0 <= value <= count):
                raise ValueError("Invalid one-pound coverage count")
            at_100[cohort] = (None if value is None or at_100.get(cohort, 0) is None
                              else at_100.get(cohort, 0) + value)
        if kind == "CARD" and status != "NOT_APPLICABLE_DIGITAL":
            # Pictures of physical printings; rows read before this count existed stay "not measured".
            cohort = (row["system_code"], row["language"])
            value = row.get("artwork_urls")
            if type(value) is not int or not 0 <= value <= count:
                value = None   # an odd count is "not measured" here; the context rejects it
            artwork[cohort] = (None if value is None or artwork.get(cohort, 0) is None
                               else artwork.get(cohort, 0) + value)
        asking_count = int(row.get("asking_estimates", 0))
        if asking_count < 0 or asking_count > count:
            raise ValueError("Invalid asking-estimate coverage count")
        # Only add a fallback for an otherwise unpriced physical reference.
        # Existing guides, digital records and sealed products never double count.
        if kind == "CARD" and status not in PRICED_REFERENCE_STATUSES and status != "NOT_APPLICABLE_DIGITAL":
            cohort = (row["system_code"], row["language"])
            asking_by_game[cohort] = asking_by_game.get(cohort, 0) + asking_count
        bucket = by_game.setdefault(
            (kind, row["system_code"], row["language"]),
            {"total": 0, "priced": 0, "missing": 0, "status_counts": {}},
        )
        for group in (groups[kind], bucket):
            group["total"] += count
            group["priced"] += priced
            group["missing"] += count - priced
        bucket["status_counts"][status] = bucket["status_counts"].get(status, 0) + count
        by_status[status] = by_status.get(status, 0) + count

    missing_reasons = [
        {
            "status": status,
            "count": count,
            "next_action": UNPRICED_REFERENCE_ACTIONS.get(
                status, "Review the existing source/printing evidence before assigning a price."
            ),
            "needs_external_data_access": status in {"SOURCE_ACCESS_REQUIRED", "PROVIDER_FEED_REQUIRED"},
        }
        for status, count in by_status.items()
        if status not in PRICED_REFERENCE_STATUSES and count > 0
    ]
    missing_reasons.sort(key=lambda item: (-item["count"], item["status"]))
    physical_total = groups["CARD"]["total"] - digital_cards
    physical_priced = groups["CARD"]["priced"]
    physical_missing = groups["CARD"]["missing"] - digital_cards
    if physical_total < 0 or physical_missing < 0 or physical_priced > physical_total:
        raise ValueError("Invalid physical-card coverage totals")

    # Never round a displayed percentage up to a passing target threshold.
    minimum_priced = (physical_total * PHYSICAL_CARD_COVERAGE_TARGET_BPS + 9999) // 10000
    remaining_to_target = max(0, minimum_priced - physical_priced)
    target_by_game = []
    combined_by_game = []
    for (kind, system, language), stats in sorted(by_game.items()):
        if kind != "CARD":
            continue
        eligible = stats["total"] - stats["status_counts"].get("NOT_APPLICABLE_DIGITAL", 0)
        if eligible <= 0:
            continue
        priced = stats["priced"]
        required = (eligible * PHYSICAL_CARD_COVERAGE_TARGET_BPS + 9999) // 10000
        target_by_game.append({
            "system_code": system, "language": language, "eligible": eligible,
            "priced": priced, "missing": eligible - priced,
            "coverage_percent": round(priced * 100 / eligible, 2),
            "additional_needed": max(0, required - priced),
            "target_met": priced >= required,
        })
        asking = asking_by_game.get((system, language), 0)
        combined_by_game.append({
            "system_code": system, "language": language, "eligible": eligible,
            "supported_reference_values": priced, "asking_price_estimates": asking,
            "covered": priced + asking, "missing": eligible - priced - asking,
            "coverage_percent": round((priced + asking) * 100 / eligible, 2),
            "additional_needed": max(0, required - priced - asking),
            "target_met": priced + asking >= required,
        })
    asking_total = sum(asking_by_game.values())
    combined_covered = physical_priced + asking_total
    # Additive, and only when the catalogue context measured storage-file pictures
    # (switch TCG_CATALOGUE_PICTURE_COVERAGE_ENABLED): earlier blocks never change.
    pictures = ({"pictures_by_line": pictures_by_line(by_game, artwork, catalogue)}
                if catalogue and "storage_file_pictures" in catalogue else {})
    return {
        **pictures,
        "by_kind": groups,
        # Preserve all-reference totals for comparison with earlier receipts.
        # Digital records are explicitly NOT counted as newly priced cards.
        "physical_cards": {
            "total": groups["CARD"]["total"] - digital_cards,
            "priced": groups["CARD"]["priced"],
            "missing": groups["CARD"]["missing"] - digital_cards,
        },
        "non_physical_cards": digital_cards,
        "provisional_model_estimates": {
            "scope": "OTHERWISE_UNPRICED_PHYSICAL_REFERENCE_CARDS",
            "count": provisional_cards,
            "status": "DROP_RATE_CALCULATED_VALUE",
            "source": "DROP_RATE_COMPUTED_MARKET_V1",
            "verified_coverage_eligible": False,
            "physical_valuation_eligible": False,
        },
        "asking_based_market_values": {
            "scope": "CANONICAL_PHYSICAL_REFERENCE_PRINTINGS_ONLY",
            "count": asking_backed_cards,
            "source": "EBAY_OFFICIAL_BROWSE",
            "method_version": "DROP_RATE_UK_ASKING_MARKET_V1",
            "basis": "CURRENT_UK_ACTIVE_ASKING_LISTINGS",
            "verified_completed_sale_count": 0,
            "physical_copy_price_published": False,
        },
        "asking_price_estimates": {
            "scope": "OTHERWISE_UNPRICED_PHYSICAL_REFERENCE_CARDS",
            "count": asking_total,
            "status": "ASKING_PRICE_ESTIMATE",
            "source": "EBAY_OFFICIAL_BROWSE",
            "physical_valuation_eligible": False,
        },
        "combined_coverage_target": {
            "scope": "GLOBAL_PHYSICAL_REFERENCE_CARDS_WITH_ASKING_ESTIMATES",
            "target_percent": PHYSICAL_CARD_COVERAGE_TARGET_BPS // 100,
            "eligible": physical_total,
            "supported_reference_values": physical_priced,
            "asking_price_estimates": asking_total,
            "covered": combined_covered,
            "missing": physical_total - combined_covered,
            "minimum_covered": minimum_priced,
            "additional_needed": max(0, minimum_priced - combined_covered),
            "coverage_percent": round(combined_covered * 100 / physical_total, 2) if physical_total else 0.0,
            "target_met": physical_total > 0 and combined_covered >= minimum_priced,
            "by_game_language": combined_by_game,
            "disclaimer": (
                "Counts supported dated GBP references plus separately labelled current asking-price estimates. "
                "Asking prices are not completed sales or physical-copy valuations. "
                "Internal model estimates do not count as source-backed evidence. "
                "Digital Pocket records are excluded."
            ),
        },
        "coverage_target": {
            "scope": "GLOBAL_PHYSICAL_REFERENCE_CARDS",
            "target_percent": PHYSICAL_CARD_COVERAGE_TARGET_BPS // 100,
            "eligible": physical_total,
            "priced": physical_priced,
            "missing": physical_missing,
            "minimum_priced": minimum_priced,
            "additional_needed": remaining_to_target,
            "coverage_percent": round(physical_priced * 100 / physical_total, 2)
                if physical_total else 0.0,
            "target_met": physical_total > 0 and physical_priced >= minimum_priced,
            "priced_statuses": sorted(PRICED_REFERENCE_STATUSES),
            "by_game_language": target_by_game,
            "disclaimer": (
                "This counts dated GBP reference prices, including independent-seller asking-derived "
                "Market Values when the exact UK listing evidence is live. Asking prices and guides "
                "are not confirmed completed sales or grade-specific physical-copy valuations. "
                "Digital Pocket records are excluded."
            ),
        },
        "by_game": [
            {"kind": kind, "system_code": system, "language": language, **stats}
            for (kind, system, language), stats in sorted(by_game.items())
        ],
        "by_status": dict(sorted(by_status.items())),
        # Owner decision A1 (1 Dec 2026): exact prices, all-language guides and
        # no value are three separate counts for every product line.
        "by_line": coverage_by_line(by_game, at_100, catalogue),
        "missing_by_reason": missing_reasons,
        "pricing_scope": "GLOBAL_REFERENCE_LIBRARY",
        "valuation_currency": "GBP",
        "note": (
            "Guides are estimates; missing, stale, US-only and unmapped sources "
            "are not current exact GBP market values. Accounts share the same references."
        ),
    }


async def record_coverage(pool,actor):
    from .catalogue_maintenance import receipt
    async with user_connection(pool,actor,str(uuid4())) as connection:
        # This private once-daily full-catalogue aggregation can exceed the
        # normal 15-second web/API query timeout on a cold 73k-row scan.
        # SET LOCAL is transaction-scoped (user_connection opens one), so this
        # bounded 45-second budget cannot leak to ordinary user requests.
        await connection.execute("select set_config('statement_timeout','45000',true)")
        rows=await connection.fetch(COVERAGE_SQL,timeout=50)
        canonical=await connection.fetchval('select count(*) from tcg.catalogue_products')
        context=await read_catalogue_context(connection, rows)
    items=[dict(row,oldest_check=row['oldest_check'].isoformat() if row['oldest_check'] else None) for row in rows]
    report={'scope':'SQL_REFERENCE_CARDS_AND_SEALED_PRODUCTS',**context,'items':items,
            'total':sum(row['products'] for row in items),'canonical_products':canonical,
            'store_price_updates':0, 'summary': coverage_summary(items, context['catalogue'])}
    await receipt(pool,actor,'CATALOGUE_COVERAGE','COMPLETE',report)
    return report

