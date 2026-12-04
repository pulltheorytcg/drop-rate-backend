"""Founder routes for the stored picture index (plan 24-C step 3).

POST /api/v1/recognition/reference-fingerprints/index starts one bounded run in
the background (confirm word required; one run at a time) and answers at once.
GET  /api/v1/recognition/reference-fingerprints/status reads coverage per game
and language, failures by reason, table size and the last runs.
Platform admin only. Writes only the fingerprint table and the run receipt.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .reference_fingerprint_index import (
    CONFIRMATION, DEFAULT_MAX_ROWS, DEFAULT_TIME_BUDGET_SECONDS, MAX_ROWS_LIMIT,
    MAX_TIME_BUDGET_SECONDS, index_status, run_index,
)

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/recognition/reference-fingerprints",
    tags=["reference-fingerprint-index"],
    dependencies=[Depends(require_platform_admin_request)],
)

_RUNNING: dict[str, asyncio.Task] = {}


class IndexRunRequest(BaseModel):
    confirm: Literal["INDEX_REFERENCE_PICTURES"]
    resume: bool = True
    max_rows: int = Field(default=DEFAULT_MAX_ROWS, ge=1, le=MAX_ROWS_LIMIT)
    time_budget_seconds: float = Field(default=DEFAULT_TIME_BUDGET_SECONDS, ge=10, le=MAX_TIME_BUDGET_SECONDS)
    system_code: str | None = Field(default=None, max_length=60, pattern=r"^[A-Z0-9_]+$")
    language: str | None = Field(default=None, max_length=40)


@router.get("/status")
async def reference_fingerprint_status(
    request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        status = await index_status(connection)
    task = _RUNNING.get("index")
    status["running_in_this_process"] = bool(task and not task.done())
    return jsonable_encoder(status)


@router.post("/index", status_code=202)
async def reference_fingerprint_index(
    payload: IndexRunRequest, request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    assert payload.confirm == CONFIRMATION
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
    task = _RUNNING.get("index")
    if task and not task.done():
        raise HTTPException(409, "A picture index run is already going. Read the status route for progress.")
    pool = request.app.state.db_pool

    async def run():
        try:
            report = await run_index(pool, user.user_id, resume=payload.resume, max_rows=payload.max_rows,
                                     time_budget_seconds=payload.time_budget_seconds,
                                     system_code=payload.system_code, language=payload.language)
            log.warning("REFERENCE_FINGERPRINT_INDEX_RUN status=%s indexed=%s stopped=%s",
                        report.get("status"), report.get("indexed"), report.get("stopped"))
        except Exception as exc:  # recorded on the receipt by run_index; never crash the app
            log.error("REFERENCE_FINGERPRINT_INDEX_TASK_FAILED type=%s", type(exc).__name__)

    _RUNNING["index"] = asyncio.create_task(run())
    return {"started": True, "resume": payload.resume, "max_rows": payload.max_rows,
            "time_budget_seconds": payload.time_budget_seconds,
            "system_code": payload.system_code, "language": payload.language,
            "progress": "GET /api/v1/recognition/reference-fingerprints/status"}
