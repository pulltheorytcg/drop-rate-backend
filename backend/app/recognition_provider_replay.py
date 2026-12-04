"""Founder-only Claude replay of kept scan photos, side by side with the stored OpenAI readings.

Two routes, platform admins only:

* ``POST /api/v1/recognition/provider-replay/plan`` - dry run. Counts the kept
  scan photos, how many carry a policy-allowed label, and estimates the cost of
  reading them with each Claude model. No AI call, nothing written.
* ``POST /api/v1/recognition/provider-replay/run`` - paid. Needs the confirm
  word ``RUN_CLAUDE_REPLAY`` and hard caps: at most ``HARD_MAX_PHOTOS`` photos
  and ``HARD_MAX_SPEND_USD`` per call, and a time budget (a long set is
  finished by calling again with ``skipped`` from the answer).

Modes:

* ``agreement`` - every kept photo: does Claude read the same game, number,
  name, language and set as the stored OpenAI reading of the same photo?
* ``scored`` - only photos whose seller label passes the label policy
  (``recognition_label_policy``: never CardSight-accepted, never an automatic
  accept). Each reading is scored against the labelled card, and both readings
  (Claude and the stored OpenAI one) are put through the same text-only
  catalogue matcher (``load_catalogue_candidates`` + ``resolve_candidates``,
  no pictures or provider lookups) for "right first suggestion" and "top three".

Per model the report gives the field results, failures by kind, p50/p95 total
time, time to first token and to the identity fields, the token split (input,
cached input, cache writes, output, thinking) and the cost per scan worked out
from the API's own usage numbers. The stored OpenAI timings and tokens for the
same photos are reported alongside.

Safety: platform admins only; never in CI; reads the database in a read-only
snapshot; never writes to scans, labels or settings; one run at a time; an
audit row is written before any paid call and another at the end.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import statistics
import time
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .language import clean_language
from .ownership import current_owner
from .quick_sell import SELLER_CONFIRMATION_OUTCOMES
from .recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes
from .recognition_cardsight import provenance_ready
from .recognition_engine import candidate_display_order, load_catalogue_candidates, resolve_candidates
from .recognition_games import SYSTEM_BY_GAME
from .recognition_label_policy import training_label_sql
from .recognition_vision import OBSERVATION_SCHEMA, VISION_INSTRUCTIONS, RecognitionObservation, RecognitionVisionError
from .recognition_vision_anthropic import AnthropicRecognitionVisionClient
from .recognition_vision_benchmark import _compact, _number_matches, photo_data_url_from_bytes
from .settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/recognition/provider-replay", tags=["recognition-provider-replay"])

CONFIRM_WORD = "RUN_CLAUDE_REPLAY"
MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5")
HARD_MAX_PHOTOS = 120
HARD_MAX_SPEND_USD = 10.0
TIME_BUDGET_SECONDS = 90.0
ESTIMATED_CALL_SECONDS = 15.0
MAX_CONCURRENCY = 4
CI_VARIABLES = ("CI", "GITHUB_ACTIONS")
GAME_BY_SYSTEM = {system: game for game, system in SYSTEM_BY_GAME.items()}

# USD per million tokens (Claude API list prices, 4 Dec 2026; prompts under
# 100K tokens). Thinking tokens are billed as output. Cache writes are the
# 5-minute rate. Used only to turn the API's usage numbers into money.
PRICES_USD_PER_MTOK: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write": 2.50},
}
# Estimates for the dry run only (the real cost comes from usage).
_PROMPT_CHARS_PER_TOKEN = 3.5
_IMAGE_PIXELS_PER_TOKEN = 784  # about one token per 28x28 patch
_MAX_IMAGE_TOKENS = 4784
_DEFAULT_OUTPUT_TOKENS = 1000

AUDIT_ENTITY = "RECOGNITION_BENCHMARK"
AUDIT_STARTED = "RECOGNITION_CLAUDE_REPLAY_STARTED"
AUDIT_FINISHED = "RECOGNITION_CLAUDE_REPLAY_FINISHED"
AUDIT_NOTES = {
    AUDIT_STARTED: "Claude replay of kept scan photos started by a platform admin (paid AI calls follow).",
    AUDIT_FINISHED: "Claude replay finished; nothing was saved to scans, labels or settings.",
}
AUDIT_SQL = """
insert into tcg.marketplace_audit_events(
  owner_id,actor_user_id,action,entity_type,entity_id,old_values,new_values,notes
) values ($1,$2,$3,$4,$5,null,$6::jsonb,$7)
"""

_RUN_LOCK = asyncio.Lock()
_now = time.monotonic

# Kept photos with the stored OpenAI reading and the latest seller label.
PHOTOS_SQL = """
select k.run_id,k.object_key,k.sha256,k.size_bytes,k.created_at as kept_at,
       r.source_width,r.source_height,r.status,r.ai_model,r.ai_observation,
       r.provider_evidence->'vision_telemetry' as vision_telemetry,
       lab.outcome as label_outcome,
       case when lab.outcome=any($1::text[]) and {label_filter} then lab.selected_catalogue_id end as label_catalogue_id,
       cp.name as label_name,cp.card_number as label_card_number,cp.language as label_language,
       cp.set_name as label_set_name,pr.system_code as label_system_code
from tcg.recognition_scan_photos k
join tcg.recognition_runs r on r.id=k.run_id and r.owner_id=k.owner_id and r.source_image_sha256=k.sha256
left join lateral (
    select f.outcome,f.selected_catalogue_id{label_column}
    from tcg.recognition_feedback f
    where f.run_id=r.id
    order by f.created_at desc,f.id desc
    limit 1
) lab on true
left join tcg.catalogue_products cp
  on cp.id=(case when lab.outcome=any($1::text[]) and {label_filter} then lab.selected_catalogue_id end)
 and cp.product_type='CARD'
left join tcg.catalogue_product_profiles pr on pr.catalogue_id=cp.id
where k.deleted_at is null
order by k.created_at desc,k.run_id
"""


def photos_sql(provenance: bool) -> str:
    if provenance:
        return (PHOTOS_SQL.replace("{label_column}", ",f.label_provenance")
                .replace("{label_filter}", training_label_sql("lab")))
    return PHOTOS_SQL.replace("{label_column}", "").replace("{label_filter}", "true")


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def has_label(row: Any) -> bool:
    return bool(row.get("label_catalogue_id") and row.get("label_card_number")
                and row.get("label_system_code") in GAME_BY_SYSTEM)


# --- Cost ---------------------------------------------------------------------------

def usage_cost_usd(model: str, telemetry: Any) -> float | None:
    """Cost of one reading from the API's own usage numbers."""
    price = PRICES_USD_PER_MTOK.get(model)
    if price is None or getattr(telemetry, "input_tokens", None) is None:
        return None
    cached = int(getattr(telemetry, "cached_input_tokens", None) or 0)
    written = int(getattr(telemetry, "cache_creation_input_tokens", None) or 0)
    uncached = int(telemetry.input_tokens) - cached - written
    output = int(getattr(telemetry, "output_tokens", None) or 0)
    return (uncached * price["input"] + cached * price["cache_read"] + written * price["cache_write"]
            + output * price["output"]) / 1_000_000


def prompt_tokens_estimate() -> int:
    text = VISION_INSTRUCTIONS + json.dumps(OBSERVATION_SCHEMA)
    return int(len(text) / _PROMPT_CHARS_PER_TOKEN)


def image_tokens_estimate(width: Any, height: Any) -> int:
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        return _MAX_IMAGE_TOKENS
    scale = min(1.0, 1500 / max(w, h, 1))  # the scanner sends at most 1500 px
    return min(_MAX_IMAGE_TOKENS, int((w * scale) * (h * scale) / _IMAGE_PIXELS_PER_TOKEN) + 1)


def call_estimate_usd(model: str, row: Any, *, cached_prefix: bool) -> float:
    """Upper-end estimate of one reading (used for the dry run and the spend cap)."""
    price = PRICES_USD_PER_MTOK[model]
    prefix = prompt_tokens_estimate()
    image = image_tokens_estimate(row.get("source_width"), row.get("source_height"))
    stored = _json(row.get("vision_telemetry")) or {}
    output = max(int(stored.get("output_tokens") or 0), _DEFAULT_OUTPUT_TOKENS) * 2  # thinking may differ: x2
    prefix_price = price["cache_read"] if cached_prefix else price["cache_write"]
    return (prefix * prefix_price + image * price["input"] + output * price["output"]) / 1_000_000


# --- Comparing readings --------------------------------------------------------------

FIELDS = ("game", "card_number", "name", "language", "set")


def _name_equal(a: dict, b: dict) -> bool:
    names_a = {_compact(a.get("name_guess")), _compact(a.get("name_english_guess"))} - {""}
    names_b = {_compact(b.get("name_guess")), _compact(b.get("name_english_guess"))} - {""}
    return bool(names_a & names_b)


def _set_equal(a: dict, b: dict) -> bool | None:
    code_a, code_b = _compact(a.get("set_code")), _compact(b.get("set_code"))
    name_a, name_b = _compact(a.get("set_name_guess")), _compact(b.get("set_name_guess"))
    if code_a and code_b:
        return code_a == code_b
    if name_a and name_b:
        return name_a == name_b or name_a in name_b or name_b in name_a
    return None if not (code_a or code_b or name_a or name_b) else False


def agreement(claude: dict, openai: dict | None) -> dict[str, bool | None]:
    """Field-by-field agreement of two readings of the same photo."""
    if not openai:
        return {field: None for field in FIELDS}
    return {
        "game": claude.get("game") == openai.get("game"),
        "card_number": _number_matches(openai.get("card_number") or "", claude.get("card_number") or "")
        or (not openai.get("card_number") and not claude.get("card_number")),
        "name": _name_equal(claude, openai),
        "language": claude.get("language") == openai.get("language"),
        "set": _set_equal(claude, openai),
    }


def label_checks(reading: dict, row: Any) -> dict[str, bool | None]:
    """A reading against the policy-allowed seller label."""
    name = _compact(row.get("label_name"))
    names = {_compact(reading.get("name_guess")), _compact(reading.get("name_english_guess"))} - {""}
    language = clean_language(row.get("label_language")) or ""
    set_name = _compact(row.get("label_set_name"))
    reading_set = _compact(reading.get("set_name_guess"))
    return {
        "game": reading.get("game") == GAME_BY_SYSTEM.get(row.get("label_system_code")),
        "card_number": _number_matches(str(row.get("label_card_number") or ""), reading.get("card_number") or ""),
        "name": (name in names or any(name and name in item for item in names)) if name else None,
        "language": (reading.get("language") == language) if language else None,
        "set": (bool(reading_set) and (reading_set in set_name or set_name in reading_set)) if set_name else None,
    }


async def text_match_rank(connection: Any, observation: RecognitionObservation, label_catalogue_id: Any,
                          settings: Any) -> int | None:
    """Rank (1-based) of the labelled card in the text-only catalogue match of a reading; None if absent."""
    candidates = await load_catalogue_candidates(connection, observation)
    resolved = resolve_candidates(
        observation, candidates, provider_evidence=[],
        exact_threshold=settings.recognition_exact_threshold_bps / 10_000,
        min_margin=settings.recognition_min_margin_bps / 10_000,
        high_value_review_minor=settings.recognition_high_value_review_minor,
    )
    ordered = sorted(resolved.get("candidates") or [], key=candidate_display_order)
    for index, candidate in enumerate(ordered, start=1):
        if str(candidate.get("catalogue_id")) == str(label_catalogue_id):
            return index
    return None


# --- Summaries -------------------------------------------------------------------------

def _pct(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))], 1)


def _rate(rows: list[dict], key: str, field: str) -> float | None:
    values = [row[key][field] for row in rows if row.get(key) and row[key].get(field) is not None]
    return round(sum(values) / len(values), 4) if values else None


def summarize_model(rows: list[dict]) -> dict[str, Any]:
    read = [row for row in rows if not row.get("error")]
    failures: dict[str, int] = {}
    for row in rows:
        if row.get("error"):
            failures[row["error_kind"]] = failures.get(row["error_kind"], 0) + 1
    ranked = [row for row in read if "rank" in row]

    def times(field: str) -> dict[str, float | None]:
        values = [row[field] for row in read if row.get(field) is not None]
        return {"p50": _pct(values, 0.5), "p95": _pct(values, 0.95)}

    def tokens(field: str) -> dict[str, Any]:
        values = [row["tokens"][field] for row in read if row["tokens"].get(field) is not None]
        return {"total": sum(values), "mean": round(statistics.fmean(values), 1) if values else None}

    costs = [row["cost_usd"] for row in read if row.get("cost_usd") is not None]
    return {
        "photos": len(rows),
        "read": len(read),
        "failures": failures,
        "agreement_with_openai": {field: _rate(read, "agreement", field) for field in FIELDS},
        "all_fields_agree_rate": (round(sum(1 for row in read if row.get("agreement") and all(
            value is not False for value in row["agreement"].values())) / len(read), 4) if read else None),
        "label_accuracy": {field: _rate(read, "label_checks", field) for field in FIELDS},
        "first_suggestion_right": (round(sum(1 for row in ranked if row["rank"] == 1) / len(ranked), 4)
                                   if ranked else None),
        "top_three_right": (round(sum(1 for row in ranked if row["rank"] and row["rank"] <= 3) / len(ranked), 4)
                            if ranked else None),
        "request_ms": times("request_ms"),
        "first_token_ms": times("first_token_ms"),
        "identity_fields_ms": times("identity_fields_ms"),
        "tokens": {field: tokens(field) for field in
                   ("input", "cached_input", "cache_write", "output", "thinking")},
        "cost_usd": {"total": round(sum(costs), 4), "per_scan": round(statistics.fmean(costs), 5) if costs else None},
    }


def openai_baseline(rows: list[Any]) -> dict[str, Any]:
    """The stored OpenAI timings and tokens for the same photos."""
    telemetry = [_json(row.get("vision_telemetry")) or {} for row in rows]
    request = [float(item["request_ms"]) for item in telemetry if item.get("request_ms") is not None]

    def mean(field: str) -> float | None:
        values = [int(item[field]) for item in telemetry if item.get(field) is not None]
        return round(statistics.fmean(values), 1) if values else None

    return {
        "photos": len(rows),
        "failed_scans": sum(1 for row in rows if row.get("status") == "FAILED"),
        "models": sorted({str(row.get("ai_model")) for row in rows if row.get("ai_model")}),
        "request_ms": {"p50": _pct(request, 0.5), "p95": _pct(request, 0.95)},
        "tokens_mean": {"input": mean("input_tokens"), "cached_input": mean("cached_input_tokens"),
                        "output": mean("output_tokens"), "thinking": mean("reasoning_tokens")},
        "note": "From the scans' stored telemetry: one non-streamed call, so there is no first-token time.",
    }


# --- Routes -----------------------------------------------------------------------------

class ReplayPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["agreement", "scored"] = "agreement"
    models: list[Literal[MODELS]] = Field(default_factory=lambda: list(MODELS), min_length=1)  # type: ignore[valid-type]
    max_photos: int = Field(default=HARD_MAX_PHOTOS, ge=1, le=HARD_MAX_PHOTOS)


class ReplayRun(ReplayPlan):
    confirm: Literal["RUN_CLAUDE_REPLAY"]
    max_spend_usd: float = Field(gt=0, le=HARD_MAX_SPEND_USD)
    # Pin the photos (for example the ``skipped`` list of a previous call).
    run_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=HARD_MAX_PHOTOS)
    concurrency: int = Field(default=2, ge=1, le=MAX_CONCURRENCY)
    effort: Literal["low", "medium", "high"] | None = None
    thinking: Literal["default", "off"] = "default"


async def _load_photos(request: Request, user: AuthenticatedUser) -> list[dict[str, Any]]:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        sql = photos_sql(await provenance_ready(connection))
        return [dict(row) for row in await connection.fetch(sql, sorted(SELLER_CONFIRMATION_OUTCOMES))]


def _choose(rows: list[dict], mode: str, limit: int, run_ids: list[UUID] | None) -> list[dict]:
    pool = [row for row in rows if has_label(row)] if mode == "scored" else rows
    if run_ids:
        wanted = {str(value) for value in run_ids}
        pool = [row for row in pool if str(row["run_id"]) in wanted]
    return pool[:limit]


def _estimate(models: list[str], rows: list[dict]) -> dict[str, Any]:
    per_model = {}
    for model in models:
        cold = sum(call_estimate_usd(model, row, cached_prefix=index == 0) for index, row in enumerate(rows))
        per_model[model] = {"estimated_usd": round(cold, 4),
                            "estimated_per_scan_usd": round(cold / len(rows), 5) if rows else None}
    return {"per_model": per_model, "total_estimated_usd": round(sum(v["estimated_usd"] for v in per_model.values()), 4),
            "basis": "Instructions as a cached prefix, the photo at about one token per 28x28 pixels (at most "
                     "1500 px), and twice the stored OpenAI answer length as an upper end for the reply."}


@router.post("/plan", dependencies=[Depends(require_platform_admin_request)])
async def replay_plan(payload: ReplayPlan, request: Request,
                      user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: photo counts and estimated cost. No AI call, nothing written."""
    settings = get_settings()
    rows = await _load_photos(request, user)
    chosen = _choose(rows, payload.mode, payload.max_photos, None)
    labelled = sum(1 for row in rows if has_label(row))
    per_game: dict[str, int] = {}
    for row in rows:
        game = (_json(row.get("ai_observation")) or {}).get("game") or "Unknown"
        per_game[game] = per_game.get(game, 0) + 1
    return jsonable_encoder({
        "mode": payload.mode,
        "models": payload.models,
        "kept_photos": len(rows),
        "kept_photos_per_openai_game": per_game,
        "with_policy_label": labelled,
        "scored_mode_available": labelled > 0,
        "photos_planned": len(chosen),
        "estimate": _estimate(payload.models, chosen),
        "key_configured": bool(str(getattr(settings, "anthropic_api_key", None) or "").strip()),
        "caps": {"max_photos": HARD_MAX_PHOTOS, "max_spend_usd": HARD_MAX_SPEND_USD,
                 "time_budget_seconds": TIME_BUDGET_SECONDS, "confirm_word": CONFIRM_WORD},
        "label_rule": "Scored mode uses only seller labels the label policy allows "
                      "(never CardSight-accepted, never automatic accepts).",
    })


async def _audit(request: Request, user: AuthenticatedUser, action: str, replay_id: UUID,
                 values: dict[str, Any]) -> None:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        owner = await current_owner(connection)
        new_values = {**jsonable_encoder(values), "request_id": str(request.state.request_id)}
        await connection.execute(AUDIT_SQL, owner["id"], user.user_id, action, AUDIT_ENTITY, replay_id,
                                 json.dumps(new_values), AUDIT_NOTES[action])


def reader_for(model: str, settings: Any, effort: str | None, thinking: str) -> Any:
    """The Claude card reader for one model. Tests replace this."""
    return AnthropicRecognitionVisionClient(
        api_key=str(settings.anthropic_api_key), model=model, effort=effort, thinking=thinking,
        max_output_tokens=getattr(settings, "recognition_anthropic_max_tokens", 6000),
    )


@router.post("/run", dependencies=[Depends(require_platform_admin_request)])
async def replay_run(payload: ReplayRun, request: Request,
                     user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read kept photos with each chosen Claude model (paid AI calls, capped)."""
    ci = [name for name in CI_VARIABLES if str(os.environ.get(name, "")).strip()]
    if ci:
        raise HTTPException(409, f"The Claude replay never runs in CI ({', '.join(ci)} is set).")
    settings = get_settings()
    if not str(getattr(settings, "anthropic_api_key", None) or "").strip():
        raise HTTPException(409, "The Claude API key is not configured on this service.")
    if payload.thinking == "off":
        # Same rule as the reader: refuse before anything is paid for.
        for model in payload.models:
            try:
                reader_for(model, settings, payload.effort, payload.thinking)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
    if _RUN_LOCK.locked():
        raise HTTPException(409, "A Claude replay is already running. Wait for it to finish.")
    async with _RUN_LOCK:
        return await _run(request, user, payload, settings)


def _error_kind(exc: RecognitionVisionError) -> str:
    if getattr(exc, "limit_kind", None):
        return str(exc.limit_kind)
    if exc.status_code and exc.status_code >= 500:
        return "PROVIDER_UNAVAILABLE"
    if "timed out" in exc.detail:
        return "TIMEOUT"
    if "declined" in exc.detail:
        return "REFUSED"
    if "schema" in exc.detail or "no structured" in exc.detail:
        return "BAD_REPLY"
    if exc.status_code:
        return f"REJECTED_{exc.status_code}"
    return "REQUEST_FAILED"


async def _run(request: Request, user: AuthenticatedUser, payload: ReplayRun, settings: Any) -> dict:
    notes: list[str] = []
    rows = await _load_photos(request, user)
    chosen = _choose(rows, payload.mode, payload.max_photos, payload.run_ids)
    if not chosen:
        raise HTTPException(409, "No kept photos with a policy-allowed label yet; use agreement mode."
                            if payload.mode == "scored" else "No kept scan photos are available.")
    replay_id = uuid4()
    run_ids = [str(row["run_id"]) for row in chosen]
    estimate = _estimate(payload.models, chosen)
    await _audit(request, user, AUDIT_STARTED, replay_id, {
        "mode": payload.mode, "models": payload.models, "photos_planned": len(chosen), "run_ids": run_ids,
        "max_spend_usd": payload.max_spend_usd, "estimate": estimate,
        "effort": payload.effort, "thinking": payload.thinking})

    tasks = [(model, row) for row in chosen for model in payload.models]
    readers = {model: reader_for(model, settings, payload.effort, payload.thinking) for model in payload.models}
    results: dict[str, list[dict]] = {model: [] for model in payload.models}
    photo_cache: dict[str, str | Exception] = {}
    photo_locks: dict[str, asyncio.Lock] = {str(row["run_id"]): asyncio.Lock() for row in chosen}
    spent = 0.0
    reserved = 0.0
    stopped_for_spend = False
    durations: list[float] = []
    started = _now()
    deadline = started + TIME_BUDGET_SECONDS
    queue = list(tasks)
    skipped: list[tuple[str, str]] = []

    async def photo(row: dict) -> str:
        key = str(row["run_id"])
        async with photo_locks[key]:
            if key not in photo_cache:
                try:
                    data = await read_kept_photo_bytes(row["object_key"], row["sha256"], row["size_bytes"])
                    photo_cache[key] = await asyncio.to_thread(photo_data_url_from_bytes, data)
                except (PhotoUnavailable, OSError, ValueError) as exc:
                    photo_cache[key] = exc
        value = photo_cache[key]
        if isinstance(value, Exception):
            raise value
        return value

    async def one(model: str, row: dict) -> dict:
        run_id = str(row["run_id"])
        base = {"run_id": run_id, "openai_game": (_json(row.get("ai_observation")) or {}).get("game")}
        try:
            image = await photo(row)
        except (PhotoUnavailable, OSError, ValueError) as exc:
            return {**base, "error": str(exc) or type(exc).__name__, "error_kind": "PHOTO_UNAVAILABLE"}
        try:
            result = await readers[model].observe_with_telemetry(image)
        except RecognitionVisionError as exc:
            return {**base, "error": exc.detail, "error_kind": _error_kind(exc), "http_status": exc.status_code}
        except Exception as exc:  # noqa: BLE001 - one bad reading must not lose the others
            log.warning("CLAUDE_REPLAY_READ_FAILED run_id=%s type=%s", run_id, type(exc).__name__)
            return {**base, "error": type(exc).__name__, "error_kind": "READ_FAILED"}
        reading = result.observation.model_dump(mode="json")
        t = result.telemetry
        openai_reading = _json(row.get("ai_observation"))
        out: dict[str, Any] = {
            **base,
            "error": None,
            "claude": {key: reading.get(key) for key in ("game", "card_number", "name_guess", "name_english_guess",
                                                         "language", "set_code", "set_name_guess")},
            "openai": ({key: openai_reading.get(key) for key in ("game", "card_number", "name_guess", "language",
                                                                 "set_code", "set_name_guess")}
                       if openai_reading else None),
            "agreement": agreement(reading, openai_reading),
            "request_ms": t.request_ms,
            "first_token_ms": t.first_token_ms,
            "identity_fields_ms": t.identity_fields_ms,
            "tokens": {
                "input": t.input_tokens, "cached_input": t.cached_input_tokens,
                "cache_write": t.cache_creation_input_tokens, "output": t.output_tokens, "thinking": t.reasoning_tokens,
            },
            "cost_usd": usage_cost_usd(model, t),
            "response_model": t.response_model,
        }
        if has_label(row):
            out["label_checks"] = label_checks(reading, row)
            out["openai_label_checks"] = label_checks(openai_reading, row) if openai_reading else None
            try:
                async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                                           readonly_snapshot=True) as connection:
                    out["rank"] = await text_match_rank(connection, result.observation,
                                                        row["label_catalogue_id"], settings)
                    if openai_reading:
                        out["openai_rank"] = await text_match_rank(
                            connection, RecognitionObservation.model_validate(openai_reading),
                            row["label_catalogue_id"], settings)
            except Exception as exc:  # noqa: BLE001 - the reading is still reported
                log.warning("CLAUDE_REPLAY_MATCH_FAILED run_id=%s type=%s", run_id, type(exc).__name__)
                out["match_error"] = type(exc).__name__
        return out

    async def worker() -> None:
        nonlocal spent, reserved, stopped_for_spend
        while queue:
            estimate_seconds = statistics.fmean(durations) if durations else ESTIMATED_CALL_SECONDS
            if deadline - _now() < estimate_seconds:
                return
            model, row = queue[0]
            cost_estimate = call_estimate_usd(model, row, cached_prefix=bool(results[model]))
            if spent + reserved + cost_estimate > payload.max_spend_usd:
                stopped_for_spend = True
                return
            queue.pop(0)
            reserved += cost_estimate
            began = _now()
            try:
                outcome = await one(model, row)
            finally:
                reserved -= cost_estimate
            spent += outcome.get("cost_usd") or 0.0
            results[model].append(outcome)
            durations.append(_now() - began)

    await asyncio.gather(*(worker() for _ in range(payload.concurrency)))
    skipped = [(model, str(row["run_id"])) for model, row in queue]
    if skipped:
        reason = "spend cap" if stopped_for_spend else f"{int(TIME_BUDGET_SECONDS)}-second budget"
        notes.append(f"Stopped at the {reason}: {len(skipped)} reading(s) not made (not charged). "
                     "Call again with run_ids set to 'skipped_run_ids' to finish the set.")
    summaries = {model: summarize_model(results[model]) for model in payload.models}
    read_ids = {row["run_id"] for model in payload.models for row in results[model]}
    baseline_rows = [row for row in chosen if str(row["run_id"]) in read_ids]
    openai_labelled = [row for row in baseline_rows if has_label(row)]
    report = {
        "replay_id": str(replay_id),
        "mode": payload.mode,
        "models": payload.models,
        "effort": payload.effort,
        "thinking": payload.thinking,
        "photos_planned": len(chosen),
        "estimate": estimate,
        "spent_usd": round(spent, 4),
        "max_spend_usd": payload.max_spend_usd,
        "wall_clock_ms": round((_now() - started) * 1000, 1),
        "summary": summaries,
        "openai_stored": openai_baseline(baseline_rows),
        "openai_label_accuracy": ({field: _rate([{"c": label_checks(_json(r.get("ai_observation")) or {}, r)}
                                                 for r in openai_labelled], "c", field) for field in FIELDS}
                                  if openai_labelled else None),
        "skipped_run_ids": sorted({run_id for _, run_id in skipped}),
        "photos": results,
        "notes": notes,
        "note": "Vision step only. Suggestions use the text-only catalogue matcher for both readings "
                "(no pictures, no provider lookups). Nothing was saved to scans, labels or settings.",
    }
    try:
        await _audit(request, user, AUDIT_FINISHED, replay_id, {
            "mode": payload.mode, "models": payload.models, "spent_usd": report["spent_usd"],
            "readings": {model: len(rows) for model, rows in results.items()}, "skipped": len(skipped),
            "summary": summaries})
        report["audit_recorded"] = True
    except Exception as exc:  # noqa: BLE001 - the paid readings are still returned
        log.error("CLAUDE_REPLAY_AUDIT_FAILED replay_id=%s type=%s", replay_id, type(exc).__name__)
        report["audit_recorded"] = False
    log.info("CLAUDE_REPLAY_DONE replay_id=%s spent_usd=%.4f skipped=%s", replay_id, spent, len(skipped))
    return jsonable_encoder(report)
