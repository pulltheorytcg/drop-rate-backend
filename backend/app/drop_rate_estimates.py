"""Drop Rate estimate: our own modelled price for a library printing with no observed price.

Owner (19 Dec 2026): "Where's our pricing engine? ... every item should show a Drop Rate price."
This is the second tier under the observed price. It is deterministic arithmetic on rows we
already hold; no AI, no provider call.

Tier A, observed (unchanged, not computed here): eBay UK asking from 3+ sellers, else an eligible
Cardmarket quote under 7 days old (``market_price.py``, counted as in ``library_coverage.py``).

Tier B, Drop Rate estimate (this module), only for a printing with no Tier A price. Methods were
chosen by the 19 Dec 2026 backtest (``docs/DROP_RATE_ESTIMATE_ENGINE_V1_20261219.md``):

1. OWN_GUIDE: the printing's OWN Cardmarket evidence that the one-price rule does not accept.
   * EXACT_ID_CATALOGUE: the catalogue Cardmarket price matched by CardTrader's Cardmarket ID
     (English Pokemon). Backtest against accepted prices of the same printing, n=10,797:
     within 20% / 50%: under GBP 1 90% / 97%, GBP 1-10 87% / 92%, GBP 10-50 75% / 81%.
   * NAME_MATCH_CATALOGUE: the same table matched by a unique name (n=686: 73-81% / 80-92%).
   * LANGUAGE_POOLED_GUIDE: the printing's own Cardmarket product whose price pools languages
     (base printings only). No accepted price exists to test it against; it is shown only under
     GBP 10, at LOW confidence, and only when it does not disagree with its set-and-rarity peers.
   * STALE_OBSERVED: the printing's own accepted Cardmarket quote, 7 to 30 days old (measured
     drift of a Cardmarket trend over 6 to 17 days: 73% to 98% stay within 20%).
2. COHORT_MEDIAN: the median accepted price of the other printings of the same set, rarity and
   language (5+ peers, P75/P25 at most 2), only when that median is under GBP 1. Backtest
   (leave one out over 28,900 accepted prices): within 50p or 50%: 95-100%. At GBP 1 and above the
   same method is right within 50% only 34-66% of the time, so it is NOT used there.

Not shipped because they backtest badly or cannot be built: cross-language ratio (within 50%
only 28-40% at GBP 1+), asking low-quantile (no asks under 3 sellers are stored; asks run 1.4x
to 31x Cardmarket), any estimate at or above GBP 50 (left blank), parallels and variant quotes
(another printing's price), US sources, and our own earlier model output as a peer.

An estimate is never an observed price: it lives in its own table
(``tcg.drop_rate_price_estimates``), carries method, inputs, band, sample size and date, is
returned as ``drop_rate_estimate`` (``is_estimate: true``) beside an empty observed value, and is
never read by store prices, listings, settlements or payouts.

Switches (both default off): ``TCG_DROP_RATE_ESTIMATES_ENABLED`` computes daily;
``TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED`` adds the field to catalogue browse rows (here) and to
the scan result, collection and inventory rows (``drop_rate_estimate_display.py``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from uuid import UUID, uuid4

log = logging.getLogger(__name__)

MODEL_VERSION = "drop-rate-estimate-v1"
COMPUTE_SETTING = "TCG_DROP_RATE_ESTIMATES_ENABLED"
DISPLAY_SETTING = "TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED"
# 19 Dec 2026: stale own evidence follows its group's measured movement (price_history_reader.py).
TREND_SETTING = "TCG_DROP_RATE_ESTIMATES_TREND_ENABLED"
TREND_MIN_RATIO, TREND_MAX_RATIO = 0.5, 2.0   # a group moving more than this is not trusted

OBSERVED_MAX_AGE = timedelta(days=7)      # Tier A Cardmarket window (market_price.QUOTE_MAX_AGE)
EVIDENCE_MAX_AGE = timedelta(days=30)     # older own evidence is not used at all
ESTIMATE_LIFE = timedelta(days=2)         # a missed daily run hides estimates, never shows old ones
HIGH_VALUE_BLANK_MINOR = 5000             # GBP 50 and above: always blank
LOW_CONFIDENCE_CAP_MINOR = 1000           # GBP 10: untested or weaker evidence is blank above it
COHORT_CAP_MINOR = 100                    # GBP 1: the cohort median is not used at or above it
COHORT_MIN_PEERS = 5
COHORT_MAX_DISPERSION = 2.0               # P75 / P25 of the peers
COHORT_TIGHT_DISPERSION = 1.5
CONFLICT_RATIO = 3.0                      # own guide vs cohort median
CONFLICT_FLOOR_MINOR = 50

OWN_GUIDE = "OWN_GUIDE"
COHORT_MEDIAN = "COHORT_MEDIAN"
POOLED_ROLES = frozenset({"MIXED_LANGUAGE_REFERENCE", "MIXED_NON_ENGLISH_REFERENCE"})
CARDMARKET_SOURCES = frozenset({"TCGDEX_CARDMARKET", "CARDMARKET_BULK_SINGLES"})
EXACT_ID_BASIS = "CARDTRADER_EXPLICIT_NUMBER_AND_SINGLETON_CARDMARKET_ID"
# (evidence class) -> (blank at or above, band factor, confidence under GBP 10, confidence above)
GUIDE_CLASSES = {
    "EXACT_ID_CATALOGUE": (HIGH_VALUE_BLANK_MINOR, 1.2, "MEDIUM", "LOW"),
    "STALE_OBSERVED": (HIGH_VALUE_BLANK_MINOR, 1.5, "LOW", "LOW"),
    "NAME_MATCH_CATALOGUE": (LOW_CONFIDENCE_CAP_MINOR, 1.5, "LOW", "LOW"),
    "LANGUAGE_POOLED_GUIDE": (LOW_CONFIDENCE_CAP_MINOR, 1.5, "LOW", "LOW"),
}
_PARALLEL = re.compile(r"_(PR\d*|p\d+)(\.|$)")
_NO_RARITY = {"", "unknown", "none", "n/a", "-"}

SYSTEMS_SQL = "select distinct system_code from tcg.reference_cards order by 1"

# One line at a time ($1 = system code), read only. m: the detail quote row; b: the catalogue
# Cardmarket row; e: a live eBay asking price from 3+ sellers (as library_coverage.CARDS_SQL).
EVIDENCE_SQL = """
select r.provider, r.system_code, r.language, r.provider_id, r.set_id, r.rarity,
       m.market_value_minor as m_value, m.pricing_updated_at as m_at,
       m.quotes->0->>'source' as m_source, m.quotes->0->>'valuation_role' as m_role,
       (m.provider_id is not null and exists (select 1 from jsonb_array_elements(m.quotes) q
          where coalesce(q->>'physical_valuation_eligible', 'true') <> 'false'
            and coalesce((q->>'price_gbp_minor')::int, 0) > 0)) as m_eligible,
       b.market_value_minor as b_value, b.pricing_updated_at as b_at,
       b.quotes->0->>'source' as b_source, b.quotes->0->>'match_basis' as b_basis,
       exists (select 1 from tcg.reference_asking_prices a
                where (a.provider, a.system_code, a.language, a.provider_id)
                    = (r.provider, r.system_code, r.language, r.provider_id)
                  and a.currency = 'GBP' and a.seller_count >= 3 and a.listing_count >= 3
                  and a.expires_at > now() and a.observed_at > now() - interval '3 days') as ebay
  from tcg.reference_cards r
  left join tcg.reference_market_prices m using (provider, system_code, language, provider_id)
  left join tcg.reference_catalogue_prices b using (provider, system_code, language, provider_id)
 where r.system_code = $1
"""

UPSERT_SQL = """
insert into tcg.drop_rate_price_estimates(provider, system_code, language, provider_id, run_id,
       estimate_minor, low_minor, high_minor, method, evidence_class, confidence, sample_size,
       inputs, evidence_at, computed_at, expires_at, model_version)
select x.provider, x.system_code, x.language, x.provider_id, $2::uuid,
       x.estimate_minor, x.low_minor, x.high_minor, x.method, x.evidence_class, x.confidence,
       x.sample_size, x.inputs, x.evidence_at, $3::timestamptz, $4::timestamptz, $5
  from jsonb_to_recordset($1::jsonb) as x(provider text, system_code text, language text,
       provider_id text, estimate_minor bigint, low_minor bigint, high_minor bigint, method text,
       evidence_class text, confidence text, sample_size int, inputs jsonb, evidence_at timestamptz)
on conflict (provider, system_code, language, provider_id) do update set
       run_id = excluded.run_id, estimate_minor = excluded.estimate_minor,
       low_minor = excluded.low_minor, high_minor = excluded.high_minor, method = excluded.method,
       evidence_class = excluded.evidence_class, confidence = excluded.confidence,
       sample_size = excluded.sample_size, inputs = excluded.inputs,
       evidence_at = excluded.evidence_at, computed_at = excluded.computed_at,
       expires_at = excluded.expires_at, model_version = excluded.model_version
"""
# A printing that no longer qualifies (it gained an observed price, or its evidence went) loses
# its estimate in the same transaction. Only this line's rows, only rows this run did not write.
CLEAR_SQL = "delete from tcg.drop_rate_price_estimates where system_code = $1 and run_id <> $2::uuid"
RUN_SQL = """insert into tcg.drop_rate_estimate_runs(id, actor_user_id, started_at, finished_at, status, report)
values ($1::uuid, $2, $3, now(), $4, $5::jsonb)"""
LATEST_SQL = "select id, started_at, status, report from tcg.drop_rate_estimate_runs order by started_at desc limit 1"
TABLE_SQL = "select to_regclass('tcg.drop_rate_price_estimates') is not null"
READ_SQL = """
select provider, system_code, language, provider_id, estimate_minor, low_minor, high_minor,
       method, evidence_class, confidence, sample_size, evidence_at, computed_at, model_version
  from tcg.drop_rate_price_estimates
 where expires_at > $2 and (provider, system_code, language, provider_id) in (
       select x->>'provider', x->>'system_code', x->>'language', x->>'provider_id'
         from jsonb_array_elements($1::jsonb) x)
"""


_ON = {"1", "true", "yes", "on"}


def compute_enabled() -> bool:
    return os.getenv(COMPUTE_SETTING, "false").strip().lower() in _ON


def display_enabled() -> bool:
    return os.getenv(DISPLAY_SETTING, "false").strip().lower() in _ON


def trend_enabled() -> bool:
    return os.getenv(TREND_SETTING, "false").strip().lower() in _ON


def _amount(value: Any) -> int | None:
    """A positive whole number of pence, or None. Booleans, floats and text are not amounts."""
    return value if type(value) is int and 0 < value < 1_000_000_000 else None


def _when(value: Any) -> datetime | None:
    return value if isinstance(value, datetime) and value.tzinfo is not None else None


def is_parallel(provider_id: Any) -> bool:
    return bool(_PARALLEL.search(str(provider_id or "")))


def quantile(ordered: list[int], q: float) -> float:
    """Linear interpolation on a sorted list (PostgreSQL percentile_cont)."""
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def observed(row: dict, now: datetime) -> bool:
    """Tier A at library level: eBay from 3+ sellers, or an eligible Cardmarket quote under 7 days."""
    if row.get("ebay") is True:
        return True
    at = _when(row.get("m_at"))
    return bool(row.get("m_eligible") is True and _amount(row.get("m_value"))
                and at is not None and now - OBSERVED_MAX_AGE < at <= now)


def cohort_key(row: dict) -> tuple | None:
    rarity = " ".join(str(row.get("rarity") or "").split())
    if rarity.casefold() in _NO_RARITY or not row.get("set_id"):
        return None
    return (row["provider"], row["system_code"], row["language"], row["set_id"], rarity,
            is_parallel(row["provider_id"]))


def is_peer(row: dict, now: datetime) -> bool:
    """A peer is an accepted, current Cardmarket price. Never an estimate, an ask or a US price."""
    at = _when(row.get("m_at"))
    return bool(row.get("m_eligible") is True and _amount(row.get("m_value"))
                and row.get("m_source") in CARDMARKET_SOURCES
                and at is not None and now - OBSERVED_MAX_AGE < at <= now)


def cohort_stats(values: list[int]) -> dict | None:
    """Median and quartiles of the peers, or None when there are too few."""
    if len(values) < COHORT_MIN_PEERS:
        return None
    ordered = sorted(values)
    p25, median, p75 = (quantile(ordered, q) for q in (0.25, 0.5, 0.75))
    return {"peers": len(ordered), "median": median, "p25": p25, "p75": p75,
            "dispersion": round(p75 / p25, 3)}


def own_guide(row: dict, now: datetime) -> tuple[str, int, datetime] | None:
    """The printing's own unaccepted Cardmarket evidence: (class, pence, dated), best first."""
    b_value, b_at = _amount(row.get("b_value")), _when(row.get("b_at"))
    m_value, m_at = _amount(row.get("m_value")), _when(row.get("m_at"))
    in_date = lambda at: at is not None and now - EVIDENCE_MAX_AGE < at <= now
    if b_value and in_date(b_at) and row.get("b_source") == "CARDMARKET_CATALOGUE":
        return ("EXACT_ID_CATALOGUE" if row.get("b_basis") == EXACT_ID_BASIS else "NAME_MATCH_CATALOGUE",
                b_value, b_at)
    if not m_value or not in_date(m_at) or row.get("m_source") not in CARDMARKET_SOURCES:
        return None
    if row.get("m_eligible") is True:
        return ("STALE_OBSERVED", m_value, m_at) if now - m_at >= OBSERVED_MAX_AGE else None
    if row.get("m_role") in POOLED_ROLES and not is_parallel(row.get("provider_id")):
        return ("LANGUAGE_POOLED_GUIDE", m_value, m_at)
    return None      # a variant's or an unverified parallel's quote is another printing's price


def _identity(row: dict) -> dict:
    return {key: row[key] for key in ("provider", "system_code", "language", "provider_id")}


def apply_trend(made: dict, move: dict | None) -> tuple[dict | None, str | None]:
    """A STALE_OBSERVED estimate moved by its group's measured movement over the same days.

    The value becomes source value x group ratio; the band keeps the unadjusted band and is widened
    to cover the adjusted value (never narrowed). Every cap still applies: at GBP 50 or more it is
    blank. No movement, or a movement outside 0.5x to 2x: the estimate is left as it was.
    """
    if move is None:
        return made, None
    ratio = move.get("ratio")
    if not isinstance(ratio, (int, float)) or not TREND_MIN_RATIO <= ratio <= TREND_MAX_RATIO:
        return dict(made, inputs=dict(made["inputs"], trend={"used": False, "reason": "RATIO_OUT_OF_RANGE",
                                                              "ratio": ratio, "sample": move.get("sample")})), None
    source = made["estimate_minor"]
    adjusted = max(1, int(round(source * ratio)))
    if adjusted >= HIGH_VALUE_BLANK_MINOR:
        return None, "HIGH_VALUE_LEFT_BLANK"
    _, factor, cheap_confidence, dear_confidence = GUIDE_CLASSES[made["evidence_class"]]
    factor = max(factor, 1.5)
    return dict(made, estimate_minor=adjusted,
                low_minor=max(1, min(made["low_minor"], int(adjusted / factor))),
                high_minor=max(made["high_minor"], adjusted, int(round(adjusted * factor))),
                confidence=cheap_confidence if adjusted < LOW_CONFIDENCE_CAP_MINOR else dear_confidence,
                inputs=dict(made["inputs"], trend={"used": True, "ratio": ratio, "sample": move.get("sample"),
                                                   "from": move.get("start"), "to": move.get("end"),
                                                   "unadjusted_minor": source})), None


def estimate(row: dict, stats: dict | None, now: datetime, trend=None) -> tuple[dict | None, str]:
    """(estimate, reason) for one printing with no observed price. Blank unless a rule allows it.

    ``trend``, when given (trend switch on), is called as ``trend(row, start_day, end_day)`` and
    returns the group's movement or None; only STALE_OBSERVED estimates use it.
    """
    guide = own_guide(row, now)
    if guide:
        kind, amount, at = guide
        cap, factor, cheap_confidence, dear_confidence = GUIDE_CLASSES[kind]
        if amount >= HIGH_VALUE_BLANK_MINOR:
            return None, "HIGH_VALUE_LEFT_BLANK"
        if amount >= cap:
            return None, "ABOVE_CONFIDENCE_CAP"
        if kind == "LANGUAGE_POOLED_GUIDE" and stats:
            high, low = max(amount, stats["median"]), min(amount, stats["median"])
            if high - low > CONFLICT_FLOOR_MINOR and high > CONFLICT_RATIO * low:
                return None, "GUIDE_DISAGREES_WITH_PEERS"
        if now - at > OBSERVED_MAX_AGE:
            factor = max(factor, 1.5)
        if trend is not None and kind == "STALE_OBSERVED":
            made = dict(_identity(row), estimate_minor=amount, low_minor=max(1, int(amount / factor)),
                        high_minor=max(amount, int(round(amount * factor))), method=OWN_GUIDE,
                        evidence_class=kind, confidence=cheap_confidence if amount < LOW_CONFIDENCE_CAP_MINOR
                        else dear_confidence, sample_size=1, evidence_at=at.isoformat(),
                        inputs={"source": row.get("m_source"), "match_basis": None,
                                "valuation_role": row.get("m_role"), "source_value_minor": amount,
                                "age_days": (now - at).days,
                                "peer_median_minor": round(stats["median"]) if stats else None})
            made, blank = apply_trend(made, trend(row, at.date(), now.date()))
            return (made, kind) if made else (None, blank)
        return dict(_identity(row), estimate_minor=amount, low_minor=max(1, int(amount / factor)),
                    high_minor=max(amount, int(round(amount * factor))), method=OWN_GUIDE,
                    evidence_class=kind,
                    confidence=cheap_confidence if amount < LOW_CONFIDENCE_CAP_MINOR else dear_confidence,
                    sample_size=1, evidence_at=at.isoformat(),
                    inputs={"source": row.get("b_source") if "CATALOGUE" in kind else row.get("m_source"),
                            "match_basis": row.get("b_basis") if "CATALOGUE" in kind else None,
                            "valuation_role": None if "CATALOGUE" in kind else row.get("m_role"),
                            "source_value_minor": amount, "age_days": (now - at).days,
                            "peer_median_minor": round(stats["median"]) if stats else None}), kind
    if cohort_key(row) is None:
        return None, "NO_EVIDENCE"
    if stats is None:
        return None, "TOO_FEW_PEERS"
    if stats["dispersion"] > COHORT_MAX_DISPERSION:
        return None, "PEERS_TOO_SPREAD"
    if stats["median"] >= COHORT_CAP_MINOR:
        return None, "COHORT_NOT_USED_AT_ONE_POUND_OR_MORE"
    amount = max(1, int(round(stats["median"])))
    return dict(_identity(row), estimate_minor=amount, low_minor=max(1, int(stats["p25"])),
                high_minor=max(amount, int(round(stats["p75"]))), method=COHORT_MEDIAN,
                evidence_class="SET_RARITY_PEERS",
                confidence="MEDIUM" if stats["dispersion"] <= COHORT_TIGHT_DISPERSION else "LOW",
                sample_size=stats["peers"], evidence_at=stats["newest"].isoformat(),
                inputs={"set_id": row["set_id"], "rarity": row.get("rarity"),
                        "parallel": is_parallel(row["provider_id"]), "peers": stats["peers"],
                        "p25_minor": round(stats["p25"]), "median_minor": round(stats["median"]),
                        "p75_minor": round(stats["p75"]), "dispersion": stats["dispersion"]}), COHORT_MEDIAN


def _valid(row: Any) -> bool:
    return (isinstance(row, dict) and all(isinstance(row.get(k), str) and row.get(k)
            for k in ("provider", "system_code", "language", "provider_id")))


def estimate_line(rows: Iterable[dict], *, now: datetime, trend=None) -> dict:
    """Every estimate for one line. Pure: same rows and clock (and trend), same result."""
    rows = [row for row in rows if _valid(row)]
    peers: dict[tuple, list[tuple[int, datetime]]] = defaultdict(list)
    for row in rows:
        key = cohort_key(row)
        if key and is_peer(row, now):
            peers[key].append((row["m_value"], row["m_at"]))
    stats = {}
    for key, found in peers.items():
        made = cohort_stats([value for value, _ in found])
        if made:
            stats[key] = dict(made, newest=max(at for _, at in found))
    estimates, reasons, seen = [], Counter(), set()
    for row in rows:
        identity = tuple(_identity(row).values())
        if identity in seen:      # a duplicated printing row is never estimated twice
            reasons["DUPLICATE_ROW"] += 1
            continue
        seen.add(identity)
        if observed(row, now):
            reasons["OBSERVED"] += 1
            continue
        made, reason = (estimate(row, stats.get(cohort_key(row)), now) if trend is None
                        else estimate(row, stats.get(cohort_key(row)), now, trend))
        reasons[reason] += 1
        if made:
            estimates.append(made)
    return {"printings": len(seen), "observed": reasons["OBSERVED"], "estimated": len(estimates),
            "blank": len(seen) - reasons["OBSERVED"] - len(estimates),
            "reasons": dict(sorted(reasons.items())), "estimates": estimates}


def line_trend(rows: Iterable[dict], series: dict):
    """The ``trend`` callable for one line: a printing's set-and-rarity group (``cohort_key``) and
    its measured movement, from the line's ``REFERENCE_MARKET_VALUE`` series, leaving the printing
    itself out. Pure."""
    from .price_history_reader import library_key, movement
    groups: dict[tuple, dict] = defaultdict(dict)
    for row in rows:
        if not _valid(row):
            continue
        key = cohort_key(row)
        item = library_key("CARD", row["provider"], row["language"], row["provider_id"])
        if key and item and item in series:
            groups[key][item] = series[item]

    def trend(row, start, end):
        key = cohort_key(row)
        if key is None:
            return None
        return movement(groups.get(key, {}), start, end,
                        exclude=library_key("CARD", row["provider"], row["language"], row["provider_id"]))
    return trend


async def _load_trend(pool, actor: UUID, system: str, rows: list, now: datetime, run_id):
    """The line's trend, or (None, reason). A missing table or a failed read never fails the line."""
    from .access_control import require_platform_admin
    from .db import user_connection
    from .price_history_reader import TABLES_SQL, TREND_TOLERANCE_DAYS, load_line_series
    try:
        async with user_connection(pool, actor, f"drop-rate-estimates-trend:{run_id}:{system}",
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            if not await connection.fetchval(TABLES_SQL):
                return None, "PRICE_HISTORY_MIGRATION_MISSING"
            since = (now - EVIDENCE_MAX_AGE - timedelta(days=TREND_TOLERANCE_DAYS)).date()
            series = await load_line_series(connection, system, since)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("DROP_RATE_ESTIMATES_TREND_FAILED system=%s type=%s", system, type(exc).__name__)
        return None, type(exc).__name__
    return line_trend(rows, series), None


def _band(minor: float) -> str:
    return ("under_1" if minor < 100 else "1_to_10" if minor < 1000 else
            "10_to_50" if minor < 5000 else "50_plus")


def _score(pairs: list[tuple[float, int]]) -> dict:
    """Accuracy of (predicted, true) pairs: median absolute percentage error and hit shares."""
    if not pairs:
        return {"n": 0}
    errors = sorted(abs(p - t) / t for p, t in pairs)
    share = lambda test: round(sum(1 for p, t in pairs if test(p, t)) / len(pairs), 3)
    return {"n": len(pairs), "median_abs_pct_error": round(quantile(errors, 0.5), 3),
            "within_20pct": share(lambda p, t: abs(p - t) / t <= 0.2),
            "within_50pct": share(lambda p, t: abs(p - t) / t <= 0.5),
            "within_50p_or_50pct": share(lambda p, t: abs(p - t) <= 50 or abs(p - t) / t <= 0.5),
            "true_price_over_double": share(lambda p, t: t >= 2 * p and t - p >= 300)}


def backtest_line(rows: Iterable[dict], *, now: datetime) -> dict:
    """Hide each accepted Cardmarket price, predict it, and score. Pure; writes nothing.

    COHORT_MEDIAN: leave one out, with the shipped guards, by predicted price band (and the same
    without the GBP 1 cap, to keep showing why the cap is there). OWN_GUIDE catalogue classes:
    the catalogue price against the same printing's accepted price.
    """
    rows = [row for row in rows if _valid(row)]
    groups: dict[tuple, list[int]] = defaultdict(list)
    for row in rows:
        key = cohort_key(row)
        if key and is_peer(row, now):
            groups[key].append(row["m_value"])
    shipped: dict[str, list] = defaultdict(list)
    uncapped: dict[str, list] = defaultdict(list)
    for values in groups.values():
        ordered = sorted(values)
        for index, truth in enumerate(ordered):
            stats = cohort_stats(ordered[:index] + ordered[index + 1:])
            if not stats or stats["dispersion"] > COHORT_MAX_DISPERSION:
                continue
            uncapped[_band(stats["median"])].append((stats["median"], truth))
            if stats["median"] < COHORT_CAP_MINOR:
                shipped["under_1"].append((max(1, round(stats["median"])), truth))
    guides: dict[str, list] = defaultdict(list)
    for row in rows:
        guide = own_guide(dict(row, m_value=None), now)      # the catalogue row alone
        if guide and is_peer(row, now) and guide[1] < GUIDE_CLASSES[guide[0]][0]:
            guides[f"{guide[0]}:{_band(guide[1])}"].append((guide[1], row["m_value"]))
    return {"cohort_median_shipped": {k: _score(v) for k, v in sorted(shipped.items())},
            "cohort_median_without_cap": {k: _score(v) for k, v in sorted(uncapped.items())},
            "own_guide": {k: _score(v) for k, v in sorted(guides.items())}}


def due(latest, now: datetime) -> bool:
    """Once a UTC day, after 05:00 (the 04:00 UK price jobs have run); a failed run retries hourly."""
    if now.hour < 5:
        return False
    if latest is None:
        return True
    if latest["status"] == "COMPLETE":
        return latest["started_at"] < now.replace(hour=0, minute=0, second=0, microsecond=0)
    return latest["started_at"] < now - timedelta(hours=1)


async def recompute(pool, actor: UUID, *, now: datetime | None = None, apply: bool = True) -> dict:
    """Recompute every line and store the result with one receipt. ``apply=False`` writes nothing.

    One line fails: its stored estimates are left alone and lapse after two days; the other lines
    still complete and the receipt says PARTIAL. The table is missing: nothing is computed.
    """
    from .access_control import require_platform_admin
    from .db import user_connection
    now = now or datetime.now(timezone.utc)
    run_id, started = uuid4(), datetime.now(timezone.utc)
    lines, failed = {}, []
    async with user_connection(pool, actor, f"drop-rate-estimates-check:{run_id}",
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if not await connection.fetchval(TABLE_SQL):
            log.error("DROP_RATE_ESTIMATES_MIGRATION_MISSING")
            return {"status": "MIGRATION_MISSING", "lines": {}}
        systems = [r["system_code"] for r in await connection.fetch(SYSTEMS_SQL)]
    for system in systems:
        try:
            async with user_connection(pool, actor, f"drop-rate-estimates-read:{run_id}:{system}",
                                       readonly_snapshot=True) as connection:
                await require_platform_admin(connection)
                rows = [dict(r) for r in await connection.fetch(EVIDENCE_SQL, system)]
            if trend_enabled():
                trend, unavailable = await _load_trend(pool, actor, system, rows, now, run_id)
                result = estimate_line(rows, now=now, trend=trend)
                result["trend"] = {"unavailable": unavailable, "adjusted": sum(
                    1 for e in result["estimates"] if (e["inputs"].get("trend") or {}).get("used"))}
            else:
                result = estimate_line(rows, now=now)
            estimates = result.pop("estimates")
            result["backtest"] = backtest_line(rows, now=now)
            result["by_method"] = dict(Counter(e["evidence_class"] for e in estimates))
            if apply:
                async with user_connection(pool, actor, f"drop-rate-estimates-write:{run_id}:{system}") as connection:
                    await require_platform_admin(connection)
                    async with connection.transaction():
                        for start in range(0, len(estimates), 2000):
                            await connection.execute(UPSERT_SQL, json.dumps(estimates[start:start + 2000]),
                                                     str(run_id), now, now + ESTIMATE_LIFE, MODEL_VERSION)
                        await connection.execute(CLEAR_SQL, system, str(run_id))
            lines[system] = result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("DROP_RATE_ESTIMATES_LINE_FAILED system=%s type=%s", system, type(exc).__name__)
            failed.append({"system_code": system, "reason": type(exc).__name__})
    status = "COMPLETE" if not failed else "PARTIAL" if lines else "FAILED"
    report = {"model_version": MODEL_VERSION, "applied": apply, "lines": lines, "failed": failed,
              "measured_at": now.isoformat(),
              "seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 2)}
    if apply:
        async with user_connection(pool, actor, f"drop-rate-estimates-receipt:{run_id}") as connection:
            await require_platform_admin(connection)
            await connection.execute(RUN_SQL, str(run_id), actor, started, status, json.dumps(report, default=str))
    log.warning("DROP_RATE_ESTIMATES status=%s lines=%s failed=%s", status, len(lines), len(failed))
    return {"id": str(run_id), "status": status, "report": report}


async def scheduled_pass(pool, actor: UUID, *, now: datetime | None = None):
    """From the daily catalogue pass. Off unless enabled; never raises into the pass."""
    if not compute_enabled():
        return None
    from .access_control import require_platform_admin
    from .db import user_connection
    now = now or datetime.now(timezone.utc)
    try:
        async with user_connection(pool, actor, f"drop-rate-estimates-due:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            if not await connection.fetchval(TABLE_SQL):
                log.error("DROP_RATE_ESTIMATES_MIGRATION_MISSING")
                return None
            latest = await connection.fetchrow(LATEST_SQL)
        return await recompute(pool, actor, now=now) if due(latest, now) else None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("DROP_RATE_ESTIMATES_PASS_FAILED type=%s", type(exc).__name__)
        return None


LABELS = {"EXACT_ID_CATALOGUE": "Drop Rate estimate · from this card's Cardmarket guide",
          "NAME_MATCH_CATALOGUE": "Drop Rate estimate · from a Cardmarket guide matched by name",
          "LANGUAGE_POOLED_GUIDE": "Drop Rate estimate · from a Cardmarket guide that mixes languages",
          "STALE_OBSERVED": "Drop Rate estimate · from this card's last Cardmarket price",
          "SET_RARITY_PEERS": "Drop Rate estimate · from cards of the same set and rarity"}


def payload(record: dict) -> dict | None:
    """The API object for one stored estimate. Anything malformed or over the cap is not shown."""
    amount, low, high = (_amount(record.get(k)) for k in ("estimate_minor", "low_minor", "high_minor"))
    label = LABELS.get(record.get("evidence_class"))
    if (not amount or not low or not high or not low <= amount <= high or amount >= HIGH_VALUE_BLANK_MINOR
            or not label or record.get("method") not in (OWN_GUIDE, COHORT_MEDIAN)
            or record.get("confidence") not in ("MEDIUM", "LOW")):
        return None
    stamp = lambda v: v.isoformat() if isinstance(v, datetime) else v
    return {"is_estimate": True, "price_kind": "DROP_RATE_ESTIMATE", "label": label,
            "estimate_minor": amount, "low_minor": low, "high_minor": high, "currency": "GBP",
            "method": record["method"], "evidence_class": record["evidence_class"],
            "confidence": record["confidence"], "sample_size": record.get("sample_size"),
            "evidence_at": stamp(record.get("evidence_at")), "computed_at": stamp(record.get("computed_at")),
            "model_version": record.get("model_version"),
            "use": "DISPLAY_ONLY_NOT_A_MARKET_PRICE"}


async def add_drop_rate_estimates(connection, rows, *, now: datetime | None = None):
    """Catalogue browse rows: add ``drop_rate_estimate`` to raw library cards with no value.

    The row's own value fields are never touched, so sorting, totals and everything that reads
    ``market_value_minor`` stay exactly as they were. Off, or anything going wrong: rows unchanged.
    """
    if not display_enabled():
        return rows
    items = [dict(row) for row in rows]
    pending = [row for row in items if row.get("source_kind") == "REFERENCE"
               and row.get("product_type", "CARD") == "CARD" and row.get("market_value_minor") is None
               and not row.get("grading_company") and not row.get("grade") and not row.get("seal_status")
               and _valid(row)]
    if not pending:
        return rows
    now = now or datetime.now(timezone.utc)
    try:
        async with connection.transaction():      # a missing table must not poison the page's transaction
            found = await connection.fetch(READ_SQL, json.dumps([_identity(row) for row in pending]), now)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("DROP_RATE_ESTIMATES_READ_FAILED type=%s", type(exc).__name__)
        return rows
    stored = {tuple(_identity(dict(r)).values()): dict(r) for r in found}
    for row in pending:
        shown = payload(stored.get(tuple(_identity(row).values()), {}))
        if shown:
            row["drop_rate_estimate"] = shown
    return items
