"""Scanner client telemetry (video review 4 Dec 2026, item F).

The 4 Dec recording showed the camera view black for about 26 s, "Start
camera" appearing mid-session and blank thumbnails, and nothing on the server
could say why. The scanner now sends a fixed list of events per session:

* ``CAMERA_STARTED`` / ``CAMERA_STOPPED`` (reason: page_hidden, track_ended,
  permission, error, closed, user, reopen)
* ``CAMERA_NO_FRAMES`` (the picture stopped arriving for ``seconds``) and
  ``CAMERA_FRAMES_RESUMED`` (after ``seconds``)
* ``THUMB_BLANK`` (kind: photo or reference) when a thumbnail picture fails

No images, no user or owner id: only a random key the scanner makes per
session, its device class and app version. Rows are purged after 30 days
(migration 20261204230000). Founders read a summary.
"""
from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

EVENTS = ("CAMERA_STARTED", "CAMERA_STOPPED", "CAMERA_NO_FRAMES", "CAMERA_FRAMES_RESUMED", "THUMB_BLANK",
          "SETTINGS_FAILED")    # 8 Dec 2026: /recognition/status did not load; the scanner runs on defaults


class ScannerEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: Literal["CAMERA_STARTED", "CAMERA_STOPPED", "CAMERA_NO_FRAMES", "CAMERA_FRAMES_RESUMED", "THUMB_BLANK",
                   "SETTINGS_FAILED"]
    at_ms: int = Field(ge=0, le=86_400_000)
    reason: Literal["page_hidden", "track_ended", "permission", "error", "closed", "user", "reopen",
                    "http_4xx", "http_5xx", "network"] | None = None
    seconds: int | None = Field(default=None, ge=0, le=3600)
    kind: Literal["photo", "reference"] | None = None


class ScannerEventBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session: UUID
    device_class: Literal["phone", "tablet", "desktop", "unknown"] = "unknown"
    app_version: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9._:-]+$")
    events: list[ScannerEvent] = Field(min_length=1, max_length=50)


INSERT_SQL = """insert into tcg.scanner_client_events(session_key,event,reason,seconds,kind,at_ms,device_class,app_version)
select $1,e.event,e.reason,e.seconds,e.kind,e.at_ms,$2,$3
from unnest($4::text[],$5::text[],$6::int[],$7::text[],$8::int[]) as e(event,reason,seconds,kind,at_ms)"""

SUMMARY_SQL = """select event,reason,kind,device_class,count(*)::int as events,count(distinct session_key)::int as sessions,
       max(seconds) as max_seconds
from tcg.scanner_client_events
where created_at >= now() - make_interval(hours => $1)
group by 1,2,3,4 order by events desc limit 200"""

router = APIRouter(tags=["scanner"])


@router.post("/api/v1/scanner/events", status_code=202)
async def record_scanner_events(payload: ScannerEventBatch, request: Request,
                                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Keep a batch of scanner events. Never blocks scanning: failures are the caller's to ignore."""
    events = payload.events
    request_id = getattr(request.state, "request_id", None) or f"scanner-events:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await connection.execute(
            INSERT_SQL, payload.session, payload.device_class, payload.app_version,
            [e.event for e in events], [e.reason for e in events], [e.seconds for e in events],
            [e.kind for e in events], [e.at_ms for e in events])
        await connection.fetchval("select tcg.purge_scanner_client_events()")
    return {"kept": len(events)}


@router.get("/api/v1/founder/scanner/events", dependencies=[Depends(require_platform_admin_request)])
async def scanner_events_summary(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                                 hours: int = Query(default=24, ge=1, le=720)) -> dict:
    """Founder summary of scanner events (counts by event, reason, kind and device)."""
    request_id = getattr(request.state, "request_id", None) or f"scanner-events-read:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(SUMMARY_SQL, hours)]
    return {"hours": hours, "rows": rows}
