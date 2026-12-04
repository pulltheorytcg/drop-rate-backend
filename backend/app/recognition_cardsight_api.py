"""Founder-only CardSight checks: is the live connection working, and what does one test photo map to?

* ``GET  /api/v1/recognition/cardsight/health`` - one light authenticated call
  (``GET /health/auth``) plus the usage read (``GET /v1/subscription/``; neither
  is an identification). Reports reachable, key accepted, calls used this month
  against the allowance, breaker state, the switch, and whether a key is set
  (yes/no only; the key itself is never read out, logged or returned).
* ``POST /api/v1/recognition/cardsight/test-identify`` - identifies ONE uploaded
  test photo (one billed call, so it needs the confirm word) and shows
  CardSight's answer next to the reference printing it maps to. Nothing is
  stored: no scan row, no candidate, no feedback, no suggestion cache entry,
  nothing logged but a code. So it can never reach a training, evaluation,
  benchmark or replay export (those read only scan labels).

Both are platform-admin only.
"""
from __future__ import annotations

import dataclasses
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .access_control import require_platform_admin
from .auth import AuthenticatedUser, require_user
from .cardsight import DIAGNOSTICS, CardSightConfig, shared_client
from .db import user_connection
from .recognition_cardsight import crop_card_image, map_to_reference, provenance_ready
from .recognition_games import SYSTEM_BY_GAME
from .recognition_images import RecognitionImageError, decode_image_data_url
from .settings import get_settings

router = APIRouter(prefix="/api/v1/recognition/cardsight", tags=["recognition"])

class TestIdentifyRequest(BaseModel):
    confirm: Literal["CHECK_CARDSIGHT"]  # one billed CardSight call
    image_data_url: str = Field(min_length=100, max_length=12_000_000)
    game: str = Field(default="Pokemon", max_length=80)
    language: str = Field(default="Unknown", max_length=40)


def _connection(request: Request, user: AuthenticatedUser, **kwargs):
    return user_connection(request.app.state.db_pool, user.user_id, request.state.request_id, **kwargs)


@router.get("/health")
async def cardsight_health(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    async with _connection(request, user, readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        ready = await provenance_ready(connection)
    config = CardSightConfig.from_env()
    client = shared_client()
    probe = await client.probe(config)
    usage_read = False
    if config.api_key and probe.get("reachable"):
        # Read usage even while switched off, so the connection can be checked before switching on.
        usage_read = await client.check_usage(dataclasses.replace(config, enabled=True))
    status = client.status()
    return jsonable_encoder({
        "enabled": config.enabled,
        "key_present": bool(config.api_key),
        "active": config.active and ready,
        "label_provenance_ready": ready,
        "reachable": probe["reachable"],
        "key_accepted": probe["authenticated"],
        "http_status": probe["http_status"],
        "reason": probe["reason"],
        "usage_read": usage_read,
        "usage": {**status["allowance"], "allow_overage": config.allow_overage},
        "breaker": {"state": status["breaker"], "consecutive_failures": status["consecutive_failures"]},
        "games": list(config.games),
        "requests_per_second": config.requests_per_second,
        "timeout_seconds": config.timeout_seconds,
        # Plan 24-E: counts only, since the last restart (cardsight.Diagnostics).
        "diagnostics": DIAGNOSTICS.snapshot(),
    })


@router.post("/test-identify")
async def cardsight_test_identify(
    payload: TestIdentifyRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    async with _connection(request, user, readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
    config = CardSightConfig.from_env()
    if not config.api_key:
        raise HTTPException(status_code=409, detail="TCG_CARDSIGHT_API_KEY is not set")
    if SYSTEM_BY_GAME.get(payload.game) is None or payload.game not in config.games:
        raise HTTPException(status_code=422, detail=f"game must be one of {list(config.games)}")
    try:
        image = decode_image_data_url(payload.image_data_url,
                                      max_bytes=getattr(get_settings(), "recognition_max_image_bytes", 8_000_000))
    except RecognitionImageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        cropped, mime = crop_card_image(image.data)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail="The photo could not be prepared") from exc
    # A manual check works while the scanner switch is off; the allowance,
    # pacing and breaker rules still apply.
    outcome = await shared_client().identify(cropped, mime, dataclasses.replace(config, enabled=True),
                                             game=payload.game)
    card = outcome.card
    observation = type("Observation", (), {"game": payload.game, "language": payload.language,
                                           "object_type": "CARD"})()
    mapped = None
    if card is not None:
        async with _connection(request, user, readonly_snapshot=True) as connection:
            reference = await map_to_reference(connection, card, observation)
        if reference is not None:
            mapped = {key: reference.get(key) for key in ("provider", "provider_id", "system_code", "language",
                                                           "name", "set_name", "base_card_id", "rarity", "finish")}
    return jsonable_encoder({
        "stored": False,
        "status": outcome.status,
        "reason": outcome.reason,
        "attempts": outcome.attempts,
        "cardsight": None if card is None else {
            "name": card.name, "number": card.number, "set_name": card.set_name,
            "release_name": card.release_name, "language": card.language_iso,
            "confidence": card.confidence, "parallel": card.parallel_name or None},
        "mapped_reference_printing": mapped,
        "note": "Shown once and not stored. Not used for training, testing or measuring any model.",
    })

