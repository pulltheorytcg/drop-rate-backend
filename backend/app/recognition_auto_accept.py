"""Strict scan auto-accept (owner phone test 4 Dec 2026, part C).

Owner: "we need to be able to auto confirm cards for them, this depends on our
recognition system". Every scan ends NEEDS_REVIEW by rule; this module decides,
from our own engine's evidence only, whether one scan is so certain that the
seller need not tap. It is OFF (``TCG_RECOGNITION_AUTO_ACCEPT_ENABLED``) until
the owner has read the founder replay report below.

A scan is auto-accepted only when ALL hold (``assess``):

* our own engine's first candidate is a catalogue printing (never CardSight's
  answer; a CardSight suggestion that differs from it blocks);
* that candidate's card number matches and was read from the card at high
  confidence, with no OCR conflict;
* the name agrees, read at high confidence;
* the language agrees, read at high confidence;
* exactly one printing fits, or the picture comparison separates the tied
  printings clearly (``CLAUDE.md`` section 9: a parallel, promo or language is
  never substituted for another);
* image quality is not POOR and no other risk flag is raised;
* the card's known value is under the ceiling (above it, or unknown, ask).

An auto-accepted answer is recorded with ``label_provenance`` OUR_AUTO_ACCEPT,
which ``recognition_label_policy`` keeps out of training, evaluation and the
accuracy reports: we never measure ourselves on our own answers. A seller who
later changes it writes a normal, superseding answer.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from dataclasses import asdict, dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .recognition_games import collector_key
from .recognition_label_policy import training_label_sql
from .settings import get_settings

AUTO_ACCEPT = "OUR_AUTO_ACCEPT"
# Flags meaning "more than one printing could fit". Never auto-accepted
# (CLAUDE.md section 9): the seller chooses, in one tap.
TIE_FLAGS = frozenset({"AMBIGUOUS_PRINTING", "PROVIDER_PRINTING_AMBIGUITY",
                       "STORAGE_REFERENCE_AMBIGUOUS_PRINTING"})
ACCEPTABLE_STATUSES = frozenset({"EXACT_CANDIDATE", "NEEDS_REVIEW"})
# Flags the engine raises by design, not doubts about this photo or match:
# the best suggestion is a card-library printing not yet in our catalogue
# (Add links it, as for a seller's own tap), or such a printing competes
# (a real rival printing is still caught by the same-number check below).
STRUCTURAL_FLAGS = frozenset({"UNMAPPED_PROVIDER_CANDIDATE", "UNMAPPED_PROVIDER_CHALLENGER"})
CHEAP_RARITIES = frozenset({"c", "uc", "common", "uncommon"})
SPECIAL_PRINTING_ID = re.compile(r"_(?:p|r)[0-9]+$", re.I)
SPECIAL_PRINTING_WORDS = re.compile(r"parallel|alternate|alt[ .-]?art|manga|special|reprint", re.I)


@dataclass(frozen=True, slots=True)
class Thresholds:
    max_value_minor: int = 2_000
    min_number_confidence: float = 0.80
    min_name_confidence: float = 0.95
    min_language_confidence: float = 0.95
    min_visual: float = 0.90
    min_visual_gap: float = 0.08


def thresholds_from(settings: Any) -> Thresholds:
    return Thresholds(
        max_value_minor=int(settings.recognition_auto_accept_max_value_minor),
        min_number_confidence=settings.recognition_auto_accept_min_number_confidence_bps / 10_000,
        min_name_confidence=settings.recognition_auto_accept_min_name_confidence_bps / 10_000,
        min_language_confidence=settings.recognition_auto_accept_min_language_confidence_bps / 10_000,
        min_visual=settings.recognition_auto_accept_min_visual_bps / 10_000,
        min_visual_gap=settings.recognition_auto_accept_min_visual_gap_bps / 10_000,
    )


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return {}
    return value if value is not None else {}


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _value_of(candidate: dict[str, Any]) -> int | None:
    """The highest value we know for this printing (a guide, or the catalogue's max)."""
    known = []
    for amount in (candidate.get("market_value_minor"),
                   (_json(candidate.get("shared_price")) or {}).get("market_value_minor"),
                   _json(candidate.get("candidate_snapshot")).get("max_known_value_minor")):
        if isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount > 0:
            known.append(int(amount))
    return max(known) if known else None


def _number_key(value: Any) -> str:
    """The card's own number: the part before any set total ("076/084" -> 76)."""
    return collector_key(str(value or "").split("/", 1)[0])


def _special_printing(candidate: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    """A parallel, reprint, alternate art or other non-base treatment."""
    if SPECIAL_PRINTING_ID.search(str(candidate.get("provider_id") or "")):
        return True
    art = str(snapshot.get("art_treatment") or "").strip().casefold()
    if art and art not in {"base", "standard", "normal"}:
        return True
    text = " ".join(str(snapshot.get(key) or "") for key in ("name", "variant"))
    return bool(SPECIAL_PRINTING_WORDS.search(text))


def library_printing(candidate: dict[str, Any]) -> dict[str, Any] | None:
    """The card-library printing a PROVIDER suggestion names (linked on Add)."""
    if candidate.get("source_kind") != "PROVIDER":
        return None
    fields = {"provider": candidate.get("provider"), "system_code": candidate.get("system_code"),
              "language": candidate.get("provider_language"), "provider_id": candidate.get("provider_id")}
    return fields if all(fields.values()) else None


def assess(*, run: dict[str, Any], candidates: list[dict[str, Any]], thresholds: Thresholds,
           assist: dict[str, Any] | None = None) -> dict[str, Any]:
    """Whether this scan may be accepted without a tap, and every reason it may not.

    Rule chosen from the 4 Dec replay (docs/RECOGNITION_AUTO_ACCEPT.md): on the
    112 labelled scans it accepts 27, all of them the printing the seller kept.
    """
    blockers: list[str] = []
    observation = _json(run.get("ai_observation"))
    if run.get("status") not in ACCEPTABLE_STATUSES:
        blockers.append("SCAN_NOT_ANSWERED")
    if str(observation.get("object_type") or "CARD") != "CARD":
        blockers.append("NOT_A_RAW_CARD")
    viable = sorted((dict(c) for c in candidates if not c.get("hard_rejected")),
                    key=lambda c: _number(c.get("rank")) or 9_999)
    top = viable[0] if viable else None
    if top is None:
        return {"eligible": False, "candidate_id": None, "catalogue_id": None, "library_printing": None,
                "value_minor": None, "blockers": blockers + ["NO_SUGGESTION"]}
    snapshot = _json(top.get("candidate_snapshot"))
    signals = _json(top.get("signals"))
    library = library_printing(top)
    if not (top.get("source_kind") == "CATALOGUE" and top.get("catalogue_id")) and library is None:
        blockers.append("NOT_A_PRINTING")
    if snapshot.get("product_type") not in (None, "CARD"):
        blockers.append("NOT_A_RAW_CARD")
    if assist and str(assist.get("candidate_id") or "") != str(top.get("id") or ""):
        # Only our own engine's answer is ever accepted for the seller.
        blockers.append("OUTSIDE_SUGGESTION_DIFFERS")
    flags = [str(flag) for flag in (_json(run.get("risk_flags")) or [])]
    if "NUMBER_NAME_CONFLICT" in flags:
        # The read name and the read number disagree: a person chooses (4 Dec scan test).
        blockers.append("NUMBER_NAME_CONFLICT")
    if "KOREAN_RECOGNISE_ONLY" in flags:
        # Korean cards are recognised only (owner, 6 Dec 2026): never added, so never accepted.
        blockers.append("KOREAN_RECOGNISE_ONLY")
    if "KOREAN_COLLECTION_ONLY" in flags:
        # 7 Dec 2026: Korean cards may be kept, but the seller adds each one (its Korean twin) by hand.
        blockers.append("KOREAN_COLLECTION_ONLY")
    if "LANGUAGE_CONFLICT" in flags:
        # The printing is in another language than the one read (6 Dec 2026): a person checks.
        blockers.append("LANGUAGE_CONFLICT")
    if "PRINTING_FROM_DESCRIPTION" in flags:
        # The printing was chosen from the reader's description of the art (4 Dec): a person confirms.
        blockers.append("PRINTING_FROM_DESCRIPTION")

    # The number read from the card is this printing's number, read clearly.
    # (On the labelled scans a read at >= 0.80 was right 67 times out of 67.)
    read = _number_key(observation.get("card_number"))
    own = _number_key(snapshot.get("card_number") or snapshot.get("base_card_id"))
    if not (read and read == own
            and _number(observation.get("card_number_confidence")) >= thresholds.min_number_confidence
            and not (signals.get("card_number") or {}).get("ocr_conflict")
            and "OCR_CARD_NUMBER_CONFLICT" not in flags):
        blockers.append("NUMBER_NOT_READ_CLEARLY")
    # The name agrees: the catalogue's name signal, or the library's own identity check.
    name_match = (_number((_json(snapshot.get("identity_matches")) or {}).get("name")) if library
                  else _number((signals.get("name") or {}).get("match")))
    if not (name_match >= 1.0
            and _number(observation.get("name_confidence")) >= thresholds.min_name_confidence):
        blockers.append("NAME_NOT_CERTAIN")
    language = signals.get("language") or {}
    if not (_number(language.get("match")) >= 1.0
            and observation.get("language") not in (None, "", "Unknown")
            and _number(observation.get("language_confidence")) >= thresholds.min_language_confidence):
        blockers.append("LANGUAGE_NOT_CERTAIN")
    if str(observation.get("image_quality") or "").upper() == "POOR":
        blockers.append("POOR_IMAGE_QUALITY")
    if observation.get("counterfeit_concerns"):
        blockers.append("POTENTIAL_COUNTERFEIT")

    # Section 9: a tie is never auto-accepted. A flagged tie always asks; another
    # printing with the same number must be clearly beaten by the pictures.
    visual = signals.get("visual") or {}
    top_visual = _number(visual.get("match")) if visual.get("available") else 0.0
    same_printing_ids = {str(top.get("provider_id") or ""), str((signals.get("provider") or {}).get("provider_id") or "")} - {""}
    rivals = []
    for other in viable[1:]:
        other_snapshot = _json(other.get("candidate_snapshot"))
        if _number_key(other_snapshot.get("card_number") or other_snapshot.get("base_card_id")) != own:
            continue
        if other.get("catalogue_id") and other.get("catalogue_id") == top.get("catalogue_id"):
            continue
        if other.get("source_kind") == "PROVIDER" and str(other.get("provider_id") or "") in same_printing_ids:
            continue  # the same printing, seen through the card library
        rivals.append(other)
    best_rival = max((_number((_json(r.get("signals")).get("visual") or {}).get("match")) for r in rivals), default=0.0)
    if any(flag in TIE_FLAGS for flag in flags) or (rivals and not (
            top_visual >= thresholds.min_visual and top_visual - best_rival >= thresholds.min_visual_gap)):
        blockers.append("PRINTING_TIE")
    # A parallel or other special printing is accepted only when the picture
    # confirms it: the base card can be missing from the suggestions (both
    # wrong accepts on the labelled scans were parallels kept as the base).
    if _special_printing(top, snapshot) and top_visual < thresholds.min_visual:
        blockers.append("SPECIAL_PRINTING_NOT_CONFIRMED")
    for flag in flags:
        if flag not in TIE_FLAGS and flag not in STRUCTURAL_FLAGS and flag not in {"POOR_IMAGE_QUALITY", "OCR_CARD_NUMBER_CONFLICT"}:
            blockers.append("RISK_FLAG:" + flag)

    value = _value_of(top)
    if value is None:
        # An unpriced common or uncommon is not a costly mistake; anything else asks.
        if str(snapshot.get("rarity") or "").strip().casefold() not in CHEAP_RARITIES:
            blockers.append("VALUE_UNKNOWN")
    elif value >= thresholds.max_value_minor:
        blockers.append("OVER_VALUE_CEILING")

    blockers = list(dict.fromkeys(blockers))
    return {"eligible": not blockers, "candidate_id": str(top.get("id")) if top.get("id") else None,
            "catalogue_id": str(top.get("catalogue_id")) if top.get("catalogue_id") else None,
            "library_printing": library, "value_minor": value, "blockers": blockers}


# ------------------------------------------------------------------ readiness
_ready: bool | None = None


async def provenance_accepts_auto(connection) -> bool:
    """Whether migration 20261204190000 (OUR_AUTO_ACCEPT allowed) is applied.

    Code can reach production before its migration: until then nothing is
    auto-accepted (an insert would break the provenance check).
    """
    global _ready
    if _ready:
        return True
    definition = await connection.fetchval(
        """select pg_get_constraintdef(c.oid) from pg_constraint c
           where c.conname='recognition_feedback_label_provenance_check'
             and c.conrelid='tcg.recognition_feedback'::regclass""")
    _ready = bool(definition and AUTO_ACCEPT in definition)
    return _ready


async def payload_decision(connection, *, run: dict[str, Any], candidates: list[dict[str, Any]],
                           assist: dict[str, Any] | None, settings: Any | None = None) -> dict[str, Any]:
    """What the scanner is told. ``apply`` is true only when switched on, ready and eligible."""
    if settings is None:
        try:
            settings = get_settings()
        except RuntimeError:
            settings = None  # no configuration (tests, tools): never switched on
    thresholds = thresholds_from(settings) if settings is not None else Thresholds()
    decision = assess(run=run, candidates=candidates, thresholds=thresholds, assist=assist)
    enabled = bool(getattr(settings, "recognition_auto_accept_enabled", False))
    ready = enabled and await provenance_accepts_auto(connection)
    return {**decision, "enabled": enabled, "apply": bool(enabled and ready and decision["eligible"])}


# ----------------------------------------------------------- founder replay
# Guarded export: reads seller answers only through the label policy
# (training_label_sql), so an auto-accepted or CardSight answer is never the
# truth we measure against.
REPLAY_RUNS_SQL = """
with latest as (
    select distinct on (f.run_id) f.run_id,f.outcome,f.selected_catalogue_id,f.label_provenance
    from tcg.recognition_feedback f
    order by f.run_id,f.created_at desc,f.id desc
), labelled as (
    select l.run_id,l.selected_catalogue_id from latest l
    where l.selected_catalogue_id is not null and {label_filter}
)
select r.id,r.status,r.ai_observation,r.risk_flags,r.created_at,
       lab.selected_catalogue_id as kept_catalogue_id,
       (lab.run_id is not null) as labelled
from tcg.recognition_runs r
left join labelled lab on lab.run_id=r.id
where r.status in ('EXACT_CANDIDATE','NEEDS_REVIEW','NO_MATCH')
  and coalesce(r.ai_observation->>'object_type','CARD')='CARD'
  and (lab.run_id is not null or r.created_at >= $1)
order by r.created_at
limit 2000
"""

REPLAY_CANDIDATES_SQL = """
select c.run_id,c.id,c.rank,c.source_kind,c.catalogue_id,c.provider,c.provider_id,c.provider_language,
       c.system_code,c.hard_rejected,c.signals,c.candidate_snapshot,
       coalesce((select v.market_value_minor from tcg.catalogue_reference_value_v2(
            c.catalogue_id,nullif(c.candidate_snapshot->>'language','')) v),
         (select m.market_value_minor from tcg.reference_market_prices m
           where c.source_kind='PROVIDER' and m.market_value_minor>0
             and m.pricing_updated_at between now()-interval '7 days' and now()
             and (m.provider,m.system_code,m.language,m.provider_id)=
                 (c.provider,c.system_code,c.provider_language,c.provider_id))) as market_value_minor,
       p.name,p.set_name,p.card_number,p.variant,p.language
from tcg.recognition_candidates c
left join tcg.catalogue_products p on p.id=c.catalogue_id
where c.run_id=any($1::uuid[])
order by c.run_id,c.rank
"""

KEPT_SQL = """select p.id,p.name,p.set_name,p.card_number,p.variant,p.language,pr.system_code,
       pr.attributes->>'provider' as provider,pr.attributes->>'provider_id' as provider_id,
       pr.attributes->>'provider_language' as provider_language
from tcg.catalogue_products p left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
where p.id=any($1::uuid[])"""


def kept_is_printing(kept_row: dict[str, Any] | None, printing: dict[str, Any] | None) -> bool:
    """Whether the seller's card was made from exactly this card-library printing."""
    if not kept_row or not printing:
        return False
    return ((kept_row.get("provider"), kept_row.get("system_code"), kept_row.get("provider_language"),
             kept_row.get("provider_id")) == (printing["provider"], printing["system_code"],
                                              printing["language"], printing["provider_id"]))


def _identity(row: dict[str, Any] | None) -> tuple:
    if not row:
        return ()
    return tuple(str(row.get(key) or "").strip().casefold() for key in ("name", "set_name", "card_number", "variant", "language"))


def replay(runs: list[dict[str, Any]], candidates: list[dict[str, Any]], kept: dict[str, dict[str, Any]],
           thresholds: Thresholds) -> dict[str, Any]:
    """Would-have-auto-accepted versus what the seller really kept."""
    by_run: dict[str, list[dict[str, Any]]] = {}
    for row in candidates:
        by_run.setdefault(str(row["run_id"]), []).append(dict(row))
    labelled = {"scans": 0, "would_auto_accept": 0, "correct": 0, "wrong": 0}
    unlabelled = {"scans": 0, "would_auto_accept": 0}
    blockers: dict[str, int] = {}
    wrong_examples = []
    for run in runs:
        decision = assess(run=dict(run), candidates=by_run.get(str(run["id"]), []), thresholds=thresholds)
        for code in decision["blockers"]:
            blockers[code] = blockers.get(code, 0) + 1
        if not run.get("labelled"):
            unlabelled["scans"] += 1
            unlabelled["would_auto_accept"] += int(decision["eligible"])
            continue
        labelled["scans"] += 1
        if not decision["eligible"]:
            continue
        labelled["would_auto_accept"] += 1
        kept_id = str(run["kept_catalogue_id"])
        if decision["catalogue_id"] == kept_id or kept_is_printing(kept.get(kept_id), decision["library_printing"]):
            labelled["correct"] += 1
            continue
        top = next((c for c in by_run.get(str(run["id"]), []) if str(c.get("id")) == decision["candidate_id"]), None)
        # A different catalogue row for the very same printing is not a wrong card,
        # but it is still counted as wrong here: the report errs on the strict side.
        labelled["wrong"] += 1
        wrong_examples.append({"run_id": str(run["id"]), "auto_accepted": decision["catalogue_id"],
                               "seller_kept": kept_id,
                               "same_printing_details": bool(top) and _identity(top) == _identity(kept.get(kept_id))})
    accepted = labelled["would_auto_accept"]
    return {
        "thresholds": asdict(thresholds),
        "labelled": {**labelled, "error_rate": (labelled["wrong"] / accepted) if accepted else None,
                     "auto_accept_rate": (accepted / labelled["scans"]) if labelled["scans"] else None},
        "unlabelled_recent": unlabelled,
        "blockers": dict(sorted(blockers.items(), key=lambda item: (-item[1], item[0]))),
        "wrong_examples": wrong_examples[:50],
        "note": ("Truth is the seller's current answer, only where the label policy lets an answer "
                 "measure our engine. Auto-accepted and CardSight answers are never used as truth."),
    }


router = APIRouter(prefix="/api/v1/founder/recognition", tags=["recognition"])


@router.get("/auto-accept-replay")
async def auto_accept_replay(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    _admin: Annotated[Any, Depends(require_platform_admin_request)],
    recent_days: int = Query(default=1, ge=0, le=30),
    max_value_minor: int | None = Query(default=None, ge=0, le=50_000),
    min_number_confidence: float | None = Query(default=None, ge=0.5, le=1.0),
    min_visual_gap: float | None = Query(default=None, ge=0.0, le=0.5),
) -> dict:
    """Founder report: what the rule would have auto-accepted on past labelled
    scans (and the last ``recent_days`` of unlabelled ones) versus what the
    seller really kept. Reads only; changes nothing. Try other thresholds
    with the query parameters before switching anything on."""
    settings = get_settings()
    thresholds = thresholds_from(settings)
    overrides = {key: value for key, value in {
        "max_value_minor": max_value_minor, "min_number_confidence": min_number_confidence,
        "min_visual_gap": min_visual_gap}.items() if value is not None}
    thresholds = Thresholds(**{**asdict(thresholds), **overrides})
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        runs = [dict(row) for row in await connection.fetch(
            REPLAY_RUNS_SQL.replace("{label_filter}", training_label_sql("l", run_column="l.run_id")),
            datetime.now(timezone.utc) - timedelta(days=recent_days))]
        ids = [row["id"] for row in runs]
        candidates = [dict(row) for row in await connection.fetch(REPLAY_CANDIDATES_SQL, ids)] if ids else []
        kept_ids = list({row["kept_catalogue_id"] for row in runs if row.get("kept_catalogue_id")})
        kept = {str(row["id"]): dict(row) for row in await connection.fetch(KEPT_SQL, kept_ids)} if kept_ids else {}
    report = replay(runs, candidates, kept, thresholds)
    report["switched_on"] = bool(settings.recognition_auto_accept_enabled)
    return report
