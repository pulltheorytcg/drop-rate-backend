"""Stream probe (8 Dec 2026, early-sheet spike; Plan "free-first early sheet", condition 1).

Does a server-sent event reach the phone when it is sent, through Railway's proxy and our middleware, or is
it held until the response ends? GET /api/v1/diagnostics/stream-probe answers with a short event stream:
a padded "hello" at once, "free" after free_ms and "result" after result_ms. Each event carries the server's
emit time in milliseconds since the request began. The probe page (/assets/stream-probe.html) records its own
arrival times; (arrival - emit) for "free" minus the same for "hello" is the delay buffering added, with no
clock sync needed.

Off unless TCG_STREAM_PROBE_ENABLED; no account, no data, only timings; at most PROBE_LIMIT at once.
"""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from .settings import get_settings

router = APIRouter(prefix="/api/v1/diagnostics", tags=["diagnostics"])
PROBE_LIMIT = 4
_probes = {"in_flight": 0}
HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


def event(name: str, began: float, **fields) -> str:
    payload = {"event": name, "emit_ms": round((time.perf_counter() - began) * 1000, 1), **fields}
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n"


async def events(free_ms: int, result_ms: int, pad: int):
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
        _probes["in_flight"] -= 1


@router.get("/stream-probe")
async def stream_probe(free_ms: int = 1500, result_ms: int = 4000, pad: int = 2048) -> StreamingResponse:
    if not getattr(get_settings(), "stream_probe_enabled", False):
        raise HTTPException(status_code=404, detail="Not found")
    if _probes["in_flight"] >= PROBE_LIMIT:
        raise HTTPException(status_code=429, detail="Probe busy")
    free_ms, result_ms, pad = max(0, min(free_ms, 10000)), max(0, min(result_ms, 15000)), max(0, min(pad, 16384))
    _probes["in_flight"] += 1
    return StreamingResponse(events(free_ms, max(result_ms, free_ms), pad), media_type="text/event-stream",
                             headers=HEADERS)
