"""GET /api/v1/recognition/status answers the scanner (live check 8 Dec 2026).

#1495 put a helper between @router.get("/status") and recognition_status, so the helper became the route and every
scanner got a 422 and ran on its defaults (no pre-read, no capture gate, no server scan settings). These tests call
the route through FastAPI, as the phone does, and check that no private helper is ever registered as a route.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import recognition
from app.auth import require_user


class _Settings(SimpleNamespace):
    """Any setting the status route reads; numbers where it divides."""
    def __getattr__(self, name):
        return 1


def _client(monkeypatch, *, founder: bool, gate: bool):
    monkeypatch.setattr(recognition, "get_settings", lambda: _Settings(openai_api_key="set", recognition_model="m"))
    async def founder_check(request, user, settings=None):
        return founder

    async def gate_check(request, user, settings):
        return gate
    monkeypatch.setattr(recognition, "_founder_scanner", founder_check)
    monkeypatch.setattr(recognition, "_capture_gate_scanner", gate_check)
    monkeypatch.setattr(recognition, "client_scan_settings",
                        lambda s: {"live_pre_read": True, "capture_gate": {"on": True}, "free_first_early": True,
                                   "max_concurrent_scans": 3})
    app = FastAPI()
    app.state.db_pool = None
    app.include_router(recognition.router)

    @app.middleware("http")
    async def request_id(request, call_next):
        request.state.request_id = "req-status"
        return await call_next(request)
    app.dependency_overrides[require_user] = lambda: SimpleNamespace(user_id="00000000-0000-4000-8000-000000000002")
    return TestClient(app)


@pytest.mark.parametrize("founder,gate", [(True, True), (False, False), (False, True)])
def test_the_scanner_gets_its_settings_from_status(monkeypatch, founder, gate):
    response = _client(monkeypatch, founder=founder, gate=gate).get("/api/v1/recognition/status")
    assert response.status_code == 200, response.text
    settings = response.json()["scan_settings"]
    assert settings["max_concurrent_scans"] == 3
    assert settings["live_pre_read"] is founder and settings["free_first_early"] is founder
    assert (settings["capture_gate"] is not None) is gate


def test_status_is_the_recognition_status_function():
    routes = {(route.path, method): route.endpoint for route in recognition.router.routes
              for method in getattr(route, "methods", ())}
    assert routes[("/api/v1/recognition/status", "GET")] is recognition.recognition_status


def test_no_private_helper_is_registered_as_a_route():
    helpers = sorted(f"{route.path} -> {route.endpoint.__name__}" for route in recognition.router.routes
                     if getattr(route, "endpoint", None) and route.endpoint.__name__.startswith("_"))
    assert helpers == [], f"a helper became a route (a decorator above the wrong function): {helpers}"
