"""The real Drop Rate app, run locally for the headless scanner end-to-end test (Plan 25, 8 Dec 2026).

What is real: the FastAPI app from create_app(), its /owner page and /assets files, its middleware (security headers,
CSP), the /api/v1/recognition/status and /api/v1/recognition/resolve routes (including the early-sheet event stream)
and /api/v1/public-config. What is stubbed: the reader behind /resolve (recognition._resolve, which needs a database
and the paid reader), the founder/test-account check, and every other API answer the page asks for while it loads
(collection, insights, ...), which this test does not judge. No database, no network, no real account.

Run on its own (`python tests/ui/scan_e2e_server.py`) it serves until stopped, for looking at in a browser.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

USER_ID = "00000000-0000-4000-8000-00000000e2e1"
# A 1×1 PNG: what a stubbed picture route answers.
PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
REAL = {"/api/v1/recognition/resolve", "/api/v1/recognition/status", "/api/v1/public-config"}


def free_port() -> int:
    if os.environ.get("E2E_PORT"):
        return int(os.environ["E2E_PORT"])
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def token(exp: int | None = None) -> str:
    """An unsigned access token: the app's require_user is overridden, so only the page reads it (user id, expiry)."""
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return ".".join([part({"alg": "none", "typ": "JWT"}),
                     part({"sub": USER_ID, "exp": exp or int(time.time()) + 3600, "email": "seller@example.test"}), "e2e"])


class Scenario:
    """What the stubbed reader does for the next scans: the free reader's card (or none), then today's answer once
    the test opens the gate (so a second scan can be taken while the first is pending)."""

    def __init__(self, free: dict | None, result: dict, *, gate: bool = False, fail: int | None = None,
                 delay: float = 0.0):
        self.free, self.result, self.fail, self.delay = free, result, fail, delay
        self.gate = threading.Event()
        if not gate:
            self.gate.set()


class Harness:
    def __init__(self) -> None:
        self.port = free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.scenario: Scenario | None = None
        self.account = "owner"                      # "owner" (seller hub) or "founder" (Founder HQ dashboard)
        self.resolves: list[dict[str, Any]] = []   # one per /resolve call: what the page asked for
        self.stubbed: list[str] = []                # every stubbed API path the page called
        self.errors: list[str] = []
        self.server = None
        self.thread: threading.Thread | None = None

    # ---- flags -------------------------------------------------------------------------------------------------
    def flag(self, on: bool) -> None:
        """TCG_FREE_FIRST_EARLY_SHEET for the next requests (settings are read per request)."""
        from app.settings import get_settings
        os.environ["TCG_FREE_FIRST_EARLY_SHEET"] = "true" if on else "false"
        get_settings.cache_clear()

    # ---- the app -----------------------------------------------------------------------------------------------
    def build(self):
        os.environ.update({
            "TCG_DATABASE_URL": "postgresql://invalid.example/unused",
            "TCG_AUTH_ISSUER": self.origin + "/auth/v1",
            "TCG_AUTH_AUDIENCE": "authenticated",
            "TCG_SUPABASE_PUBLISHABLE_KEY": "e2e-public-key",
            "TCG_LIVE_PRE_READ": "false",
            # The page offers "Recognise card" only when a reader is configured; the stubbed reader never uses it.
            "TCG_OPENAI_API_KEY": "e2e-not-a-key",
        })
        self.flag(False)
        from app import recognition
        from app.auth import AuthenticatedUser, require_user
        from app.main import create_app

        user = AuthenticatedUser(user_id=USER_ID, session_id="e2e", email="seller@example.test")
        harness = self

        async def stub_reader(payload, request, user, background_tasks, settings, *, on_free=None, early=None):
            scenario = harness.scenario
            harness.resolves.append({"accept": request.headers.get("accept") or "", "streamed": on_free is not None,
                                     "mode": getattr(payload, "mode", None)})
            if scenario is None:
                raise RuntimeError("no scenario set")
            if on_free is not None and scenario.free is not None:
                await on_free(scenario.free)
            await asyncio.sleep(scenario.delay)   # today's answer takes a while; the free card goes first
            deadline = time.monotonic() + 30
            while not scenario.gate.is_set():
                if time.monotonic() > deadline:
                    raise RuntimeError("gate never opened")
                await asyncio.sleep(0.05)
            if scenario.fail:
                from fastapi import HTTPException
                raise HTTPException(scenario.fail, "Synthetic failure")
            return json.loads(json.dumps(scenario.result))

        async def founder(*_args, **_kwargs) -> bool:   # a listed test account
            return True

        async def no_gate(*_args, **_kwargs) -> bool:
            return False

        recognition._resolve = stub_reader
        recognition._founder_scanner = founder
        recognition._capture_gate_scanner = no_gate
        app = create_app()
        app.state.db_pool = object()
        app.dependency_overrides[require_user] = lambda: user
        return Stubs(app, self)

    def start(self) -> "Harness":
        import uvicorn
        config = uvicorn.Config(self.build(), host="127.0.0.1", port=self.port, lifespan="off", log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 20
        while not getattr(self.server, "started", False):
            if time.monotonic() > deadline:
                raise RuntimeError("local app did not start")
            time.sleep(0.05)
        return self

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout=5)


FOUNDER_ACCESS = {"access_role": "PLATFORM_ADMIN", "portal": "FOUNDER_HQ", "founder_hq_allowed": True,
                  "business_allowed": True, "display_name": "E2E founder", "owner_id": USER_ID}
OWNER_ACCESS = {"access_role": "OWNER", "portal": "OWNER_PORTAL", "display_name": "E2E seller",
                "business_allowed": False, "owner_id": USER_ID}
INTAKE = {"inventory": {"id": "50000000-0000-4000-8000-0000000e2e01", "inventory_code": "INV-E2E", "version": 1,
                        "status": "DRAFT", "acquisition_cost_minor": None}}


def stub_answer(method: str, path: str, account: str = "owner") -> tuple[int, str, bytes]:
    """Answers for the API calls the page makes while it loads, which this test does not judge."""
    def ok(data: Any, status: int = 200) -> tuple[int, str, bytes]:
        return status, "application/json", json.dumps(data).encode()
    if path == "/auth/v1/user":
        return ok({"id": USER_ID, "email": "seller@example.test"})
    if path == "/api/v1/access/me":
        return ok({"access": FOUNDER_ACCESS if account == "founder" else OWNER_ACCESS})
    if path == "/api/v1/me":
        return ok({"owner": {"id": USER_ID, "display_name": "E2E founder"}})
    if method == "POST" and (path.endswith("/recognition-intake") or path.endswith("/inventory/intake")):
        return ok(INTAKE, 201)
    if path.endswith("/image") or path.startswith("/api/v1/catalogue-browser/reference-image"):
        return 200, "image/png", PIXEL
    if path == "/api/v1/recognition/waiting":
        return ok({"items": [], "can_discard": False})
    if path == "/api/v1/recognition/quick-match":
        return ok({"match": None})
    if method == "POST" and (path.endswith("/client-timing") or path.endswith("/version-choice")
                             or path == "/api/v1/scanner/events" or path.endswith("/early-tap")):
        return ok({"accepted": True}, 202)
    if "inventory" in path:
        return ok({"items": [], "total": 0, "facets": {}})
    return ok({})


class Stubs:
    """ASGI wrapper: the real app, except API paths this test does not judge, which get a fixed answer."""

    def __init__(self, app, harness: Harness) -> None:
        self.app, self.harness = app, harness

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http" and (path.startswith("/api/") or path.startswith("/auth/v1/")) and path not in REAL:
            while True:   # read the body to its end before answering
                message = await receive()
                if message["type"] != "http.request" or not message.get("more_body"):
                    break
            self.harness.stubbed.append(f"{scope['method']} {path}")
            status, content_type, body = stub_answer(scope["method"], path, self.harness.account)
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", content_type.encode()), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    harness = Harness().start()
    harness.flag(True)
    harness.account = os.environ.get("E2E_ACCOUNT", "owner")
    from scan_e2e_scenarios import KID_FREE, kid_result  # noqa: E402 - the same synthetic answers the test uses
    harness.scenario = Scenario(KID_FREE, kid_result(), delay=4.0)
    print("Serving", harness.origin, "(session token:", token(int(time.time()) + 86400) + ")", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        harness.stop()
