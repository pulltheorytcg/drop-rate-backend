"""Stream probe (8 Dec 2026, early-sheet spike): founder and test accounts only, off by default, events in order
with emit times, bounded, and passed on by every middleware as they happen."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import stream_probe
from app.auth import AuthenticatedUser, require_user
from app.settings import Settings, get_settings

ROOT = Path(__file__).resolve().parents[1]
FOUNDER = AuthenticatedUser(user_id="00000000-0000-0000-0000-000000000001", session_id="s", email="f@example.test")
SELLER = AuthenticatedUser(user_id="00000000-0000-0000-0000-000000000002", session_id="s", email="s@example.test")


@pytest.fixture
def app(monkeypatch):
    from app.main import create_app
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    monkeypatch.setenv("TCG_STREAM_PROBE_ENABLED", "true")
    get_settings.cache_clear()
    stream_probe._active.clear()
    stream_probe._by_account.clear()

    async def allowed(request, user):
        return user.user_id == FOUNDER.user_id
    monkeypatch.setattr(stream_probe, "allowed", allowed)
    try:
        application = create_app()
        application.state.db_pool = object()
        yield application
    finally:
        get_settings.cache_clear()


def signed_in(app, user):
    app.dependency_overrides[require_user] = lambda: user


URL = "/api/v1/diagnostics/stream-probe?free_ms=10&result_ms=20&pad=64"


def test_off_by_default_and_registered():
    defaults = {f.name: f.default for f in dataclasses.fields(Settings)}
    assert defaults["stream_probe_enabled"] is False
    assert "app.include_router(stream_probe_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")


def test_anonymous_gets_401(app):
    assert TestClient(app).get(URL).status_code == 401


def test_a_normal_seller_gets_404_as_if_it_did_not_exist(app):
    signed_in(app, SELLER)
    assert TestClient(app).get(URL).status_code == 404


def test_a_founder_or_test_account_gets_the_stream(app):
    signed_in(app, FOUNDER)
    response = TestClient(app).get(URL)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert [e["event"] for e in events] == ["hello", "free", "result"]
    assert events[0]["emit_ms"] <= events[1]["emit_ms"] <= events[2]["emit_ms"]
    assert stream_probe._active == {}                                    # released when the stream ends


def test_off_means_404_even_for_a_founder(app, monkeypatch):
    signed_in(app, FOUNDER)
    monkeypatch.setenv("TCG_STREAM_PROBE_ENABLED", "false")
    get_settings.cache_clear()
    assert TestClient(app).get(URL).status_code == 404


def test_per_account_and_overall_limits(monkeypatch):
    stream_probe._active.clear()
    stream_probe._by_account.clear()
    assert all(stream_probe.rate_ok("a", now=100.0 + i) for i in range(stream_probe.PER_ACCOUNT_PER_MINUTE))
    assert not stream_probe.rate_ok("a", now=110.0)                      # too many in a minute
    assert stream_probe.rate_ok("a", now=200.0)                          # a minute later
    stream_probe._active["b:1"] = time.monotonic()
    assert not stream_probe.rate_ok("b")                                 # one at a time per account
    stream_probe._active.clear()
    stream_probe._active.update({f"x:{i}": time.monotonic() for i in range(stream_probe.PROBE_LIMIT)})
    assert stream_probe.in_flight() == stream_probe.PROBE_LIMIT
    stream_probe._active["old:1"] = time.monotonic() - stream_probe.PROBE_MAX_S - 1
    assert stream_probe.in_flight() == stream_probe.PROBE_LIMIT and "old:1" not in stream_probe._active   # a stream that never ran
    stream_probe._active.clear()


def test_the_whole_app_sends_each_event_when_it_happens_not_at_the_end(app):
    """Through every middleware (request context, ETag, compression), timed at the ASGI boundary: the chunk
    carrying "free" leaves the app about free_ms after "hello", well before "result". (TestClient collects the
    whole body, so it cannot show this; Railway's proxy is checked by the probe page itself.)"""
    signed_in(app, FOUNDER)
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
    asyncio.run(app(scope, receive, send))
    start = next(m for _, m in sent if m["type"] == "http.response.start")
    assert start["status"] == 200 and b"gzip" not in dict(start["headers"]).get(b"content-encoding", b"")
    arrivals = {}
    for at, message in sent:
        for name in ("hello", "free", "result"):
            if message["type"] == "http.response.body" and f"event: {name}".encode() in message.get("body", b""):
                arrivals.setdefault(name, at)
    assert list(arrivals) == ["hello", "free", "result"]
    assert arrivals["free"] - arrivals["hello"] < 0.9 and arrivals["result"] - arrivals["free"] > 0.5


def test_the_probe_page_uses_the_apps_own_session_and_reports_p50_p95():
    js = (ROOT / "backend/app/static/stream-probe.js").read_text(encoding="utf-8")
    html = (ROOT / "backend/app/static/stream-probe.html").read_text(encoding="utf-8")
    assert "/assets/hub-session.js" in html and html.index("hub-session.js") < html.index("stream-probe.js")
    assert "<script>" not in html                                         # no inline script (CSP)
    assert "PullTheoryHubSession" in js and '"Bearer " + access' in js and "localStorage" not in js
    assert "seen.hello.arrive - seen.hello.emit" in js and "LIMIT_MS = 300" in js and "p95" in js


def test_access_is_the_live_pre_reads_founder_and_test_rule():
    source = (ROOT / "backend/app/stream_probe.py").read_text(encoding="utf-8")
    assert "from .live_pre_read import pre_read_allowed" in source and "Depends(require_user)" in source
