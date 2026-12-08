"""Stream probe (8 Dec 2026, early-sheet spike): off by default, events in order with emit times, bounded."""
from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import stream_probe
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_off_by_default_and_registered():
    defaults = {f.name: f.default for f in dataclasses.fields(Settings)}
    assert defaults["stream_probe_enabled"] is False
    source = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(stream_probe_router)" in source


def test_refused_when_off(monkeypatch):
    monkeypatch.setattr(stream_probe, "get_settings", lambda: SimpleNamespace(stream_probe_enabled=False))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(stream_probe.stream_probe())
    assert caught.value.status_code == 404


def test_events_arrive_in_order_with_emit_times_and_padding(monkeypatch):
    monkeypatch.setattr(stream_probe, "get_settings", lambda: SimpleNamespace(stream_probe_enabled=True))

    async def collect():
        response = await stream_probe.stream_probe(free_ms=20, result_ms=40, pad=64)
        assert response.media_type == "text/event-stream" and response.headers["x-accel-buffering"] == "no"
        return [chunk async for chunk in response.body_iterator]
    chunks = asyncio.run(collect())
    assert chunks[0].startswith(":") and len(chunks[0]) >= 64
    events = [json.loads(c.split("data: ", 1)[1]) for c in chunks[1:]]
    assert [e["event"] for e in events] == ["hello", "free", "result"]
    assert events[0]["emit_ms"] <= events[1]["emit_ms"] <= events[2]["emit_ms"] and events[1]["emit_ms"] >= 15
    assert stream_probe._probes["in_flight"] == 0


def test_busy_and_bounds(monkeypatch):
    monkeypatch.setattr(stream_probe, "get_settings", lambda: SimpleNamespace(stream_probe_enabled=True))
    monkeypatch.setitem(stream_probe._probes, "in_flight", stream_probe.PROBE_LIMIT)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(stream_probe.stream_probe())
    assert caught.value.status_code == 429


def test_the_probe_page_measures_without_clock_sync():
    js = (ROOT / "backend/app/static/stream-probe.js").read_text(encoding="utf-8")
    html = (ROOT / "backend/app/static/stream-probe.html").read_text(encoding="utf-8")
    assert '/assets/stream-probe.js' in html and "<script>" not in html          # no inline script (CSP)
    assert "seen.hello.arrive - seen.hello.emit" in js and "LIMIT_MS = 300" in js and "getReader" in js


def test_the_whole_app_sends_each_event_when_it_happens_not_at_the_end(monkeypatch):
    """Through every middleware (request context, ETag, compression), timed at the ASGI boundary: the chunk
    carrying "free" leaves the app about free_ms after "hello", well before "result". (TestClient collects the
    whole body, so it cannot show this; Railway's proxy is checked by the probe page itself.)"""
    import time

    from app.main import create_app
    from app.settings import get_settings
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    monkeypatch.setenv("TCG_STREAM_PROBE_ENABLED", "true")
    get_settings.cache_clear()
    try:
        application = create_app()
        application.state.db_pool = object()
        sent, started = [], time.perf_counter()

        async def receive():
            if not sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.sleep(5)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append((time.perf_counter() - started, message))

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "https",
                 "path": "/api/v1/diagnostics/stream-probe", "raw_path": b"/api/v1/diagnostics/stream-probe",
                 "query_string": b"free_ms=300&result_ms=1200&pad=64", "root_path": "",
                 "headers": [(b"host", b"example.test"), (b"accept-encoding", b"gzip"), (b"accept", b"text/event-stream")],
                 "client": ("127.0.0.1", 1), "server": ("example.test", 443)}
        asyncio.run(application(scope, receive, send))
        start = next(m for _, m in sent if m["type"] == "http.response.start")
        assert start["status"] == 200
        assert b"gzip" not in dict(start["headers"]).get(b"content-encoding", b"")
        arrivals = {}
        for at, message in sent:
            for name in ("hello", "free", "result"):
                if message["type"] == "http.response.body" and f"event: {name}".encode() in message.get("body", b""):
                    arrivals.setdefault(name, at)
        assert list(arrivals) == ["hello", "free", "result"]
        assert arrivals["free"] - arrivals["hello"] < 0.9
        assert arrivals["result"] - arrivals["free"] > 0.5
    finally:
        get_settings.cache_clear()
