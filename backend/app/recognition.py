from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
import logging
import time

import asyncpg
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError, field_validator

from .access_control import require_platform_admin_request
from .cardtrader_client import CardTraderApiError, CardTraderClient
from .cardtrader_recognition import discover_one_piece_cardtrader_sealed_candidates
from .auth import AuthenticatedUser, require_user
from .reference_library import reference_candidates
from .reference_applicability import is_digital_pocket
from .recognition_printing_order import order_by_description
from .reference_event_labels import attach_event_labels
from .db import user_connection
from .ownership import current_owner as _owner
from .recognition_don_cards import only_don_rows
from .recognition_engine import (
    SYSTEM_BY_GAME,
    _provider_identity_fingerprint,
    attach_provider_visual_evidence,
    attach_visual_evidence,
    candidate_display_order,
    discover_provider_evidence,
    NUMBER_NAME_CONFLICT,
    number_name_conflict,
    number_name_conflict_order,
    load_catalogue_candidates,
    resolve_candidates,
    visual_work_short_circuit_reason,
)
from .recognition_pipeline import complete_visual_evidence
from .recognition_engine import exact_number_first
from .recognition_auto_accept import (
    AUTO_ACCEPT, KEPT_SQL as AUTO_ACCEPT_KEPT_SQL, kept_is_printing, payload_decision as auto_accept_decision,
)
from .recognition_games import MANUAL_ENTRY_GAMES
from .recognition_r2_reference import (
    NOT_AVAILABLE_REASON as STORAGE_NOT_AVAILABLE_REASON,
    attach_catalogue_links,
    attach_reference_visual_evidence,
    not_available_notice as storage_not_available_notice,
    profiles_writable as storage_profiles_writable,
    r2_reference_candidates,
    storage_reference_available,
)
from .recognition_images import (
    RecognitionImageError,
    decode_image_data_url,
    reference_download_budget,
    reference_image_bytes,
)
from .recognition_speed import (
    ScanSlotsFull,
    client_scan_settings,
    limited_connections,
    photo_connection_slots,
    quick_match_from_hints,
    quick_match_thresholds,
    scan_capacity,
    shared_reference_hints,
    user_scan_slot,
)
from . import recognition_quick_index as quick_index
from .r2_media import with_signed_mirror
from .catalogue_display_prices import read_shared_prices
from .drop_rate_estimate_display import add_to_scan_candidates
from .recognition_learning import (
    attach_learning_visual_evidence,
    discover_learning_candidate_hints,
    encode_fingerprints,
    learning_status,
    materialize_learning_example,
    register_runtime_model,
)
from .recognition_evaluation import (
    evaluate_recognition_examples,
    load_recognition_evaluation_examples,
)
from .recognition_reference_index import (
    _eligible_reference_rows,
    fingerprint_reference_rows,
    attach_reference_candidate_hints,
    discover_reference_candidate_hints,
    rebuild_reference_index,
    reference_index_status,
)
from .recognition_provider_reference_index import (
    _eligible_provider_reference_rows,
    discover_provider_reference_visual_hints,
    fingerprint_provider_reference_rows,
    provider_reference_index_status,
    rebuild_provider_reference_index,
)
from .recognition_sealed import (
    load_reference_sealed_candidates, load_sealed_candidates, merge_provider_rows, persist_sealed_resolution,
    resolve_sealed_candidates,
)
from .recognition_vision import (
    DEFAULT_IMAGE_DETAIL,
    DEFAULT_MAX_OUTPUT_TOKENS,
    OpenAIRecognitionVisionClient,
    RecognitionVisionError,
    observe_with_first_pass,
    vision_clients_from_settings,
)
from .settings import get_settings
from .recognition_scan_photos import schedule_keep as schedule_scan_photo_keep
from . import slab_display
from .recognition_capture_quality import CaptureQuality, schedule_record as schedule_capture_quality
from .free_number_reader import schedule_shadow as schedule_free_reader_shadow
from . import free_first
from . import english_display
from .cardsight import CardSightConfig
from .recognition_cardsight import (
    SUGGESTIONS as CARDSIGHT_SUGGESTIONS,
    await_identify as await_cardsight,
    build_suggestion as build_cardsight_suggestion,
    covered as cardsight_covered,
    decide_provenance,
    start_identify as cardsight_start,
    provenance_ready,
    review_payload as cardsight_review_payload,
)
from .recognition_label_policy import training_allowed
from .book_observation import book_route
from .book_recognition import finish_automatic_book_scan
from .book_research import public_result


router = APIRouter(prefix="/api/v1/recognition", tags=["recognition"])
ENGINE_VERSION = "v1.11.0"
TERMINAL_STATUSES = {"EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH", "FAILED"}

logger = logging.getLogger(__name__)

# Plan 17 WP-B: a scan that is still "in progress" after this long can never
# finish (the longest request deadline is 55 s). Two such rows were left by
# the 29 Nov 2026 database restart and two more by the 2 Dec 21:58 UTC deploy.
# 2 minutes (was 5): a seller retrying the same photo after a restart was
# refused as "already in progress" for up to 5 minutes.
ABANDONED_AFTER_MINUTES = 2
ABANDONED_DETAIL = "The scan did not finish (the server was interrupted). Scan the item again."
CLOSE_ABANDONED_SQL = """
update tcg.recognition_runs
set status='FAILED',decision='FAILED',error_code='ABANDONED',error_detail=$2,
    decision_reasons=$3::jsonb,completed_at=clock_timestamp(),
    updated_at=clock_timestamp(),version=version+1
where owner_id=$1 and status in ('OBSERVING','CANDIDATES_READY')
  and created_at < now() - make_interval(mins => $4)
"""


async def close_abandoned_runs(connection, owner_id) -> None:
    """Mark this owner's never-finished scans FAILED. Never blocks a new scan."""

    try:
        async with connection.transaction():
            await connection.execute(CLOSE_ABANDONED_SQL, owner_id, ABANDONED_DETAIL,
                                     json.dumps([ABANDONED_DETAIL]), ABANDONED_AFTER_MINUTES)
    except asyncpg.PostgresError as exc:
        logger.warning("RECOGNITION_ABANDONED_SWEEP_FAILED sqlstate=%s", exc.sqlstate)


def _vision_terminal_evidence(
    *,
    timings_ms: dict[str, float],
    pipeline_started: float,
    vision_telemetry: dict[str, Any] | None = None,
    reference_hints: list[dict[str, Any]] | None = None,
    vision_error: RecognitionVisionError | None = None,
) -> dict[str, Any]:
    """Keep latency diagnostics when vision exits before catalogue matching.

    An unknown game or rejected provider call is often the slowest scan and
    previously left provider_evidence empty. Store only sanitized error status,
    never the provider response body, image or credentials.
    """
    snapshot = dict(timings_ms)
    snapshot["pipeline_before_persist"] = round(
        (time.perf_counter() - pipeline_started) * 1000, 2,
    )
    evidence: dict[str, Any] = {"timings_ms": snapshot}
    if vision_telemetry is not None:
        evidence["vision_telemetry"] = vision_telemetry
    if reference_hints is not None:
        evidence["reference_index_hint_count"] = len(reference_hints)
    if vision_error is not None:
        evidence["vision_error"] = {
            "http_status": vision_error.status_code,
            "retryable": vision_error.retryable,
        }
    return evidence


class RecognitionRequest(BaseModel):
    image_data_url: str = Field(min_length=100, max_length=12_000_000)
    inventory_id: UUID | None = None
    force_refresh: bool = False
    # On-phone photo checks (recognition_capture_quality.py). Telemetry only:
    # not part of the idempotency key, and a malformed record is dropped
    # rather than refusing the scan.
    capture_quality: CaptureQuality | None = None

    @field_validator("capture_quality", mode="wrap")
    @classmethod
    def _drop_invalid_capture_quality(cls, value: Any, handler: Any) -> CaptureQuality | None:
        try:
            return handler(value)
        except ValidationError:
            logger.warning("CAPTURE_QUALITY_DROPPED code=INVALID")
            return None


class RecognitionQuickMatchRequest(BaseModel):
    image_data_url: str = Field(min_length=100, max_length=12_000_000)


def _vision_settings_tag(settings: Any) -> str:
    """Idempotency-key suffix for non-default vision settings.

    Empty with today's settings, so existing keys (and replays) are unchanged;
    a reading made with other settings is never replayed as if it were today's.
    """
    detail = getattr(settings, "recognition_image_detail", DEFAULT_IMAGE_DETAIL)
    tokens = getattr(settings, "recognition_max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    effort = getattr(settings, "recognition_reasoning_effort", None)
    fast = getattr(settings, "recognition_fast_model", None)
    if (detail, tokens, effort, fast) == (DEFAULT_IMAGE_DETAIL, DEFAULT_MAX_OUTPUT_TOKENS, None, None):
        return ""
    return f":v{detail}-{tokens}-{effort or 'x'}-{fast or 'x'}"


# Owner decision, 6 Dec 2026: Korean cards are "not fully supported, maybe just recognised". The
# scanner names them; they have no catalogue, prices or listing, and are never added to stock.
KOREAN_RECOGNISE_ONLY = "KOREAN_RECOGNISE_ONLY"
KOREAN_NOT_FOR_SALE = "Korean cards are recognised only: they can't be added for sale yet."


def korean_recognise_only(language: object) -> bool:
    return str(language or "").strip().casefold() == "korean"


class RecognitionFeedbackRequest(BaseModel):
    outcome: Literal["CONFIRMED_TOP", "CORRECTED_TO_CANDIDATE", "CORRECTED_BY_SEARCH", "REJECTED_ALL"]
    selected_catalogue_id: UUID | None = None
    notes: str = Field(default="", max_length=2000)
    # The scanner accepted this answer without a tap (recognition_auto_accept).
    # Re-checked here; recorded as OUR_AUTO_ACCEPT, never a training label.
    auto_accepted: bool = False


def same_answer(previous: Any, outcome: str, selected_catalogue_id: UUID | None) -> bool:
    """Whether the scan's current answer already is this outcome and card."""
    if previous is None:
        return False
    return (previous["outcome"] == outcome
            and previous["selected_catalogue_id"] == selected_catalogue_id)


class RecognitionReferenceSelectionRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=80)
    system_code: str = Field(min_length=1, max_length=80)
    language: str = Field(min_length=1, max_length=40)
    provider_id: str = Field(min_length=1, max_length=240)


class RecognitionReferenceIndexRebuildRequest(BaseModel):
    limit: int = Field(default=200, ge=1, le=500)
    catalogue_ids: list[UUID] | None = Field(default=None, max_length=500)


class RecognitionProviderReferenceIndexRebuildRequest(BaseModel):
    limit: int = Field(default=500, ge=1, le=1000)
    system_code: str | None = Field(default=None, max_length=80)
    language: str | None = Field(default=None, max_length=40)


def _candidate_materialization_reason(candidate: dict[str, Any], *, exact_threshold: float) -> str | None:
    if candidate.get("catalogue_id") is not None:
        return "ALREADY_MAPPED"
    if str(candidate.get("candidate_key") or "").startswith("r2:"):
        # Storage-file printings are confirmed through the catalogue's own
        # select/intake route, which re-reads the approved source file.
        return "STORAGE_REFERENCE_USES_CATALOGUE_SELECT"
    if candidate.get("source_kind") != "PROVIDER":
        return "PROVIDER_CANDIDATE_REQUIRED"
    if bool(candidate.get("hard_rejected")):
        return "HARD_REJECTED"
    if not str(candidate.get("provider") or "").strip():
        return "PROVIDER_REQUIRED"
    if not str(candidate.get("provider_id") or "").strip():
        return "PROVIDER_ID_REQUIRED"
    if not str(candidate.get("provider_language") or "").strip():
        return "PROVIDER_LANGUAGE_REQUIRED"
    if float(candidate.get("score") or 0.0) < exact_threshold:
        return "SCORE_BELOW_EXACT_THRESHOLD"

    signals = candidate.get("signals")
    signals = signals if isinstance(signals, dict) else {}
    card_number = signals.get("card_number")
    card_number = card_number if isinstance(card_number, dict) else {}
    provider = signals.get("provider")
    provider = provider if isinstance(provider, dict) else {}
    language = signals.get("language")
    language = language if isinstance(language, dict) else {}

    if float(card_number.get("match") or 0.0) < 0.99:
        return "CARD_NUMBER_NOT_EXACT"
    if bool(card_number.get("ocr_conflict")):
        return "OCR_CARD_NUMBER_CONFLICT"
    if float(provider.get("match") or 0.0) < 0.90:
        return "PROVIDER_IDENTITY_TOO_WEAK"
    if float(language.get("match") or 0.0) < 0.99:
        return "LANGUAGE_NOT_EXACT"
    return None




def _decimal(value: object | None) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _candidate_review_payload(candidate: dict[str, Any]) -> dict[str, Any]:
    """Offer the existing explicit reference correction, never auto-confirm it."""
    reference = candidate.get("reference_selection")
    if isinstance(reference, str):
        reference = json.loads(reference)
    candidate["reference_selection"] = reference
    source = str(candidate.get("market_value_source") or "")
    candidate["pricing_status"] = (
        "NO_VERIFIED_VALUATION" if candidate.get("market_value_minor") is None
        else "REFERENCE_ESTIMATE" if source in {
            "CARDMARKET_ESTIMATE", "TCGDEX_CARDMARKET", "TCGDEX_CARDMARKET_VARIANT",
            "CARDMARKET_BULK_SINGLES", "CARDMARKET_CATALOGUE",
        } else "AVAILABLE"
    )
    candidate["value_note"] = _value_note(candidate)
    return candidate


def _value_note(candidate: dict[str, Any]) -> str | None:
    """One plain sentence when a suggestion has no value to show.

    Never a price: only why there is none. A different printing, language or
    an out-of-date guide is never shown in its place.
    """
    if candidate.get("market_value_minor") is not None or candidate.get("shared_price"):
        return None
    stale = candidate.get("last_price_at")
    if isinstance(stale, datetime):
        return ("No current price: the last price for this printing is from "
                f"{stale.day} {stale:%b %Y}, more than 7 days ago.")
    old_catalogue_price = candidate.get("last_catalogue_price_at")
    if isinstance(old_catalogue_price, datetime):
        return ("No current price: the last price for this printing is from "
                f"{old_catalogue_price.day} {old_catalogue_price:%b %Y}, more than 7 days ago.")
    if candidate.get("source_kind") == "PROVIDER" and not candidate.get("reference_selection"):
        return ("No price yet: this card is from our card library and is not linked to a "
                "price for this exact printing yet.")
    return ("No price yet for this exact printing. A different printing or language is "
            "never used instead.")


def _needs_choice(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """What the person must still choose for the first usable candidate.

    Only that printing's own options are offered (for example the finishes one
    Magic printing really exists in). Nothing is pre-selected.
    """
    for candidate in candidates:
        if candidate.get("hard_rejected"):
            continue
        snapshot = candidate.get("candidate_snapshot") or {}
        if isinstance(snapshot, str):
            try:
                snapshot = json.loads(snapshot)
            except ValueError:
                snapshot = {}
        kinds = snapshot.get("needs_choice") if isinstance(snapshot, dict) else None
        if not kinds:
            break
        choices = snapshot.get("choices") or {}
        return {"needs_choice": list(kinds),
                "choices": {kind: choices.get(kind, []) for kind in kinds}}
    return {"needs_choice": [], "choices": {}}


def _storage_catalogue_notice(evidence: Any) -> str | None:
    """Plain reason shown when storage-catalogue suggestions were held back."""
    errors = evidence.get("errors") if isinstance(evidence, dict) else None
    for error in errors if isinstance(errors, list) else []:
        if isinstance(error, dict) and error.get("reason") == STORAGE_NOT_AVAILABLE_REASON:
            return str(error.get("message") or "")
    return None


ONE_PRICE_SOURCES = {"EBAY_ASKING": "DROP_RATE_UK_ASKING_MARKET_V1", "CARDMARKET": "CARDMARKET_ESTIMATE"}


async def _apply_one_market_price(connection, candidates):
    """Owner rule 7 Dec 2026 (market_price.py), behind TCG_ONE_MARKET_PRICE: the scan result shows
    the same market price as the collection: eBay asking from 3+ distinct sellers, else
    Cardmarket, else what the candidate already had. Display only; nothing is written."""
    from . import market_price
    rows = [dict(row) for row in candidates]
    if not market_price.enabled():
        return rows
    ids = list(dict.fromkeys(str(row["catalogue_id"]) for row in rows if row.get("catalogue_id")))
    if not ids:
        return rows
    products = {str(p["id"]): dict(p) for p in await connection.fetch(
        "select id,product_type,variant from tcg.catalogue_products where id=any($1::uuid[])", ids)}
    cards = []
    for row in rows:
        product = products.get(str(row.get("catalogue_id")), {})
        snapshot = row.get("market_value_minor") if row.get("market_value_source") == "CARDMARKET_ESTIMATE" else None
        cards.append({"catalogue_id": row.get("catalogue_id"), "product_type": product.get("product_type"),
                      "variant": product.get("variant"), "cardmarket_snapshot_minor": snapshot})
    for index, decision in (await market_price.market_prices(connection, cards)).items():
        if decision["source"] is None:
            continue
        row = rows[index]
        row["market_value_minor"] = decision["market_value_minor"]
        row["market_value_source"] = ONE_PRICE_SOURCES[decision["source"]]
        row["market_value_label"] = decision["label"]
        # The sell prefill reads retail first: a retail figure from another source must not win.
        row["recommended_retail_minor"] = None
        if decision["checked_at"]:
            row["pricing_updated_at"] = decision["checked_at"]
    return rows


async def _add_shared_candidate_prices(connection, candidates):
    """Attach exact canonical display guides without pricing a physical copy.

    Catalogue recognition candidates often have no physical market snapshot,
    even when a current, identity-matched provider guide exists. Resolve only
    the bounded candidate set via the same alias safety rules as catalogue
    browsing; never turn a raw reference into a graded/condition valuation.
    """
    rows = [dict(row) for row in candidates]
    pending, matches = [], []
    for row in rows:
        if row.get('market_value_minor') is not None or not row.get('catalogue_id'):
            continue
        identity = row.get('candidate_snapshot') or {}
        if isinstance(identity, str):
            try:
                identity = json.loads(identity)
            except ValueError:
                continue
        if (row.get('source_kind') != 'CATALOGUE'
                or not isinstance(identity, dict)
                or identity.get('product_type', 'CARD') != 'CARD'
                or not identity.get('card_number')):
            continue
        key = 'c:' + str(row['catalogue_id'])
        pending.append({'key': key, 'catalogue_id': row['catalogue_id'],
                        'product_type': 'CARD', 'card_number': identity['card_number']})
        matches.append((row, key))
    if not pending:
        return rows
    shared = await read_shared_prices(connection, pending, product_type='CARD')
    for row, key in matches:
        guide = shared.get(key, {}).get('shared_price')
        if guide is not None:
            row['shared_price'] = guide
    return rows


async def _run_payload(connection, run_id: UUID) -> dict[str, Any]:
    run = await connection.fetchrow(
        """
        select
            id,owner_id,inventory_id,idempotency_key,source_image_sha256,
            source_mime_type,source_size_bytes,source_width,source_height,
            source_fingerprints,status,system_code,ai_provider,
            ai_model,ai_observation,provider_evidence,top_catalogue_id,
            top_score,runner_up_score,score_margin,decision,decision_reasons,
            risk_flags,error_code,error_detail,started_at,completed_at,
            created_at,updated_at,version
        from tcg.recognition_runs
        where id=$1
        """,
        run_id,
    )
    if run is None:
        raise HTTPException(status_code=404, detail="Recognition run not found")
    run = dict(run)
    evidence = run.get("provider_evidence") or {}
    if isinstance(evidence, str):
        evidence = json.loads(evidence)
    if evidence.get("book_result"):
        book_result = {**public_result(evidence["book_result"]), "run_id": str(run_id)}
        run["provider_evidence"] = {**evidence, "book_result": book_result}
        return {"run": run, "book_result": book_result, "candidates": [], "feedback": [],
                "engine_version": ENGINE_VERSION, "auto_applied": False}
    candidates = await connection.fetch(
        """
        select
            rc.id,rc.candidate_key,rc.source_kind,rc.system_code,
            coalesce(rc.catalogue_id,provider_map.catalogue_id) as catalogue_id,
            rc.provider,rc.provider_id,rc.provider_language,rc.rank,rc.score,
            rc.hard_rejected,rc.rejection_reasons,rc.signals,
            rc.candidate_snapshot,rc.created_at,
            reference_mirror.object_key as r2_reference_object_key,
            case when reference.provider_id is not null then jsonb_build_object(
                'provider',reference.provider,'system_code',reference.system_code,
                'language',reference.language,'provider_id',reference.provider_id
            ) end as reference_selection,
            coalesce(price.market_value_minor,ref_market.market_value_minor,ref_catalogue.market_value_minor) as market_value_minor,
            case when price.market_value_minor>0 then price.recommended_retail_minor end as recommended_retail_minor,
            case when price.market_value_minor>0 then price.pricing_updated_at
                 when ref_market.market_value_minor>0 then ref_market.pricing_updated_at
                 else ref_catalogue.pricing_updated_at end as pricing_updated_at,
            case when price.market_value_minor is not null then price.valuation_source
                when ref_market.market_value_minor is not null then ref_market.quotes->0->>'source'
                when ref_catalogue.market_value_minor is not null then 'CARDMARKET_CATALOGUE'
            end as market_value_source,
            price.pricing_confidence,
            price.pricing_source_count,
            price.pricing_observation_count,
            price.pricing_newest_observation_at,
            price.pricing_algorithm_version,
            last_price.pricing_updated_at as last_price_at,
            last_snapshot.evidence_checked_at as last_catalogue_price_at,
            last_snapshot.method as last_catalogue_price_method
        from tcg.recognition_candidates rc
        left join lateral (
            select m.catalogue_id
            from tcg.provider_catalogue_mappings m
            where rc.catalogue_id is null
              and rc.source_kind='PROVIDER'
              and m.source_provider=rc.provider
              and m.provider_entity_type='CARD_PRINTING'
              and m.provider_id=rc.provider_id
              and m.provider_variant_key=''
              and m.provider_language=rc.provider_language
              and m.system_code=rc.system_code
              and m.match_status='VERIFIED'
            limit 1
        ) provider_map on true
        left join lateral (
            select c.provider,c.system_code,c.language,c.provider_id,
                   c.name,c.set_id,c.card_number,c.rarity,c.image_url,
                   s.name as set_name
            from tcg.reference_cards c
            join tcg.reference_sets s using(provider,system_code,language,set_id)
            where c.provider=rc.provider and c.provider_id=rc.provider_id
              and c.system_code=rc.system_code and c.language=rc.provider_language
              and not rc.hard_rejected and rc.source_kind='PROVIDER'
              and (s.release_date is null or s.release_date<=current_date)
            limit 1
        ) reference on true
        -- Art can also be attached to a mapped catalogue candidate. Keep this
        -- lookup separate from the PROVIDER-only price join, so art delivery
        -- cannot accidentally broaden which valuations are eligible.
        left join lateral (
            select c.provider,c.system_code,c.language,c.provider_id,c.image_url
            from tcg.reference_cards c
            join tcg.reference_sets s using(provider,system_code,language,set_id)
            where c.provider=rc.provider and c.provider_id=rc.provider_id
              and c.system_code=rc.system_code and c.language=rc.provider_language
              and not rc.hard_rejected
              and (s.release_date is null or s.release_date<=current_date)
              and c.image_url is not null
              and (coalesce(nullif(rc.candidate_snapshot->>'reference_image_url',''),
                            nullif(rc.candidate_snapshot->>'image_url','')) is null
                   or c.image_url=coalesce(nullif(rc.candidate_snapshot->>'reference_image_url',''),
                                           nullif(rc.candidate_snapshot->>'image_url','')))
            limit 1
        ) artwork_reference on true
        -- A verified private R2 copy must belong to this exact provider printing
        -- and the card's current source URL; a different language or art is unsafe.
        left join tcg.reference_image_mirrors reference_mirror
          on (reference_mirror.provider,reference_mirror.system_code,
              reference_mirror.language,reference_mirror.provider_id)=
             (artwork_reference.provider,artwork_reference.system_code,
              artwork_reference.language,artwork_reference.provider_id)
         and reference_mirror.source_url=artwork_reference.image_url
         and reference_mirror.status='VERIFIED'
        -- Owner-independent reference guide for exactly matched provider card and printing.
        left join tcg.reference_market_prices ref_market
          on (ref_market.provider,ref_market.system_code,ref_market.language,ref_market.provider_id)=
             (reference.provider,reference.system_code,reference.language,reference.provider_id)
         and ref_market.market_value_minor>0
         and (coalesce(ref_market.quotes->0->>'match_basis','')<>'CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID'
              or reference.rarity is not distinct from ref_market.quotes->0->>'reference_rarity')
         and ref_market.pricing_updated_at between now()-interval '7 days' and now()
         and ref_market.quotes->0->>'source' in (
             'TCGDEX_CARDMARKET','TCGDEX_CARDMARKET_VARIANT','CARDMARKET_BULK_SINGLES')
         and (
             (ref_market.quotes->0->>'source' in ('TCGDEX_CARDMARKET','TCGDEX_CARDMARKET_VARIANT')
               and ref_market.quotes->0->>'reference_language'=reference.language)
             or (ref_market.quotes->0->>'source'='CARDMARKET_BULK_SINGLES'
               and ref_market.quotes->0->'reference_identity'=jsonb_build_object(
                   'name',reference.name,'set_id',reference.set_id,
                   'card_number',reference.card_number,'set_name',reference.set_name))
         )
        left join tcg.reference_catalogue_prices ref_catalogue
          on (ref_catalogue.provider,ref_catalogue.system_code,ref_catalogue.language,ref_catalogue.provider_id)=
             (reference.provider,reference.system_code,reference.language,reference.provider_id)
         and ref_catalogue.market_value_minor>0
         and ref_catalogue.pricing_updated_at between now()-interval '7 days' and now()
         and ref_catalogue.quotes->0->>'source'='CARDMARKET_CATALOGUE'
         and ref_catalogue.quotes->0->'reference_identity'=jsonb_build_object(
             'name',reference.name,'set_id',reference.set_id,
             'card_number',reference.card_number,'set_name',reference.set_name)
        -- Owner test 4 Dec: a scan with no current guide says plainly why.
        -- Only the newest guide for the same exact printing that is older
        -- than the 7-day window counts; it is never shown as a value.
        left join lateral (
            select max(t.pricing_updated_at) as pricing_updated_at from (
                select m.pricing_updated_at from tcg.reference_market_prices m
                where (m.provider,m.system_code,m.language,m.provider_id)=
                      (reference.provider,reference.system_code,reference.language,reference.provider_id)
                  and m.market_value_minor>0
                union all
                select b.pricing_updated_at from tcg.reference_catalogue_prices b
                where (b.provider,b.system_code,b.language,b.provider_id)=
                      (reference.provider,reference.system_code,reference.language,reference.provider_id)
                  and b.market_value_minor>0
            ) t
            having max(t.pricing_updated_at)<now()-interval '7 days'
        ) last_price on true
        -- Video review 4 Dec: Home showed "Out of date: £2.32" for a card the
        -- scan sheet called "No value yet". Name the newest out-of-date price
        -- of this exact catalogue printing by its date (never shown as value).
        left join lateral (
            select s.evidence_checked_at,s.evidence->>'method' as method
            from tcg.catalogue_market_snapshots s
            join tcg.catalogue_products p on p.id=s.catalogue_id
            where s.catalogue_id=coalesce(rc.catalogue_id,provider_map.catalogue_id)
              and s.identity_digest=md5(concat_ws(chr(31),p.product_type,p.game,p.name,p.set_name,
                                                  p.card_number,p.variant,p.rarity,p.language))
              and s.grading_company is null and s.grade is null and s.market_value_minor>0
              and s.evidence->>'method' in ('CATALOGUE_EBAY_V4','CATALOGUE_CARDMARKET_V1')
              and s.evidence_checked_at<now()-interval '7 days'
            order by s.evidence_checked_at desc limit 1
        ) last_snapshot on coalesce(rc.catalogue_id,provider_map.catalogue_id) is not null
        left join lateral (
            select
                v.market_value_minor,
                v.recommended_retail_minor,
                v.pricing_updated_at,
                v.valuation_source,
                null::numeric as pricing_confidence,
                null::integer as pricing_source_count,
                null::integer as pricing_observation_count,
                null::timestamptz as pricing_newest_observation_at,
                'REFERENCE_SNAPSHOT'::text as pricing_algorithm_version
            from tcg.catalogue_reference_value_v2(
                coalesce(rc.catalogue_id,provider_map.catalogue_id),
                nullif(rc.candidate_snapshot->>'language','')
            ) v
        ) price on coalesce(rc.catalogue_id,provider_map.catalogue_id) is not null
        where rc.run_id=$1
        order by rc.rank
        """,
        run_id,
    )
    candidates = await _add_shared_candidate_prices(connection, candidates)
    candidates = await _apply_one_market_price(connection, candidates)
    # A Drop Rate estimate beside a suggestion with no price (TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED,
    # default off). A separate field: the value fields, totals and auto-accept never read it.
    candidates = await add_to_scan_candidates(connection, candidates)
    # Football suggestions: their printing's figure, display only (TCG_FOOTBALL_PRICES_DISPLAY_ENABLED).
    from .football_prices import add_to_held_items
    candidates = await add_to_held_items(connection, candidates)
    feedback = await connection.fetch(
        """
        select
            id,outcome,selected_catalogue_id,supersedes_feedback_id,
            actor_user_id,notes,created_at
        from tcg.recognition_feedback
        where run_id=$1
        order by created_at desc,id desc
        """,
        run_id,
    )
    payload_candidates = [_candidate_review_payload(with_signed_mirror(row)) for row in candidates]
    result = {
        "run": dict(run),
        "candidates": payload_candidates,
        "feedback": [dict(row) for row in feedback],
        "engine_version": ENGINE_VERSION,
        "auto_applied": False,
        **_needs_choice(payload_candidates),
        "storage_catalogue_notice": _storage_catalogue_notice(evidence),
    }
    # CardSight stopgap: its suggestion lives only in this process's memory
    # for a short time (recognition_cardsight.py). No entry: key absent, the
    # payload is exactly as before.
    if CARDSIGHT_SUGGESTIONS.entries:
        assist = cardsight_review_payload(
            CARDSIGHT_SUGGESTIONS.get(run_id, run.get("owner_id")), payload_candidates)
        if assist is not None:
            result["assist_suggestion"] = assist
    # Owner test 4 Dec, part C: strict auto-accept, OFF unless switched on.
    result["auto_accept"] = await auto_accept_decision(
        connection, run=run, candidates=payload_candidates, assist=result.get("assist_suggestion"))
    # Scanner result tiles show English words for Japanese printings (19 Dec 2026; switch off by
    # default). Applied last: every decision above read the stored text.
    result["candidates"] = await english_display.overlay_snapshots(connection, payload_candidates)
    return result


async def _watch_free(task: "asyncio.Task", on_free, request: Request, user: AuthenticatedUser) -> None:
    """The early sheet: once the live free read has accepted a card, its card and printings go to the phone at once.
    Never raises; a read that is cancelled (the paid answer came first) or silent sends nothing."""
    try:
        await asyncio.wait({task})
        if task.cancelled() or task.exception() is not None:
            return
        record = task.result()
        if not record or not record.get("would_accept"):
            return
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
            card = await free_first.early_card(connection, record)
        if card is not None:
            await on_free(card)
    except Exception as exc:  # noqa: BLE001 - the scan goes on as today
        logger.warning("EARLY_SHEET_FREE_NOT_SENT code=%s", type(exc).__name__)


async def _start_free_first(payload: Any, request: Request, user: AuthenticatedUser, settings: Any):
    """The free reader's read for this photo, started beside the paid reader; None when no branch is on
    or anything fails. Phone test 7 Dec 2026: nothing here waits, so the paid read starts at once; the
    founder/test account check runs inside the task (a task for another account ends with None)."""
    try:
        if not free_first.wanted(settings):
            return None
        data = free_first.photo_bytes(getattr(payload, "image_data_url", ""))
        if data is None:
            return None
        from .free_number_reader import free_read  # noqa: PLC0415
        progress: dict[str, Any] = {"began": time.perf_counter()}

        async def read() -> dict[str, Any] | None:
            if not await _founder_scanner(request, user, settings):
                return None
            progress["allowed"] = True
            return await free_read(request.app.state.db_pool, user.user_id, str(request.state.request_id),
                                   data, settings, progress=progress)
        return free_first.track(asyncio.create_task(read()), progress)
    except Exception as exc:  # noqa: BLE001 - the scan goes on as before
        logger.warning("FREE_FIRST_NOT_STARTED code=%s", type(exc).__name__)
        return None


async def _founder_scanner(request: Request, user: AuthenticatedUser, settings: Any = None) -> bool:
    """Founder or listed test account (live_pre_read.pre_read_allowed)? False on any error."""
    from .live_pre_read import pre_read_allowed  # noqa: PLC0415 - one rule for the flag and the route

    try:
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
            return await pre_read_allowed(connection, settings)
    except Exception:  # noqa: BLE001 - the scanner simply runs without the pre-read
        return False


async def _capture_gate_scanner(request: Request, user: AuthenticatedUser, settings: Any) -> bool:
    """Founder accounts, and owners listed in TCG_CAPTURE_GATE_OWNER_IDS. False on any error."""
    from .ownership import current_owner  # noqa: PLC0415
    try:
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                                   readonly_snapshot=True) as connection:
            if await connection.fetchval("select tcg.is_platform_admin()"):
                return True
            listed = {str(owner).lower() for owner in (getattr(settings, "capture_gate_owner_ids", ()) or ())}
            return bool(listed) and str((await current_owner(connection))["id"]).lower() in listed
    except Exception:  # noqa: BLE001
        return False


@router.get("/status")
async def recognition_status(
    request: Request,
    _user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    settings = get_settings()
    scan_settings = client_scan_settings(settings)
    # Phone test 6 Dec 2026: a seller account was told to try the founder-only pre-read,
    # was refused (403) and stopped. Only founder accounts are told to try it.
    if scan_settings.get("live_pre_read") and not await _founder_scanner(request, _user, settings):
        scan_settings["live_pre_read"] = False
    # 7 Dec 2026 (Fable step C): the capture gate for founder accounts and listed test owners only.
    if scan_settings.get("capture_gate") and not await _capture_gate_scanner(request, _user, settings):
        scan_settings["capture_gate"] = None
    # 8 Dec 2026: the early sheet, founder and listed test accounts only (the free read runs for them only).
    if scan_settings.get("free_first_early") and not await _founder_scanner(request, _user, settings):
        scan_settings["free_first_early"] = False
    # 21 Dec 2026: the scanner asks for the slab view only when one of its two switches is on.
    scan_settings["slab_view"] = slab_display.value_enabled() or slab_display.picture_enabled()
    return {
        "configured": bool(settings.openai_api_key),
        "engine_version": ENGINE_VERSION,
        "vision_provider": "OpenAI",
        "vision_model": settings.recognition_model,
        "supported_games": list(SYSTEM_BY_GAME),
        "manual_entry_games": list(MANUAL_ENTRY_GAMES),
        "coverage_is_not_accuracy": True,
        "exact_threshold": settings.recognition_exact_threshold_bps / 10_000,
        "minimum_runner_up_margin": settings.recognition_min_margin_bps / 10_000,
        "high_value_review_minor": settings.recognition_high_value_review_minor,
        "max_image_bytes": settings.recognition_max_image_bytes,
        # Task 17c: what the scanner page uses to pace itself.
        "scan_settings": scan_settings,
        "stores_source_image": False,
        "verified_learning_enabled": True,
        "persistent_reference_index_enabled": True,
        "reference_index_provisional_is_retrieval_only": True,
        "provider_reference_visual_index_enabled": True,
        "provider_reference_visual_index_is_retrieval_only": True,
        "learning_labels": "HUMAN_VERIFIED_ONLY",
        "learning_raw_pixels_stored": False,
        "auto_applies_inventory_identity": False,
        "ai_can_self_verify": False,
    }


@router.get("/reference-index/status")
async def recognition_reference_index_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    _access: Annotated[dict, Depends(require_platform_admin_request)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        await _owner(connection)
        return jsonable_encoder(await reference_index_status(connection))


@router.post("/reference-index/rebuild")
async def recognition_reference_index_rebuild(
    payload: RecognitionReferenceIndexRebuildRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    _access: Annotated[dict, Depends(require_platform_admin_request)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        await _owner(connection)
        rows = await _eligible_reference_rows(connection,limit=payload.limit,catalogue_ids=payload.catalogue_ids)
    prepared = await fingerprint_reference_rows(rows)
    async with user_connection(request.app.state.db_pool,user.user_id,request.state.request_id) as connection:
        result = await rebuild_reference_index(
            connection,
            actor_user_id=user.user_id,
            limit=payload.limit,
            catalogue_ids=payload.catalogue_ids,
            prepared=prepared,
        )
        result["status"] = await reference_index_status(connection)
        return jsonable_encoder(result)


@router.get("/provider-reference-index/status")
async def recognition_provider_reference_index_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    _access: Annotated[dict, Depends(require_platform_admin_request)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        await _owner(connection)
        return jsonable_encoder(await provider_reference_index_status(connection))


@router.post("/provider-reference-index/rebuild")
async def recognition_provider_reference_index_rebuild(
    payload: RecognitionProviderReferenceIndexRebuildRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    _access: Annotated[dict, Depends(require_platform_admin_request)],
) -> dict:
    system_code = payload.system_code.strip() if payload.system_code else None
    language = payload.language.strip() if payload.language else None
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        await _owner(connection)
        rows = await _eligible_provider_reference_rows(
            connection,
            limit=payload.limit,
            system_code=system_code,
            language=language,
        )
    prepared = await fingerprint_provider_reference_rows(rows)
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        result = await rebuild_provider_reference_index(
            connection,
            actor_user_id=user.user_id,
            limit=payload.limit,
            system_code=system_code,
            language=language,
            prepared=prepared,
        )
        result["status"] = await provider_reference_index_status(connection)
        return jsonable_encoder(result)


@router.get("/learning/status")
async def recognition_learning_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    _access: Annotated[dict, Depends(require_platform_admin_request)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        return jsonable_encoder(
            await learning_status(connection, owner_id=owner["id"])
        )


@router.get("/learning/evaluation")
async def recognition_learning_evaluation(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    _access: Annotated[dict, Depends(require_platform_admin_request)],
    dataset_split: Literal["VALIDATION", "HOLDOUT"] = Query(default="VALIDATION"),
    limit: int = Query(default=2000, ge=1, le=5000),
) -> dict:
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        rows = await load_recognition_evaluation_examples(
            connection,
            owner_id=owner["id"],
            dataset_split=dataset_split,
            limit=limit,
        )
        return jsonable_encoder(
            evaluate_recognition_examples(
                rows,
                expected_split=dataset_split,
            )
        )


@router.get("/runs")
async def recognition_runs(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=25, ge=1, le=100),
) -> dict:
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        # Scans a restart cut off are closed when the seller looks at the
        # list too, not only when they scan again (3 Dec 2026: two runs sat
        # in OBSERVING because no scan followed the 21:58 deploy).
        await close_abandoned_runs(connection, owner["id"])
        rows = await connection.fetch(
            """
            select
                r.id,r.inventory_id,i.inventory_code,r.status,r.system_code,
                r.ai_model,r.top_catalogue_id,r.top_score,r.runner_up_score,
                r.score_margin,r.decision,r.decision_reasons,r.risk_flags,
                r.created_at,r.completed_at,
                p.game as top_game,p.name as top_name,p.set_name as top_set_name,
                p.card_number as top_card_number,p.variant as top_variant,
                p.rarity as top_rarity,p.language as top_language
            from tcg.recognition_runs r
            left join tcg.inventory_items i on i.id=r.inventory_id
            left join tcg.catalogue_products p on p.id=r.top_catalogue_id
            where r.owner_id=$1
            order by r.created_at desc
            limit $2
            """,
            owner["id"],
            limit,
        )
    return jsonable_encoder({"items": [dict(row) for row in rows]})


@router.get("/runs/{run_id}")
async def recognition_run(
    run_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        allowed = await connection.fetchval(
            "select exists(select 1 from tcg.recognition_runs where id=$1 and owner_id=$2)",
            run_id,
            owner["id"],
        )
        if not allowed:
            raise HTTPException(status_code=404, detail="Recognition run not found")
        await close_abandoned_runs(connection, owner["id"])
        return jsonable_encoder(await _run_payload(connection, run_id))


def japanese_stand_in_enabled() -> bool:
    """12 Dec 2026 (owner's delegation, via the lead): an English One Piece card with no English picture anywhere shows
    the Japanese picture of the same printing, labelled "Japanese version shown", on the scan screens only; never a
    listing picture. TCG_JAPANESE_STAND_IN_PICTURE_ENABLED, off by default."""
    import os  # noqa: PLC0415
    return (os.getenv("TCG_JAPANESE_STAND_IN_PICTURE_ENABLED") or "").strip().casefold() in {"1", "true", "yes", "on"}


# One Piece card numbers are the same in every language. The Japanese printing with the candidate's own library id
# (OP11-040_p1 -> OP11-040_p1), or for a catalogue card with none, the base printing of its number; a parallel,
# alternate art, SP or manga card without an id is never given the base art.
JAPANESE_STAND_IN_SQL = """
select ref.image_url
from tcg.recognition_candidates rc
join tcg.recognition_runs rr on rr.id=rc.run_id
left join tcg.catalogue_products p on p.id=rc.catalogue_id
join lateral (
    select r.image_url
    from tcg.reference_cards r
    where r.system_code='ONE_PIECE_CARD_GAME' and r.language='Japanese' and r.image_url like 'https://%'
      and upper(btrim(r.card_number))=upper(btrim(coalesce(p.card_number, rc.candidate_snapshot->>'card_number')))
      and r.provider_id=coalesce(nullif(rc.provider_id,''), upper(btrim(coalesce(p.card_number, rc.candidate_snapshot->>'card_number'))))
    order by r.provider
    limit 1
) ref on true
where rr.id=$1 and rr.owner_id=$2 and rc.id=$3
  and coalesce(rc.system_code, rr.system_code)='ONE_PIECE_CARD_GAME'
  and lower(coalesce(p.language, rc.candidate_snapshot->>'language', ''))='english'
  and (nullif(rc.provider_id,'') is not null
       or coalesce(p.variant,'') || ' ' || coalesce(p.name,'') || ' ' || coalesce(p.rarity,'')
          !~* '(parallel|alternate|alt[ .-]?art|\\ysp\\y|manga|_p[0-9])')
"""


@router.get("/runs/{run_id}/candidates/{candidate_id}/image")
async def recognition_candidate_image(
    run_id: UUID,
    candidate_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> Response:
    """Proxy a trusted candidate image so browser hotlink rules cannot break the UI."""
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        image_url = await connection.fetchval(
            """
            select coalesce(
                nullif(rc.candidate_snapshot->>'reference_image_url',''),
                nullif(rc.candidate_snapshot->>'image_url',''),
                -- A catalogue card made from a seller-picked library printing
                -- has no approved artwork yet: show that printing's library
                -- reference picture (3 Dec 2026: Kid & Killer EB01-003_p2
                -- answered 404 to every request). Display only; not media.
                nullif(ref.image_url,''),
                -- 12 Dec 2026 (owner scan 7488eec2, EB01-003 _p3/_p4): a catalogue card verified against a library
                -- printing shows that printing's library picture, so every version tile has one. Display only.
                nullif(mapped.image_url,'')
            )
            from tcg.recognition_candidates rc
            join tcg.recognition_runs rr on rr.id=rc.run_id
            left join tcg.catalogue_product_profiles pr
              on pr.catalogue_id=rc.catalogue_id
             and pr.attributes->>'source'='HUMAN_SELECTED_REFERENCE'
            left join tcg.reference_cards ref
              on ref.provider=pr.attributes->>'provider'
             and ref.system_code=pr.system_code
             and ref.language=pr.attributes->>'provider_language'
             and ref.provider_id=pr.attributes->>'provider_id'
            left join lateral (
                select lib.image_url
                from tcg.provider_catalogue_mappings m
                join tcg.reference_cards lib on lib.provider=m.source_provider and lib.provider_id=m.provider_id
                where m.catalogue_id=rc.catalogue_id and m.match_status='VERIFIED'
                  and m.provider_entity_type='CARD_PRINTING' and lib.image_url like 'https://%'
                order by (lib.language = coalesce(rc.candidate_snapshot->>'language', lib.language)) desc, lib.provider_id
                limit 1
            ) mapped on rc.catalogue_id is not null
            where rr.id=$1
              and rr.owner_id=$2
              and rc.id=$3
            """,
            run_id,
            owner["id"],
            candidate_id,
        )

        stand_in = False
        if not image_url and japanese_stand_in_enabled():
            image_url = await connection.fetchval(JAPANESE_STAND_IN_SQL, run_id, owner["id"], candidate_id)
            stand_in = bool(image_url)

    if not image_url:
        raise HTTPException(status_code=404, detail="Candidate reference image not found")

    payload = await reference_image_bytes(str(image_url))
    if payload is None:
        raise HTTPException(status_code=502, detail="Candidate reference image is unavailable")

    headers = {"Content-Disposition": "inline"}
    if stand_in:
        # The scanner labels it "Japanese version shown". Scan screens only: listing pictures never use this route.
        headers.update({"X-Picture-Language": "Japanese", "Cache-Control": "no-store"})
    return Response(content=payload.data, media_type=payload.content_type, headers=headers)


@router.post("/runs/{run_id}/feedback")
async def record_recognition_feedback(
    run_id: UUID,
    payload: RecognitionFeedbackRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    # Our first suggestion: a catalogue card (CONFIRMED_TOP) or a card-library
    # printing linked into the catalogue on Add (recorded as CORRECTED_BY_SEARCH,
    # as for a seller's own tap on it).
    if payload.auto_accepted and payload.outcome not in {"CONFIRMED_TOP", "CORRECTED_BY_SEARCH"}:
        raise HTTPException(status_code=422, detail="Only our first suggestion can be accepted automatically")
    if payload.outcome in {"CONFIRMED_TOP", "CORRECTED_TO_CANDIDATE", "CORRECTED_BY_SEARCH"}:
        if payload.selected_catalogue_id is None:
            raise HTTPException(
                status_code=422,
                detail="Selected catalogue product is required for this feedback outcome",
            )
    elif payload.selected_catalogue_id is not None:
        raise HTTPException(
            status_code=422,
            detail="Rejected-all feedback must not select a catalogue product",
        )

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        async with connection.transaction():
            run = await connection.fetchrow(
                """
                select id,owner_id,status,top_catalogue_id,provider_evidence,
                       ai_observation->>'object_type' as object_type
                from tcg.recognition_runs
                where id=$1 and owner_id=$2
                for update
                """,
                run_id,
                owner["id"],
            )
            if run is None:
                raise HTTPException(status_code=404, detail="Recognition run not found")
            feedback_statuses = {"EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH"}
            if payload.outcome == "CORRECTED_BY_SEARCH":
                feedback_statuses.add("FAILED")
            if run["status"] not in feedback_statuses:
                raise HTTPException(
                    status_code=409,
                    detail="Recognition run is not ready for human feedback",
                )

            if payload.outcome == "CONFIRMED_TOP":
                if payload.selected_catalogue_id != run["top_catalogue_id"]:
                    raise HTTPException(
                        status_code=422,
                        detail="Confirmed-top feedback must select the top candidate",
                    )

            if payload.outcome == "CORRECTED_TO_CANDIDATE":
                candidate_exists = await connection.fetchval(
                    """
                    select exists(
                        select 1
                        from tcg.recognition_candidates c
                        where c.run_id=$1
                          and not c.hard_rejected
                          and (
                              c.catalogue_id=$2
                              or (
                                  c.catalogue_id is null
                                  and c.source_kind='PROVIDER'
                                  and exists(
                                      select 1
                                      from tcg.provider_catalogue_mappings m
                                      where m.catalogue_id=$2
                                        and m.source_provider=c.provider
                                        and m.provider_entity_type='CARD_PRINTING'
                                        and m.provider_id=c.provider_id
                                        and m.provider_variant_key=''
                                        and m.provider_language=c.provider_language
                                        and m.system_code=c.system_code
                                        and m.match_status='VERIFIED'
                                  )
                              )
                          )
                    )
                    """,
                    run_id,
                    payload.selected_catalogue_id,
                )
                if not candidate_exists:
                    raise HTTPException(
                        status_code=422,
                        detail="Selected catalogue product is not a viable candidate from this run",
                    )

            if payload.outcome == "CORRECTED_BY_SEARCH":
                searchable_card = await connection.fetchval(
                    """
                    select exists(
                        select 1
                        from tcg.catalogue_products p
                        join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
                        where p.id=$1 and p.product_type='CARD'
                    )
                    """,
                    payload.selected_catalogue_id,
                )
                if not searchable_card:
                    raise HTTPException(
                        status_code=422,
                        detail="Search correction must select a recognised catalogue card",
                    )

            previous_feedback_id = await connection.fetchval(
                """
                select id
                from tcg.recognition_feedback
                where run_id=$1 and owner_id=$2
                order by created_at desc,id desc
                limit 1
                """,
                run_id,
                owner["id"],
            )
            # The same answer sent twice (a retry, a second tab, the pick and
            # then "Add to collection") is one row. The run row is locked
            # above, so two requests cannot both pass this check.
            if previous_feedback_id is not None:
                previous = await connection.fetchrow(
                    """
                    select *
                    from tcg.recognition_feedback
                    where id=$1
                    """,
                    previous_feedback_id,
                )
                if same_answer(previous, payload.outcome, payload.selected_catalogue_id):
                    result = await _run_payload(connection, run_id)
                    result["recorded_feedback"] = dict(previous)
                    result["feedback_replayed"] = True
                    result["recorded_learning_example"] = {
                        "skipped": True,
                        "reason": "SAME_ANSWER_ALREADY_RECORDED",
                        "feedback_id": str(previous["id"]),
                    }
                    return jsonable_encoder(result)

            label_provenance = None
            if payload.auto_accepted:
                # Never trust the browser: the rule is checked again here.
                decision = (await _run_payload(connection, run_id))["auto_accept"]
                same_card = decision["catalogue_id"] == str(payload.selected_catalogue_id)
                if not same_card and decision.get("library_printing"):
                    kept = await connection.fetchrow(AUTO_ACCEPT_KEPT_SQL, [payload.selected_catalogue_id])
                    same_card = kept_is_printing(dict(kept) if kept else None, decision["library_printing"])
                if not (decision["apply"] and same_card):
                    raise HTTPException(status_code=409,
                                        detail="This scan can't be added automatically. Choose the card yourself.")
            if await provenance_ready(connection):
                # Where the confirmed answer came from (CardSight stopgap,
                # recognition_label_policy.py), and our own engine's guess
                # kept next to it for the shadow accuracy report.
                label_provenance, assist_provider = await decide_provenance(
                    connection,
                    run_id=run_id,
                    owner_id=owner["id"],
                    outcome=payload.outcome,
                    selected_catalogue_id=payload.selected_catalogue_id,
                    provider_evidence=run["provider_evidence"],
                )
                if payload.auto_accepted:
                    label_provenance = AUTO_ACCEPT
                engine_top_candidate_id = await connection.fetchval(
                    """
                    select c.id from tcg.recognition_candidates c
                    where c.run_id=$1 and not c.hard_rejected
                    order by c.rank limit 1
                    """,
                    run_id,
                )
                feedback = await connection.fetchrow(
                    """
                    insert into tcg.recognition_feedback(
                        run_id,owner_id,outcome,selected_catalogue_id,
                        supersedes_feedback_id,actor_user_id,notes,
                        label_provenance,assist_provider,
                        engine_top_catalogue_id,engine_top_candidate_id
                    ) values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                    returning *
                    """,
                    run_id,
                    owner["id"],
                    payload.outcome,
                    payload.selected_catalogue_id,
                    previous_feedback_id,
                    user.user_id,
                    payload.notes.strip(),
                    label_provenance,
                    assist_provider,
                    run["top_catalogue_id"],
                    engine_top_candidate_id,
                )
            else:
                feedback = await connection.fetchrow(
                    """
                    insert into tcg.recognition_feedback(
                        run_id,owner_id,outcome,selected_catalogue_id,
                        supersedes_feedback_id,actor_user_id,notes
                    ) values($1,$2,$3,$4,$5,$6,$7)
                    returning *
                    """,
                    run_id,
                    owner["id"],
                    payload.outcome,
                    payload.selected_catalogue_id,
                    previous_feedback_id,
                    user.user_id,
                    payload.notes.strip(),
                )
            if not training_allowed(label_provenance, payload.outcome):
                # A CardSight answer may never become training or test data
                # (its terms; recognition_label_policy.py).
                learning_example = {
                    "skipped": True,
                    "reason": "LABEL_SOURCE_NOT_TRAINABLE",
                    "feedback_id": str(feedback["id"]),
                }
            elif run["status"] == "FAILED":
                # Recognition did not complete: the seller's search answer is
                # kept, but it is never picture training or a recognition success.
                learning_example = {
                    "skipped": True,
                    "reason": "RECOGNITION_INCOMPLETE",
                    "feedback_id": str(feedback["id"]),
                }
            elif dict(run).get("object_type") == "GRADED_CARD":
                # A slab photo shows the case and label, not the bare card:
                # the answer is kept for measuring, never as picture training.
                learning_example = {
                    "skipped": True,
                    "reason": "SLAB_SCAN_NOT_TRAINABLE",
                    "feedback_id": str(feedback["id"]),
                }
            elif owner["role"] == "PLATFORM_ADMIN":
                learning_example = await materialize_learning_example(
                    connection,
                    run_id=run_id,
                    feedback_id=feedback["id"],
                    engine_version=ENGINE_VERSION,
                    label_provenance=label_provenance,
                )
            else:
                learning_example = {
                    "skipped": True,
                    "reason": "PENDING_DROP_RATE_VERIFICATION",
                    "feedback_id": str(feedback["id"]),
                }

        result = await _run_payload(connection, run_id)
        result["recorded_feedback"] = dict(feedback)
        result["recorded_learning_example"] = learning_example
        return jsonable_encoder(result)



@router.post("/runs/{run_id}/references/select")
async def select_reference_printing(
    run_id: UUID,
    payload: RecognitionReferenceSelectionRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Human-select a provider reference printing that is not canonical yet."""

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        run = await connection.fetchrow(
            """
            select id,status
            from tcg.recognition_runs
            where id=$1 and owner_id=$2
            """,
            run_id,
            owner["id"],
        )
        if run is None:
            raise HTTPException(status_code=404, detail="Recognition run not found")
        if run["status"] not in TERMINAL_STATUSES:
            raise HTTPException(
                status_code=409,
                detail="Recognition run is not ready for reference correction",
            )

        try:
            catalogue_id = await connection.fetchval(
                """
                select tcg.select_recognition_reference($1,$2,$3,$4,$5)
                """,
                run_id,
                payload.provider.strip(),
                payload.system_code.strip(),
                payload.language.strip(),
                payload.provider_id.strip(),
            )
        except asyncpg.InsufficientPrivilegeError as exc:
            raise HTTPException(
                status_code=403,
                detail="This owner cannot select that recognition reference",
            ) from exc
        except asyncpg.NoDataFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail="Reference printing not found",
            ) from exc
        except asyncpg.CheckViolationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if catalogue_id is None:
            raise HTTPException(
                status_code=409,
                detail="Reference selection returned no catalogue identity",
            )

        selected = await connection.fetchrow(
            """
            select
                p.id,p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,p.language,
                pr.system_code,pr.identity_status
            from tcg.catalogue_products p
            join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
            where p.id=$1 and p.product_type='CARD'
            """,
            catalogue_id,
        )
        if selected is None:
            raise HTTPException(
                status_code=409,
                detail="Reference selection did not create a recognised card identity",
            )

        return jsonable_encoder(
            {
                "catalogue_id": catalogue_id,
                "identity_status": selected["identity_status"],
                "selected": dict(selected),
            }
        )


@router.post("/runs/{run_id}/candidates/{candidate_id}/materialize")
async def materialize_provider_candidate(
    run_id: UUID,
    candidate_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Human-confirm an unseen provider printing into review-gated canonical data."""

    settings = get_settings()
    exact_threshold = settings.recognition_exact_threshold_bps / 10_000

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        owner = await _owner(connection)
        row = await connection.fetchrow(
            """
            select
                r.status,r.system_code,
                c.catalogue_id,c.source_kind,c.system_code as candidate_system_code,
                c.provider,c.provider_id,c.provider_language,c.score,
                c.hard_rejected,c.signals,c.candidate_key
            from tcg.recognition_runs r
            join tcg.recognition_candidates c on c.run_id=r.id
            where r.id=$1 and c.id=$2 and r.owner_id=$3
            """,
            run_id,
            candidate_id,
            owner["id"],
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Recognition candidate not found")
        if row["status"] not in {"EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH"}:
            raise HTTPException(
                status_code=409,
                detail="Recognition run is not ready for provider confirmation",
            )
        if row["system_code"] != row["candidate_system_code"]:
            raise HTTPException(
                status_code=409,
                detail="Candidate system conflicts with the recognition run",
            )

        candidate = {
            "catalogue_id": row["catalogue_id"],
            "candidate_key": row["candidate_key"],
            "source_kind": row["source_kind"],
            "hard_rejected": row["hard_rejected"],
            "provider": row["provider"],
            "provider_id": row["provider_id"],
            "provider_language": row["provider_language"],
            "score": row["score"],
            "signals": row["signals"] or {},
        }
        reason = _candidate_materialization_reason(
            candidate,
            exact_threshold=exact_threshold,
        )
        if reason == "ALREADY_MAPPED":
            result = await _run_payload(connection, run_id)
            result["materialized_catalogue_id"] = row["catalogue_id"]
            result["materialization_replayed"] = True
            return jsonable_encoder(result)
        if reason == "STORAGE_REFERENCE_USES_CATALOGUE_SELECT":
            raise HTTPException(
                status_code=422,
                detail="Choose this card and its finish through the catalogue to confirm it.",
            )
        if reason is not None:
            raise HTTPException(
                status_code=422,
                detail=f"Provider candidate cannot be materialized: {reason}",
            )

        try:
            materialized = await connection.fetchrow(
                """
                select *
                from tcg.materialize_recognition_provider_candidate($1,$2,$3)
                """,
                run_id,
                candidate_id,
                _decimal(exact_threshold),
            )
        except asyncpg.InsufficientPrivilegeError as exc:
            raise HTTPException(
                status_code=403,
                detail="This owner cannot materialize that recognition candidate",
            ) from exc
        except asyncpg.NoDataFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail="Recognition candidate not found",
            ) from exc
        except asyncpg.CheckViolationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if materialized is None:
            raise HTTPException(
                status_code=409,
                detail="Provider candidate materialization returned no result",
            )

        result = await _run_payload(connection, run_id)
        result["materialized_catalogue_id"] = materialized["catalogue_id"]
        result["materialization_replayed"] = bool(materialized["replayed"])
        result["materialized_identity_status"] = "NEEDS_REVIEW"
        return jsonable_encoder(result)


# The JSON body around the image (key, quotes, braces) is a few bytes; the
# image itself has the same limit as /resolve (RecognitionRequest).
QUICK_MATCH_MAX_BODY_BYTES = 12_000_000 + 1024


async def _read_limited_body(request: Request, limit: int) -> bytes:
    """Read the request body, refusing it (413) before it grows past ``limit``."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from None
        if size > limit:
            raise HTTPException(status_code=413, detail="The photo is too large.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail="The photo is too large.")
    return bytes(body)


@router.post("/quick-match")
async def recognition_quick_match(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """A quick guess from the reference pictures alone, before the AI reading.

    Only a strong match against approved artwork that is well ahead of every
    other printing the lookup can see is offered
    (recognition_speed.quick_match_from_hints). It is never a decision: the
    scanner shows it as "quick guess, checking", nothing can be added from it,
    and the full scan (/resolve) replaces it with the normal result.

    Order matters (review of PR #1209): the caller is signed in (dependency),
    then the body size is checked from its header, then a per-seller slot is
    taken, then the seller account is resolved, and only then is the photo
    read, decoded and scored. Every connection goes through the same per-photo
    and process-wide limits as a scan.
    """
    settings = get_settings()
    if not getattr(settings, "recognition_quick_match_enabled", True):
        return {"quick_match": None, "reason": "QUICK_MATCH_OFF", "final": False}
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > QUICK_MATCH_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="The photo is too large.")
    capacity = scan_capacity(settings)
    quick_cap = client_scan_settings(settings)["max_concurrent_scans"]
    try:
        async with user_scan_slot(("quick", user.user_id), quick_cap):
            return await _quick_match(request, user, settings, capacity)
    except ScanSlotsFull:
        # A quick guess is optional: the full scan carries on without it.
        return {"quick_match": None, "reason": "BUSY", "final": False}


async def _quick_match(request: Request, user: AuthenticatedUser, settings: Any,
                       capacity: dict[str, int]) -> dict:
    def _gated(slots):
        return limited_connections(
            lambda: user_connection(request.app.state.db_pool, user.user_id, request.state.request_id),
            capacity["connections_per_scan"],
            slots=slots,
            pool_budget=capacity["scan_connection_budget"],
        )

    # The same access rule as a full scan, before any photo work.
    async with _gated(None)() as connection:
        await _owner(connection)

    body = await _read_limited_body(request, QUICK_MATCH_MAX_BODY_BYTES)
    try:
        payload = RecognitionQuickMatchRequest.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Send one photo as image_data_url.") from exc
    try:
        image = decode_image_data_url(
            payload.image_data_url,
            max_bytes=settings.recognition_max_image_bytes,
        )
    except RecognitionImageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    photo_key = (user.user_id, image.sha256)
    async with photo_connection_slots(photo_key, capacity["connections_per_scan"]) as slots:
        _db = _gated(slots)

        async def _read_hints():
            async with _db() as connection:
                return await discover_reference_candidate_hints(connection, image.hashes)

        min_similarity, min_margin = quick_match_thresholds(settings)
        # Package 24-D: the whole stored picture index first. A copy that is
        # not there yet (first request after a start, migration not applied)
        # or sees nothing strong falls back to the verified reference rows.
        if getattr(settings, "recognition_quick_index_enabled", False):
            stored = await quick_index.stored_guess(
                _db, _gated(None), image.hashes, min_similarity=min_similarity, min_margin=min_margin,
                max_rows=getattr(settings, "recognition_quick_index_max_rows", quick_index.DEFAULT_MAX_ROWS))
            if stored["match"] is not None or stored["reason"] == "NOT_UNIQUE":
                quick_index.remember_guess(photo_key, quick_index.guess_record(
                    reason=stored["reason"], source=quick_index.SOURCE_STORED_INDEX,
                    match=stored["match"], found=stored["found"]))
                if stored["match"] is None:
                    return {"quick_match": None, "reason": stored["reason"], "final": False}
                return jsonable_encoder({
                    "quick_match": {**stored["match"], "state": "QUICK_MATCH_CHECKING", "confirmed": False},
                    "reason": stored["reason"],
                    "final": False,
                })

        hints = await shared_reference_hints(photo_key, _read_hints)
        decision = quick_match_from_hints(hints, min_similarity=min_similarity, min_margin=min_margin)
        match = decision["match"]
        if match is None:
            quick_index.remember_guess(photo_key, quick_index.guess_record(
                reason=decision["reason"], source=quick_index.SOURCE_VERIFIED))
            return {"quick_match": None, "reason": decision["reason"], "final": False}
        async with _db() as connection:
            row = await connection.fetchrow(
                """
                select p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,p.language
                from tcg.catalogue_products p
                where p.id=$1
                """,
                match["catalogue_id"],
            )
    if row is None:
        return {"quick_match": None, "reason": "CATALOGUE_ROW_UNAVAILABLE", "final": False}
    quick = {
        **match,
        "source": quick_index.SOURCE_VERIFIED,
        "state": "QUICK_MATCH_CHECKING",
        "confirmed": False,
        "candidate_snapshot": {**dict(row), "product_type": "CARD"},
    }
    quick_index.remember_guess(photo_key, quick_index.guess_record(
        reason=decision["reason"], source=quick_index.SOURCE_VERIFIED, match=quick))
    return jsonable_encoder({"quick_match": quick, "reason": decision["reason"], "final": False})


_EARLY_WATCHERS: set = set()        # held so a watcher is never collected mid-read
EARLY_STREAM_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}


def _sse(name: str, data: Any) -> str:
    return f"event: {name}\ndata: {json.dumps(jsonable_encoder(data), separators=(',', ':'))}\n\n"


def _wants_early_stream(request: Request, settings: Any) -> bool:
    """The early sheet (8 Dec 2026, TCG_FREE_FIRST_EARLY_SHEET): the scanner asked for an event stream."""
    return bool(getattr(settings, "free_first_early_sheet_enabled", False)
                and "text/event-stream" in (request.headers.get("accept") or ""))


@router.post("/resolve")
async def recognize_card(
    payload: RecognitionRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    background_tasks: BackgroundTasks = None,
) -> dict:  # as main, so the plain answer's schema is unchanged; a StreamingResponse is passed through as is
    settings = get_settings()
    if not _wants_early_stream(request, settings):
        return await _resolve(payload, request, user, background_tasks, settings)
    # The early sheet: one request, two answers. "free" as soon as the free reader has accepted a card (founder
    # and test accounts only: the free read runs for them only), then "result": today's answer, unchanged. An
    # error (a full reading queue, a failure) is an "error" event with its status, so the scanner retries as today.
    from fastapi.responses import StreamingResponse  # noqa: PLC0415
    early: dict[str, Any] = {"shown": False}
    queue: asyncio.Queue = asyncio.Queue()
    # 12 Dec 2026 (owner session 12:23): the early card was ready about 2 s after the photo on every scan, yet the phone
    # drew it with the paid answer whenever scans overlapped. These stamps (ms from this request's start, stored with
    # the shadow record's "early") say whether the server wrote it late or it was held on the way.
    began = time.perf_counter()

    def since() -> int:
        return round((time.perf_counter() - began) * 1000)

    async def on_free(card: dict[str, Any]) -> None:
        early.update(shown=True, number=card.get("card", {}).get("number"), name=card.get("card", {}).get("name"),
                     printings=len(card.get("printings") or []), ready_ms=since())
        await queue.put(card)

    job = asyncio.create_task(_resolve(payload, request, user, background_tasks, settings, on_free=on_free, early=early))

    async def events():
        yield ":" + " " * 2048 + "\n\n"            # padding: some proxies hold the first few bytes
        sent_free = False
        while not job.done():
            getter = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({job, getter}, return_when=asyncio.FIRST_COMPLETED)
            if getter in done:
                if not sent_free:
                    sent_free = True
                    early["written_ms"] = since()
                    yield _sse("free", getter.result())
                continue
            getter.cancel()
        try:
            result = job.result()
        except HTTPException as exc:
            yield _sse("error", {"status": exc.status_code, "detail": exc.detail,
                                 "retry_after": (exc.headers or {}).get("Retry-After")})
            return
        except Exception as exc:  # noqa: BLE001 - the scanner shows "Recognition failed" and offers a retry
            logger.warning("EARLY_SHEET_RESULT_FAILED code=%s", type(exc).__name__)
            yield _sse("error", {"status": 500, "detail": "Recognition failed"})
            return
        early["result_written_ms"] = since()
        yield _sse("result", result)

    # The answer is read to the end even if the phone hangs up (as today: the run is stored and charged once).
    return StreamingResponse(events(), media_type="text/event-stream", headers=EARLY_STREAM_HEADERS)


async def _resolve(payload: RecognitionRequest, request: Request, user: AuthenticatedUser,
                   background_tasks: BackgroundTasks | None, settings: Any, *, on_free=None,
                   early: dict[str, Any] | None = None) -> dict:
    capacity = scan_capacity(settings)
    # Filled in once this request creates a new scan row; the photo is kept
    # privately after the answer is sent (recognition_scan_photos.py), never
    # before, and a failure there never touches the scan.
    kept: dict[str, Any] = {}
    # Overnight part 2 (7 Dec 2026): a free-reader branch that passed the replay gate reads beside the
    # paid reader and may put its card first (free_first.py). Off by default, founder/test accounts only.
    free_task = None
    try:
        async with user_scan_slot(user.user_id, capacity["per_user_max_in_flight"]):
            # Started once this scan has its reading slot (never on a 429 retry).
            free_task = await _start_free_first(payload, request, user, settings)
            if free_task is not None and on_free is not None:
                watcher = asyncio.create_task(_watch_free(free_task, on_free, request, user))
                _EARLY_WATCHERS.add(watcher)
                watcher.add_done_callback(_EARLY_WATCHERS.discard)
            with reference_download_budget(
                getattr(settings, "recognition_reference_downloads_per_scan", 24)
            ) as downloads:
                async with AsyncExitStack() as stack:
                    result = await _recognize_card(payload, request, user, downloads, capacity, stack,
                                                   kept=kept)
    except BaseException as exc:
        if free_task is not None:
            free_task.cancel()
        if not isinstance(exc, ScanSlotsFull):
            raise
        # Nothing was read, stored or charged: the scanner waits and sends
        # this photo again (it keeps its place in the queue).
        raise HTTPException(
            status_code=429,
            detail="Too many scans are being read at once. This one will start in a moment.",
            headers={"Retry-After": "2"},
        ) from exc
    if free_task is not None:
        record = await free_first.wait(free_task)
        if record is not None:
            result = free_first.apply(result, record, settings)
            kept["free_record"] = {**record, "live": free_first.live_marker(result.get("free_reader") or {})}
        else:
            # The live read failed or was not ready: the shadow records that and never reads again.
            from .free_number_reader import SHADOW_VERSION  # noqa: PLC0415
            failed = free_first.failure_record(free_task, SHADOW_VERSION)
            if failed is not None:
                kept["free_record"] = failed
    if early is not None and kept.get("free_record") is not None:
        # The early sheet: what was shown early and whether the paid answer's first card agreed (stored with the
        # shadow record; the phone reports its own time to the first card, on its own clock).
        # The same dict, not a copy: the stream writes its stamps after this point (the record is saved later).
        early["agreed"] = free_first.early_agrees(early, result) if early.get("shown") else None
        kept["free_record"]["early"] = early
    # 7 Dec 2026 (phone test): the paid answer's version or card is checked by the picture before it is
    # shown first (paid_picture_check.py). Off by default; order only; a failure changes nothing.
    from . import paid_picture_check  # noqa: PLC0415
    if paid_picture_check.wanted(settings):
        result = await paid_picture_check.check(result, free_first.photo_bytes(getattr(payload, "image_data_url", "")),
                                                settings)
    schedule_scan_photo_keep(background_tasks, request, user, kept, result)
    # 8 Dec 2026 (scan bench): the sharpest live pre-read strips go with the kept photo (founder/test only).
    from .recognition_scan_frames import schedule_keep as schedule_scan_frames_keep  # noqa: PLC0415
    schedule_scan_frames_keep(background_tasks, request, user, kept, result)
    schedule_capture_quality(background_tasks, request, user, kept, payload.capture_quality)
    # Plan 25 stage 0: the free reader's shadow read, after the answer is sent (off by default).
    schedule_free_reader_shadow(background_tasks, request, user, kept)
    # 12 Dec 2026 (R7c live part 3): the free scanner's own recipe, silent, after the free reader's shadow (off).
    from .r7c_shadow import schedule as schedule_r7c_shadow  # noqa: PLC0415
    schedule_r7c_shadow(background_tasks, request, user, kept)
    return result


async def _recognize_card(
    payload: RecognitionRequest,
    request: Request,
    user: AuthenticatedUser,
    downloads: Any,
    capacity: dict[str, int] | None = None,
    stack: AsyncExitStack | None = None,
    *,
    kept: dict[str, Any] | None = None,
) -> dict:
    pipeline_started = time.perf_counter()
    timings_ms: dict[str, float] = {}

    async def _timed(name: str, awaitable):
        started = time.perf_counter()
        try:
            return await awaitable
        finally:
            timings_ms[name] = round((time.perf_counter() - started) * 1000, 2)

    settings = get_settings()
    if not settings.openai_api_key:
        raise HTTPException(
            status_code=409,
            detail="Recognition vision is not configured yet",
        )
    capacity = capacity or scan_capacity(settings)
    db_connections = capacity["connections_per_scan"]

    decode_started = time.perf_counter()
    try:
        image = decode_image_data_url(
            payload.image_data_url,
            max_bytes=settings.recognition_max_image_bytes,
        )
    except RecognitionImageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    timings_ms["decode_image"] = round((time.perf_counter() - decode_started) * 1000, 2)

    # This photo (the scan plus its quick match) holds at most C pooled
    # connections at once, and all scans together at most the scan budget
    # (recognition_speed.scan_capacity). The evidence lookups queue for them;
    # none opens one inside another.
    photo_slots = None
    if stack is not None:
        photo_slots = await stack.enter_async_context(
            photo_connection_slots((user.user_id, image.sha256), db_connections)
        )
    _db = limited_connections(
        lambda: user_connection(request.app.state.db_pool, user.user_id, request.state.request_id),
        db_connections,
        slots=photo_slots,
        pool_budget=capacity["scan_connection_budget"],
    )

    inventory_context: dict[str, Any] | None = None
    async with _db() as connection:
        owner = await _owner(connection)
        owner_id = owner["id"]

        if payload.inventory_id is not None:
            row = await connection.fetchrow(
                """
                select
                    i.id,i.inventory_code,i.catalogue_id,i.language,
                    i.condition,i.grading_company,i.grade,i.certificate_number,
                    i.identity_confirmed,i.status,i.market_value_minor,
                    i.recommended_retail_minor,i.store_price_minor,i.version
                from tcg.inventory_items i
                where i.id=$1 and i.owner_id=$2
                """,
                payload.inventory_id,
                owner_id,
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Inventory item not found")
            inventory_context = dict(row)

        idempotency_key = (
            f"recognition:{ENGINE_VERSION}:{settings.recognition_model}:"
            f"{payload.inventory_id or 'unassigned'}:{image.sha256}"
            f"{_vision_settings_tag(settings)}"
        )
        if payload.force_refresh:
            idempotency_key = f"{idempotency_key}:{request.state.request_id}"

        # Plan 17 WP-B: close this owner's scans that never finished (server
        # restart, lost connection, request deadline). Runs under the owner's
        # own access, so it can only touch their own runs.
        await close_abandoned_runs(connection, owner_id)
        existing = await connection.fetchrow(
            """
            select id,status
            from tcg.recognition_runs
            where owner_id=$1 and idempotency_key=$2
            """,
            owner_id,
            idempotency_key,
        )
        if existing is not None:
            if existing["status"] in TERMINAL_STATUSES:
                return jsonable_encoder(
                    await _run_payload(connection, existing["id"])
                )
            raise HTTPException(
                status_code=409,
                detail="An identical recognition run is already in progress",
            )

        if owner["role"] == "PLATFORM_ADMIN":
            await register_runtime_model(
                connection,
                engine_version=ENGINE_VERSION,
                vision_model=settings.recognition_model,
                actor_user_id=user.user_id,
            )
        run = await connection.fetchrow(
            """
            insert into tcg.recognition_runs(
                owner_id,inventory_id,idempotency_key,source_image_sha256,
                source_mime_type,source_size_bytes,source_width,source_height,
                source_fingerprints,status,ai_provider,ai_model,
                created_by_user_id
            ) values(
                $1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,
                'OBSERVING','OpenAI',$10,$11
            )
            returning id
            """,
            owner_id,
            payload.inventory_id,
            idempotency_key,
            image.sha256,
            image.mime_type,
            image.size_bytes,
            image.width,
            image.height,
            json.dumps(encode_fingerprints(image.hashes)),
            settings.recognition_model,
            user.user_id,
        )
        run_id = run["id"]
        if kept is not None:
            kept.update(owner_id=owner_id, run_id=run_id, image=image)

    async def _read_reference_hints():
        async with _db() as connection:
            return await discover_reference_candidate_hints(
                connection,
                image.hashes,
            )

    async def _load_reference_hints():
        # Shared with this photo's quick-match request: one lookup, not two.
        return await shared_reference_hints((user.user_id, image.sha256), _read_reference_hints)

    vision, first_pass_vision = vision_clients_from_settings(settings, OpenAIRecognitionVisionClient)
    try:
        vision_result, reference_hints = await asyncio.gather(
            _timed("vision", observe_with_first_pass(
                payload.image_data_url, primary=vision, first_pass=first_pass_vision,
            )),
            _timed("reference_retrieval", _load_reference_hints()),
        )
        observation = vision_result.observation
        vision_telemetry = vision_result.telemetry.to_dict()
        timings_ms["vision_provider_http"] = vision_result.telemetry.request_ms
    except RecognitionVisionError as exc:
        evidence = _vision_terminal_evidence(
            timings_ms=timings_ms,
            pipeline_started=pipeline_started,
            vision_error=exc,
        )
        async with _db() as connection:
            await connection.execute(
                """
                update tcg.recognition_runs
                set status='FAILED',decision='FAILED',
                    error_code='VISION_PROVIDER_ERROR',
                    error_detail=$1,decision_reasons=$2::jsonb,
                    provider_evidence=$5::jsonb,
                    completed_at=clock_timestamp(),updated_at=clock_timestamp(),
                    version=version+1
                where id=$3 and owner_id=$4
                """,
                exc.detail[:1000],
                json.dumps([exc.detail]),
                run_id,
                owner_id,
                json.dumps(evidence),
            )
            result = await _run_payload(connection, run_id)
        return jsonable_encoder(result)

    if book_route(observation):
        await finish_automatic_book_scan(request, user, owner_id, run_id, observation, image,
                                         payload.image_data_url, vision_telemetry)
        async with _db() as connection:
            return jsonable_encoder(await _run_payload(connection, run_id))

    terminal_evidence = json.dumps(_vision_terminal_evidence(
        timings_ms=timings_ms,
        pipeline_started=pipeline_started,
        vision_telemetry=vision_telemetry,
        reference_hints=reference_hints,
    ))

    if observation.object_type == "NONE" and observation.object_type_confidence >= 0.80:
        async with _db() as connection:
            await connection.execute(
                """
                update tcg.recognition_runs
                set status='NO_MATCH',decision='NO_MATCH',
                    ai_observation=$1::jsonb,
                    decision_reasons=$2::jsonb,risk_flags=$3::jsonb,
                    provider_evidence=$6::jsonb,
                    completed_at=clock_timestamp(),updated_at=clock_timestamp(),
                    version=version+1
                where id=$4 and owner_id=$5
                """,
                json.dumps(observation.model_dump(mode="json")),
                json.dumps(["No collectible is present in the scan frame."]),
                json.dumps(["NO_COLLECTIBLE_PRESENT"]),
                run_id,
                owner_id,
                terminal_evidence,
            )
            return jsonable_encoder(await _run_payload(connection, run_id))

    if observation.object_type == "UNKNOWN" and observation.object_type_confidence >= 0.70:
        async with _db() as connection:
            await connection.execute(
                """
                update tcg.recognition_runs
                set status='NEEDS_REVIEW',decision='NEEDS_REVIEW',
                    ai_observation=$1::jsonb,
                    decision_reasons=$2::jsonb,risk_flags=$3::jsonb,
                    provider_evidence=$6::jsonb,
                    completed_at=clock_timestamp(),updated_at=clock_timestamp(),
                    version=version+1
                where id=$4 and owner_id=$5
                """,
                json.dumps(observation.model_dump(mode="json")),
                json.dumps(["Vision could not establish whether the object is a card or sealed product."]),
                json.dumps(["OBJECT_TYPE_UNRESOLVED"]),
                run_id,
                owner_id,
                terminal_evidence,
            )
            return jsonable_encoder(await _run_payload(connection, run_id))

    system_code = SYSTEM_BY_GAME.get(observation.game)
    if system_code is None:
        async with _db() as connection:
            await connection.execute(
                """
                update tcg.recognition_runs
                set status='NEEDS_REVIEW',decision='NEEDS_REVIEW',
                    ai_observation=$1::jsonb,
                    decision_reasons=$2::jsonb,
                    risk_flags=$3::jsonb,
                    provider_evidence=$6::jsonb,
                    completed_at=clock_timestamp(),updated_at=clock_timestamp(),
                    version=version+1
                where id=$4 and owner_id=$5
                """,
                json.dumps(observation.model_dump(mode="json")),
                json.dumps(["Vision could not establish a supported game."]),
                json.dumps(["UNSUPPORTED_OR_UNKNOWN_GAME"]),
                run_id,
                owner_id,
                terminal_evidence,
            )
            return jsonable_encoder(await _run_payload(connection, run_id))

    reference_hints = [
        item
        for item in reference_hints
        if str(item.get("system_code") or "") == system_code
    ]

    async with _db() as connection:
        await connection.execute(
            """
            update tcg.recognition_runs
            set status='CANDIDATES_READY',system_code=$1,
                ai_observation=$2::jsonb,updated_at=clock_timestamp(),
                version=version+1
            where id=$3 and owner_id=$4
            """,
            system_code,
            json.dumps(observation.model_dump(mode="json")),
            run_id,
            owner_id,
        )

    cardtrader = (
        CardTraderClient(api_token=settings.cardtrader_api_token)
        if settings.cardtrader_api_token
        else None
    )

    if observation.object_type == "SEALED_PRODUCT":
        async def _load_sealed_catalogue_candidates():
            async with _db() as connection:
                return await load_sealed_candidates(connection, observation)

        sealed_provider_errors: list[dict[str, Any]] = []

        async def _load_sealed_provider_candidates():
            if cardtrader is None:
                return []
            try:
                return await discover_one_piece_cardtrader_sealed_candidates(
                    observation,
                    cardtrader,
                )
            except CardTraderApiError as exc:
                sealed_provider_errors.append(
                    {
                        "provider": "CardTrader",
                        "reason": exc.detail,
                        "retryable": exc.retryable,
                    }
                )
                return []

        async def _load_sealed_reference_candidates():
            async with _db() as connection:
                return await load_reference_sealed_candidates(connection, observation)

        sealed_rows, live_provider_rows, reference_rows = await asyncio.gather(
            _timed("sealed_catalogue_lookup", _load_sealed_catalogue_candidates()),
            _timed("sealed_provider_discovery", _load_sealed_provider_candidates()),
            _timed("sealed_reference_lookup", _load_sealed_reference_candidates()),
        )
        sealed_provider_rows = merge_provider_rows(live_provider_rows, reference_rows)
        if sealed_provider_rows:
            await _timed(
                "sealed_provider_visual",
                attach_provider_visual_evidence(
                    image.hashes,
                    sealed_provider_rows,
                    # The stored references are already on our image allow-list; a few more are cheap.
                    max_candidates=8 if reference_rows else 4,
                ),
            )

        resolved = resolve_sealed_candidates(
            observation,
            sealed_rows,
            provider_rows=sealed_provider_rows,
        )
        timings_ms["pipeline_before_persist"] = round(
            (time.perf_counter() - pipeline_started) * 1000,
            2,
        )
        async with _db() as connection:
            await persist_sealed_resolution(
                connection,
                run_id=run_id,
                owner_id=owner_id,
                observation=observation,
                resolved=resolved,
                timings_ms=timings_ms,
                provider_errors=sealed_provider_errors,
            )
            return jsonable_encoder(await _run_payload(connection, run_id))

    # v1.4 latency path: provider discovery and verified-learning hint lookup are
    # independent after vision, so run them concurrently.
    async def _load_learning_hints():
        async with _db() as connection:
            return await discover_learning_candidate_hints(
                connection,
                image.hashes,
                system_code=system_code,
            )

    async def _load_library_candidates():
        async with _db() as connection:
            return await reference_candidates(connection,observation)

    async def _load_provider_reference_hints():
        async with _db() as connection:
            return await discover_provider_reference_visual_hints(
                connection,
                image.hashes,
                system_code=system_code,
                language=observation.language,
            )

    storage_errors: list[dict[str, Any]] = []

    async def _load_storage_reference():
        # Fifth evidence lookup: exact, one game, capped, in-memory index only.
        # Any failure degrades to no storage-file candidates; the scan goes on.
        if not storage_reference_available(system_code):
            # Pokémon, One Piece and every game without a storage-file
            # catalogue: no connection is opened and nothing is read.
            return [], set()
        try:
            async with _db() as connection:
                if not await storage_profiles_writable(connection):
                    # Migration 20261201190000 is not applied: confirming a
                    # storage printing could not write its game profile, so
                    # saving the scan would be refused. Offer nothing from
                    # the storage catalogue (exactly as before WP-S) and say
                    # why; search and hand entry work as they always did.
                    storage_errors.append(storage_not_available_notice())
                    return [], set()
                printings = await r2_reference_candidates(
                    connection,
                    system_code=system_code,
                    card_number=observation.card_number,
                    set_code=observation.set_code,
                    name=observation.name_guess,
                    errors=storage_errors,
                )
                linked_ids: set = set()
                if printings:
                    try:
                        # A savepoint: if the link read fails, the printings
                        # found above are still offered for review.
                        async with connection.transaction():
                            linked_ids = await attach_catalogue_links(connection, printings)
                    except asyncpg.PostgresError as exc:
                        logger.warning("RECOGNITION_STORAGE_LINKS_UNAVAILABLE sqlstate=%s", exc.sqlstate)
                return printings, linked_ids
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("RECOGNITION_STORAGE_REFERENCE_FAILED type=%s", type(exc).__name__)
            storage_errors.append({"provider": "Storage catalogue",
                                   "reason": "STORAGE_CATALOGUE_UNAVAILABLE", "retryable": True})
            return [], set()

    # CardSight stopgap (recognition_cardsight.py): off unless switched on,
    # keyed, the game is covered and label provenance can be recorded. Runs
    # alongside our own evidence lookups; any failure means "no suggestion".
    cardsight_task = None
    cardsight_config = CardSightConfig.from_env()
    if cardsight_config.active and cardsight_covered(observation, cardsight_config):
        async with _db() as connection:
            assist_ready = await provenance_ready(connection)
        if assist_ready:
            cardsight_task = cardsight_start(image.data, observation, pool=request.app.state.db_pool)
        else:
            logger.warning("CARDSIGHT_SKIPPED reason=PROVENANCE_NOT_READY")

    (
        provider_result,
        learning_hints,
        library_items,
        provider_visual_hints,
        (storage_printings, storage_linked_ids),
    ) = await asyncio.gather(
        _timed(
            "provider_discovery",
            discover_provider_evidence(observation, cardtrader=cardtrader),
        ),
        _timed("learning_hints", _load_learning_hints()),
        _timed("reference_library", _load_library_candidates()),
        _timed("provider_reference_visual", _load_provider_reference_hints()),
        _timed("storage_reference", _load_storage_reference()),
    )
    provider_items = [
        dict(item)
        for item in provider_result.get("items", [])
        if isinstance(item, dict)
    ]
    provider_by_key = {
        (
            str(item.get("provider") or "").casefold(),
            str(item.get("provider_id") or ""),
        ): item
        for item in provider_items
        if item.get("provider") and item.get("provider_id")
    }
    for source_item in [*library_items, *provider_visual_hints]:
        item = dict(source_item)
        key = (
            str(item.get("provider") or "").casefold(),
            str(item.get("provider_id") or ""),
        )
        if not key[0] or not key[1]:
            continue
        if is_digital_pocket(item.get("provider"), item.get("system_code"),
                             item.get("language"), item.get("set_id"), item.get("set_name")):
            # TCG Pocket is digital only; never offered for a physical card.
            continue
        current = provider_by_key.get(key)
        if current is not None:
            indexed_visual = (
                item.get("visual_similarity_source") == "provider_reference_index"
                and item.get("visual_similarity") is not None
            )
            if indexed_visual and float(item.get("visual_similarity") or 0.0) > float(
                current.get("visual_similarity") or 0.0
            ):
                current["visual_similarity"] = float(item["visual_similarity"])
                current["visual_similarity_source"] = "provider_reference_index"
            if not current.get("image_url") and item.get("image_url"):
                current["image_url"] = item["image_url"]
            continue

        item.update(_provider_identity_fingerprint(observation,item))
        provider_items.append(item)
        provider_by_key[key] = item

    # A DON!! card is only offered DON!! cards (recognition_don_cards).
    provider_items = only_don_rows(observation, provider_items)
    visual_short_circuit = visual_work_short_circuit_reason(
        observation,
        inventory_context,
    )

    async def _load_candidates():
        async with _db() as connection:
            return await load_catalogue_candidates(
                connection,
                observation,
                provider_evidence=provider_items,
                learning_catalogue_ids=[
                    item["catalogue_id"] for item in learning_hints
                ],
                reference_catalogue_ids=[
                    item["catalogue_id"] for item in reference_hints
                ],
            )

    async def _enrich_candidates(candidates):
        attach_reference_candidate_hints(candidates, reference_hints)

        async def _attach_learning_visual():
            async with _db() as connection:
                await attach_learning_visual_evidence(
                    connection, image.hashes, candidates,
                )

        if visual_short_circuit:
            timings_ms["catalogue_visual"] = 0.0
            await _timed("learning_visual", _attach_learning_visual())
        else:
            await asyncio.gather(
                _timed("catalogue_visual", attach_visual_evidence(image.hashes, candidates)),
                _timed("learning_visual", _attach_learning_visual()),
            )

    async def _enrich_provider():
        if visual_short_circuit:
            timings_ms["provider_visual"] = 0.0
            timings_ms["storage_reference_visual"] = 0.0
        else:
            await asyncio.gather(
                _timed(
                    "provider_visual", attach_provider_visual_evidence(
                        image.hashes, provider_items, first=number_name_conflict(observation, provider_items)),
                ),
                _timed(
                    "storage_reference_visual",
                    attach_reference_visual_evidence(
                        image.hashes, storage_printings, errors=storage_errors,
                    ),
                ),
            )

    # Catalogue image checks start as soon as catalogue lookup completes, without
    # waiting for the independent provider-image branch. Resolve still waits for
    # every evidence source; no exact-print checks or candidates are skipped.
    candidates = await complete_visual_evidence(
        lambda: _timed("catalogue_lookup", _load_candidates()),
        _enrich_candidates,
        _enrich_provider,
    )

    if storage_linked_ids:
        # A confirmed storage-file card is offered once, through its printing,
        # so its finish is asked rather than taken from whichever copy was
        # confirmed first.
        candidates = [
            candidate for candidate in candidates
            if candidate.get("catalogue_id") not in storage_linked_ids
        ]

    resolve_started = time.perf_counter()
    resolved = resolve_candidates(
        observation,
        candidates,
        provider_evidence=provider_items,
        exact_threshold=settings.recognition_exact_threshold_bps / 10_000,
        min_margin=settings.recognition_min_margin_bps / 10_000,
        high_value_review_minor=settings.recognition_high_value_review_minor,
        inventory_context=inventory_context,
        reference_candidates=storage_printings,
    )
    timings_ms["resolve"] = round((time.perf_counter() - resolve_started) * 1000, 2)
    timings_ms["pipeline_before_persist"] = round(
        (time.perf_counter() - pipeline_started) * 1000,
        2,
    )

    combined = sorted(resolved["candidates"], key=candidate_display_order)
    combined, name_conflict = number_name_conflict_order(observation, combined)
    name_conflict = name_conflict or any(candidate.get("number_name_conflict") for candidate in combined)
    if name_conflict:
        # Offered first, never taken without a tap (recognition_auto_accept).
        resolved["risk_flags"] = [*(resolved.get("risk_flags") or []), NUMBER_NAME_CONFLICT]
        if resolved.get("decision") == "EXACT_CANDIDATE":
            resolved["decision"] = "NEEDS_REVIEW"
        resolved["reasons"] = [*(resolved.get("reasons") or []),
                               "The read name does not match the card with the read number; "
                               "that name's printings one character away are offered first."]
    if any(candidate.get("language_conflict") for candidate in combined):
        # 6 Dec 2026: the number and name agree with a printing in another language (never exact).
        resolved["risk_flags"] = [*(resolved.get("risk_flags") or []), "LANGUAGE_CONFLICT"]
        if resolved.get("decision") == "EXACT_CANDIDATE":
            resolved["decision"] = "NEEDS_REVIEW"
        resolved["reasons"] = [*(resolved.get("reasons") or []),
                               "The number and name match a printing in another language than the one read; "
                               "check the card's language before adding."]
    if korean_recognise_only(observation.language):
        # Owner, 6 Dec 2026: Korean cards are recognised only (named, never added). 7 Dec 2026, with
        # TCG_KOREAN_COLLECTION_ENABLED: kept in a collection as Korean, never sold, never priced.
        from .korean_collection import KOREAN_COLLECTION_ONLY, KOREAN_KEEP_NOT_SELL, enabled as korean_on  # noqa: PLC0415
        keep = korean_on(get_settings())
        resolved["risk_flags"] = [*(resolved.get("risk_flags") or []),
                                  KOREAN_COLLECTION_ONLY if keep else KOREAN_RECOGNISE_ONLY]
        if resolved.get("decision") == "EXACT_CANDIDATE":
            resolved["decision"] = "NEEDS_REVIEW"
        resolved["reasons"] = [*(resolved.get("reasons") or []), KOREAN_KEEP_NOT_SELL if keep else KOREAN_NOT_FOR_SALE]
    top = resolved.get("top")
    runner = resolved.get("runner_up")
    # The first suggestion's printings in the order the reader's description supports (never auto-accepted).
    # Event printing labels read from the official pictures (FINALIST / CHAMPION / ...), when known.
    try:
        async with _db() as connection:
            combined = await attach_event_labels(connection, combined)
    except Exception as exc:  # noqa: BLE001 - labels only refine the order and the display
        logger.warning("EVENT_LABELS_SKIPPED code=%s", type(exc).__name__)
    combined, printing_flags = order_by_description(observation, combined)
    if printing_flags:
        resolved["risk_flags"] = [*(resolved.get("risk_flags") or []),
                                  *[flag for flag in printing_flags if flag not in (resolved.get("risk_flags") or [])]]

    cardsight_suggestion = cardsight_marker = None
    if cardsight_task is not None:
        cardsight_outcome = await _timed("cardsight", await_cardsight(
            cardsight_task, cardsight_config.scan_wait_seconds))
        cardsight_suggestion, cardsight_marker = await build_cardsight_suggestion(
            cardsight_outcome, observation, combined[:25], owner_id=owner_id,
            connection_factory=_db, config=cardsight_config, run_id=run_id)

    # A clearly read number's printings are offered first (stored rank order).
    combined = exact_number_first(observation, combined)
    async with _db() as connection:
        current_owner = await _owner(connection)
        if current_owner["id"] != owner_id:
            raise HTTPException(
                status_code=409,
                detail="Owner context changed during recognition",
            )
        async with connection.transaction():
            for index, candidate in enumerate(combined[:25], start=1):
                await connection.execute(
                    """
                    insert into tcg.recognition_candidates(
                        run_id,candidate_key,source_kind,system_code,catalogue_id,
                        provider,provider_id,provider_language,rank,score,
                        hard_rejected,rejection_reasons,signals,candidate_snapshot
                    ) values(
                        $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,
                        $12::jsonb,$13::jsonb,$14::jsonb
                    )
                    """,
                    run_id,
                    str(candidate["candidate_key"]),
                    str(candidate["source_kind"]),
                    str(candidate["system_code"]),
                    candidate.get("catalogue_id"),
                    candidate.get("provider"),
                    candidate.get("provider_id"),
                    candidate.get("provider_language"),
                    index,
                    _decimal(candidate.get("score")),
                    bool(candidate.get("hard_rejected")),
                    json.dumps(candidate.get("rejection_reasons") or []),
                    json.dumps(candidate.get("signals") or {}),
                    json.dumps(candidate.get("candidate_snapshot") or {}, default=str),
                )

            await connection.execute(
                """
                update tcg.recognition_runs
                set status=$1,decision=$1,provider_evidence=$2::jsonb,
                    top_catalogue_id=$3,top_score=$4,runner_up_score=$5,
                    score_margin=$6,decision_reasons=$7::jsonb,
                    risk_flags=$8::jsonb,completed_at=clock_timestamp(),
                    updated_at=clock_timestamp(),version=version+1
                where id=$9 and owner_id=$10
                """,
                resolved["decision"],
                json.dumps(
                    {
                        "items": provider_items,
                        "errors": [*provider_result.get("errors", []), *storage_errors],
                        "storage_reference_printings": len(storage_printings),
                        "reference_index_hints": reference_hints,
                        "vision_telemetry": vision_telemetry,
                        "timings_ms": timings_ms,
                        "visual_short_circuit_reason": visual_short_circuit,
                        "reference_fingerprint_cache": "TTL_LRU_POSITIVE_ONLY",
                        "reference_downloads": downloads.to_dict(),
                        "db_connections_per_scan": db_connections,
                        "scan_capacity": capacity,
                        # Package 24-D: was an instant guess shown for this
                        # photo, and was it the card listed first (our own
                        # reference data only).
                        "instant_guess": quick_index.guess_agreement(
                            quick_index.recall_guess((user.user_id, image.sha256)),
                            next((item for item in combined if not item.get("hard_rejected")), None),
                        ),
                        # Only that CardSight was consulted and whether a
                        # suggestion was shown; never what it said.
                        **({"assist": cardsight_marker} if cardsight_marker else {}),
                    },
                    default=str,
                ),
                top.get("catalogue_id") if top else None,
                _decimal(top.get("score")) if top else None,
                _decimal(runner.get("score")) if runner else None,
                _decimal(resolved.get("margin")),
                json.dumps(resolved.get("reasons") or []),
                json.dumps(resolved.get("risk_flags") or []),
                run_id,
                owner_id,
            )
        if cardsight_suggestion is not None:
            CARDSIGHT_SUGGESTIONS.put(run_id, cardsight_suggestion)
        result = await _run_payload(connection, run_id)

    return jsonable_encoder(result)
