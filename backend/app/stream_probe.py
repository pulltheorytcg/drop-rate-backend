"""Stream probe (8 Dec 2026, early-sheet spike; Plan "free-first early sheet", condition 1).

Does a server-sent event reach the phone when it is sent, through Railway's proxy and our middleware, or is
it held until the response ends? GET /api/v1/diagnostics/stream-probe answers with a short event stream:
a padded "hello" at once, "free" after free_ms and "result" after result_ms. Each event carries the server's
emit time in milliseconds since the request began. The probe page (/assets/stream-probe.html) records its own
arrival times; (arrival - emit) for "free" minus the same for "hello" is the delay buffering added, with no
clock sync needed.

Off unless TCG_STREAM_PROBE_ENABLED. 8 Dec 2026 (Fable): founder and listed test accounts only, the same rule
as the live pre-read and free-first (live_pre_read.pre_read_allowed): a signed-in user is required (401
without), any other account gets 404 as if the route did not exist. No data, only timings; at most PROBE_LIMIT
at once, one at a time per account and at most PER_ACCOUNT_PER_MINUTE a minute.
"""
from __future__ import annotations

import asyncio
import json
import time

from collections import defaultdict, deque
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import get_settings

router = APIRouter(prefix="/api/v1/diagnostics", tags=["diagnostics"])
PROBE_LIMIT = 4
PER_ACCOUNT_PER_MINUTE = 6
PROBE_MAX_S = 30            # a probe lasts under 16 s; an entry older than this is a stream that never ran
_active: dict[str, float] = {}       # probe id -> start (monotonic); cleared when its stream ends
_by_account: dict[str, deque] = defaultdict(deque)


def in_flight(now: float | None = None) -> int:
    now = time.monotonic() if now is None else now
    for key in [k for k, at in _active.items() if now - at > PROBE_MAX_S]:
        _active.pop(key, None)                 # never started (the client left first): not held for ever
    return len(_active)
HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


def event(name: str, began: float, **fields) -> str:
    payload = {"event": name, "emit_ms": round((time.perf_counter() - began) * 1000, 1), **fields}
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n"


async def allowed(request: Request, user: AuthenticatedUser) -> bool:
    """Founder or listed test account (the live pre-read's rule). False on any error."""
    from .live_pre_read import pre_read_allowed  # noqa: PLC0415 - one rule for every founder/test feature
    try:
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
            return await pre_read_allowed(connection, get_settings())
    except Exception:  # noqa: BLE001
        return False


def rate_ok(account: str, now: float | None = None) -> bool:
    """One probe at a time per account, and at most PER_ACCOUNT_PER_MINUTE started in any minute."""
    now = time.monotonic() if now is None else now
    recent = _by_account[account]
    while recent and now - recent[0] > 60:
        recent.popleft()
    if any(key.startswith(account + ":") for key in _active) or len(recent) >= PER_ACCOUNT_PER_MINUTE:
        return False
    recent.append(now)
    return True


async def events(free_ms: int, result_ms: int, pad: int, probe_id: str = ""):
    began = time.perf_counter()
    try:
        # A comment line of padding first: some proxies and browsers hold the first few bytes.
        yield ":" + " " * pad + "\n\n"
        yield event("hello", began, pad=pad)
        await asyncio.sleep(free_ms / 1000)
        yield event("free", began)
        await asyncio.sleep(max(0, result_ms - free_ms) / 1000)
        yield event("result", began)
    finally:
        _active.pop(probe_id, None)


@router.get("/stream-probe")
async def stream_probe(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                       free_ms: int = 1500, result_ms: int = 4000, pad: int = 2048) -> StreamingResponse:
    if not getattr(get_settings(), "stream_probe_enabled", False) or not await allowed(request, user):
        raise HTTPException(status_code=404, detail="Not found")
    account = str(user.user_id)
    if in_flight() >= PROBE_LIMIT or not rate_ok(account):
        raise HTTPException(status_code=429, detail="Probe busy")
    free_ms, result_ms, pad = max(0, min(free_ms, 10000)), max(0, min(result_ms, 15000)), max(0, min(pad, 16384))
    probe_id = f"{account}:{time.monotonic_ns()}"
    _active[probe_id] = time.monotonic()
    return StreamingResponse(events(free_ms, max(result_ms, free_ms), pad, probe_id), media_type="text/event-stream",
                             headers=HEADERS)
