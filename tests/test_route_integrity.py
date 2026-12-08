"""Route integrity (Fable, 8 Dec 2026): every route is the function it was written for, and every GET answers.

Found live on 8 Dec: #1495 put a helper between @router.get("/status") and recognition_status, so the helper became
the route and every scanner got a 422 and ran on its defaults. The same sweep found GET
/api/v1/owner/inventory/photo-actions unreachable since 29 Nov: /owner/inventory/{inventory_id} was registered first
and answered 422 for it. These tests close the class, on the real app from create_app() (its lifespan is never
started, so nothing connects anywhere):

1. every route's endpoint is a public function of its module (never a helper whose name starts with "_"), and its
   own source carries the decorator for that path (or its module registers it with add_api_route);
2. no fixed path is swallowed by an earlier route with a path parameter;
3. every GET route is called THROUGH THE APP as a signed-in founder (a fake database that knows the founder's
   membership and is otherwise empty). A request-validation 422 (FastAPI could not build the call: a missing body,
   a parameter nobody can send) always fails. A 500 fails unless the route is in EMPTY_DATABASE_500, the routes that
   need real rows to answer; those are covered by the post-deploy signed-in check (Plan 25, section C).
"""
from __future__ import annotations

import importlib
import inspect
import re
import typing
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Match

APP_DIR = Path(__file__).resolve().parents[1] / "backend" / "app"
FOUNDER_USER = UUID("00000000-0000-4000-8000-000000000003")
FOUNDER_OWNER = UUID("00000000-0000-4000-8000-0000000000aa")   # asyncpg gives UUIDs
DECORATOR = re.compile(r'@\w+\.(?:get|post|put|patch|delete|head|api_route)\(\s*["\']([^"\']*)["\']')

# GET routes that answer 500 on an empty database because they read rows a real account always has (totals,
# settings, index state). Checked signed in after every deploy that touches them (Plan 25 C). A route may leave this
# list by answering; a NEW route that 500s on an empty database must be fixed or added here with its reason.
EMPTY_DATABASE_500 = {
    "/api/v1/inventory/readiness", "/api/v1/owner/inventory/changes", "/api/v1/finance/summary",
    "/api/v1/finance/sales-analytics", "/api/v1/pricing/policy", "/api/v1/owner/overview", "/api/v1/owner/channels",
    "/api/v1/owner/inventory", "/api/v1/owner/finance/summary", "/api/v1/fulfilment/admin/labels",
    "/api/v1/pricing/ebay-five-sold/status", "/api/v1/recognition/reference-index/status",
    "/api/v1/recognition/provider-reference-index/status", "/api/v1/catalogue-browser/coverage",
    "/api/v1/shopify/status", "/api/v1/recognition/reference-fingerprints/status",
    "/api/v1/founder/recognition/free-reader-health", "/api/v1/founder/korean-scan-rows",
    "/api/v1/founder/book-asking/report",
}


@pytest.fixture(scope="module")
def app():
    mp = pytest.MonkeyPatch()
    for name, value in {"TCG_DATABASE_URL": "postgresql://invalid.example/unused",
                        "TCG_AUTH_ISSUER": "https://example.supabase.co/auth/v1",
                        "TCG_AUTH_AUDIENCE": "authenticated",
                        "TCG_SUPABASE_PUBLISHABLE_KEY": "test-only-public-key"}.items():
        mp.setenv(name, value)
    from app.settings import get_settings
    get_settings.cache_clear()
    try:
        from app.main import create_app
        yield create_app()
    finally:
        mp.undo()
        get_settings.cache_clear()


def _routes(app):
    return [route for route in app.routes if isinstance(route, APIRoute)]


def _decorator_paths(endpoint) -> list[str]:
    lines, _ = inspect.getsourcelines(endpoint)
    head = []
    for line in lines:
        if line.lstrip().startswith(("async def", "def")):
            break
        head.append(line)
    return DECORATOR.findall("".join(head))


def _added_with_add_api_route(route) -> bool:
    name = route.endpoint.__name__
    pattern = re.compile(r'add_api_route\(\s*["\']([^"\']*)["\']\s*,\s*' + re.escape(name) + r'\b')
    return any(route.path.endswith(path) for source in APP_DIR.glob("*.py")
               for path in pattern.findall(source.read_text(encoding="utf-8")))


def test_every_route_is_a_public_function_of_its_module(app):
    wrong = []
    for route in _routes(app):
        endpoint = route.endpoint
        if endpoint.__name__.startswith("_"):
            wrong.append(f"{route.path}: the endpoint is the private helper {endpoint.__name__}")
            continue
        if "<locals>" in endpoint.__qualname__:      # the pages create_app() defines itself
            assert endpoint.__module__ == "app.main", route.path
            continue
        module = importlib.import_module(endpoint.__module__)
        if getattr(module, endpoint.__name__, None) is not endpoint:
            wrong.append(f"{route.path}: {endpoint.__module__}.{endpoint.__name__} is not that module's function")
    assert wrong == [], "\n".join(wrong)


def test_every_route_carries_its_own_decorator(app):
    """A decorator placed above the wrong function (#1495) leaves the real handler bare and the helper decorated."""
    wrong = []
    for route in _routes(app):
        paths = _decorator_paths(route.endpoint)
        if any(route.path.endswith(path) for path in paths) or (not paths and _added_with_add_api_route(route)):
            continue
        wrong.append(f"{route.path} -> {route.endpoint.__module__}.{route.endpoint.__name__} (decorators: {paths})")
    assert wrong == [], "\n".join(wrong)


def test_no_fixed_path_is_swallowed_by_an_earlier_route(app):
    routes = _routes(app)
    swallowed = []
    for index, route in enumerate(routes):
        if "{" in route.path:
            continue
        for method in route.methods:
            scope = {"type": "http", "path": route.path, "method": method, "root_path": ""}
            for earlier in routes[:index]:
                if earlier.matches(scope)[0] == Match.FULL:
                    swallowed.append(f"{method} {route.path} is answered by {earlier.path} "
                                     f"({earlier.endpoint.__module__}.{earlier.endpoint.__name__})")
                    break
    assert swallowed == [], "\n".join(swallowed)


# ---- every GET through the app, signed in ----------------------------------------------------------------------

class _Row(dict):
    def __missing__(self, key):
        return None


_FOUNDER = _Row(user_id=FOUNDER_USER, owner_id=FOUNDER_OWNER, id=FOUNDER_OWNER, role="PLATFORM_ADMIN",
                founder_authorized=True, owner_type="INDIVIDUAL", display_name="Founder", founder_slot=1,
                owner_active=True, active=True)


class _Connection:
    """Knows the founder's membership and admin flag; every other read is empty."""
    def transaction(self, **options):
        @asynccontextmanager
        async def transaction():
            yield
        return transaction()

    async def execute(self, *args, **kwargs):
        return "OK"

    async def executemany(self, *args, **kwargs):
        return None

    async def fetch(self, sql="", *args, **kwargs):
        return [_FOUNDER] if "owner_memberships" in sql else []

    async def fetchrow(self, sql="", *args, **kwargs):
        return _FOUNDER if "owner_memberships" in sql else None

    async def fetchval(self, sql="", *args, **kwargs):
        return True if "is_platform_admin" in sql else None


class _Pool:
    def acquire(self):
        class _Acquire:
            async def __aenter__(self):
                return _Connection()

            async def __aexit__(self, *exc):
                return False
        return _Acquire()


def _sample(field) -> str:
    annotation = getattr(field.field_info, "annotation", None)
    text = f"{annotation} {getattr(field, 'type_', '')}"
    if "UUID" in text or field.name.endswith("_id"):
        return str(FOUNDER_USER)
    if "Literal" in text:
        args = typing.get_args(annotation) or next((typing.get_args(a) for a in typing.get_args(annotation)
                                                     if typing.get_args(a)), ())
        return str(args[0]) if args else "x"
    if "bool" in text:
        return "false"
    if "int" in text or "float" in text or "Decimal" in text:
        return "1"
    if "date" in text:
        return "2026-12-01"
    return "abcdefghijklmnopqrstuvwx"        # long enough for every min_length on a GET query


def _call(app, route):
    path = route.path
    for param in route.dependant.path_params:
        path = re.sub(r"\{" + re.escape(param.name) + r"(:[a-z]+)?\}", _sample(param), path)
    query = {}
    stack = [route.dependant]
    while stack:
        dependant = stack.pop()
        query.update({param.alias: _sample(param) for param in dependant.query_params if param.required})
        stack.extend(dependant.dependencies)
    client = TestClient(app, raise_server_exceptions=False)      # no "with": the lifespan never starts
    return client.get(path, params=query, headers={"Authorization": "Bearer test"})


def test_every_get_route_answers_a_signed_in_founder_through_the_app(app):
    from app import access_control, catalogue_browser
    from app.auth import AuthenticatedUser, require_user
    founder = {"user_id": FOUNDER_USER, "owner_id": FOUNDER_OWNER, "access_role": "PLATFORM_ADMIN",
               "portal": "OWNER_PORTAL", "business_allowed": True, "founder_hq_allowed": True}
    app.state.db_pool = _Pool()
    app.dependency_overrides[require_user] = lambda: AuthenticatedUser(user_id=FOUNDER_USER, session_id="test")
    for dependency in (access_control.require_platform_admin_request, access_control.require_owner_portal_request,
                       catalogue_browser.browser_access):
        app.dependency_overrides[dependency] = lambda: founder
    try:
        failures, answered = [], 0
        for route in _routes(app):
            if "GET" not in route.methods:
                continue
            response = _call(app, route)
            detail = response.json().get("detail") if "json" in response.headers.get("content-type", "") else None
            if response.status_code == 422 and isinstance(detail, list):
                failures.append(f"{route.path}: 422 FastAPI could not build the call: {detail[:2]}")
            elif response.status_code >= 500 and response.status_code != 503 and route.path not in EMPTY_DATABASE_500:
                failures.append(f"{route.path}: {response.status_code}")
            elif response.status_code < 400:
                answered += 1
        assert failures == [], "\n".join(failures)
        assert answered >= 100, f"only {answered} GET routes answered: the signed-in fixture is broken"
    finally:
        app.dependency_overrides.clear()
