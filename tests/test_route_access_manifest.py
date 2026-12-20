"""Who may call each route (Plan 32 step 1, 19 Dec 2026).

tests/fixtures/route_access_manifest.json lists every HTTP route of the real app under one of four headings:

- INTERNAL: Drop Rate staff only (today: the three rostered founders);
- SELLER:   any signed-in account; the route limits itself to the caller's own records;
- PUBLIC:   no sign-in;
- MACHINE:  no user; a signed request from n8n or a provider webhook.

These tests keep that list true, on the app from create_app() (its lifespan never starts, nothing connects):

1. every route is on the list exactly once, and the list names no route that is gone. A NEW route fails here until
   somebody decides which heading it belongs under;
2. every INTERNAL route refuses an ordinary seller. Proof is one of two things: the route carries the declared
   staff dependency (FastAPI runs it before the handler), or the route is called THROUGH THE APP as a signed-in
   seller and answers 403. A route whose check sits inside the handler behind a request body needs a body in
   SELLER_BODIES so the call reaches the check;
3. no route outside INTERNAL carries the staff dependency (the heading would be wrong);
4. PUBLIC and MACHINE routes ask for no user, INTERNAL and SELLER routes do;
5. no SELLER route answers a seller with the staff refusal: that is a seller feature closed to sellers.

The fake database knows one seller membership (role OWNER, not a platform admin) and is otherwise empty. It is
not PostgreSQL: row security is proved by the *_postgres.py tests, this proves the route guards.
"""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

MANIFEST = Path(__file__).resolve().parent / "fixtures" / "route_access_manifest.json"
HEADINGS = ("INTERNAL", "SELLER", "PUBLIC", "MACHINE")
SELLER_USER = UUID("00000000-0000-4000-8000-000000000051")
SELLER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
SAMPLE_ID = "00000000-0000-4000-8000-000000000003"
STAFF_REFUSALS = ("Platform administrator access required", "Verified founder Business access required",
                  "Founder access required")

# INTERNAL routes whose staff check runs inside the handler, after FastAPI has read the request body. The body
# only has to pass validation: the seller is refused before any of it is used.
SELLER_BODIES = {
    "POST /api/v1/automation/recovery/dead-letters/{event_id}/replay": {
        "reason": "route access test", "confirmation": "REPLAY DEAD LETTER"},
    "POST /api/v1/founder/language-check/{inventory_id}/clear": {"version": 1, "kept": "English"},
    "POST /api/v1/founder/football-cardsight/purge-all": {"confirm": "DELETE_ALL_CARDSIGHT_CACHE"},
    "POST /api/v1/founder/whatnot-shopify/identifiers": {
        "field": "app_id", "value": "123456", "note": "route access test"},
    "POST /api/v1/founder/whatnot-shopify/order-items/{order_item_id}/fee": {
        "fee_minor": 100, "source_note": "route access test"},
    "POST /api/v1/grader-check/psa/probe": {"certificate_number": "12345678"},
    "POST /api/v1/owner-invites": {"invited_name": "Route access test", "invited_email": "seller@example.test"},
    "POST /api/v1/recognition/cardsight/test-identify": {
        "confirm": "CHECK_CARDSIGHT", "image_data_url": "data:image/jpeg;base64," + "A" * 120},
    "POST /api/v1/recognition/test-set/freeze": {"confirm": "FREEZE_TEST_SET"},
    "POST /api/v1/stripe/payouts/{payout_id}/approve": {"version": 1},
    "POST /api/v1/stripe/payouts/{payout_id}/reject": {"version": 1, "reason": "route access test"},
}
# INTERNAL routes whose query values must pass a check (a confirm word, a short season) before the staff check.
SELLER_QUERIES = {
    "POST /api/v1/founder/football-checklist/line-hides/apply": {"confirm": "HIDE-NON-UK-FOOTBALL"},
    "POST /api/v1/founder/football-checklist/line-hides/restore": {"season": "2025-26", "line_slug": "route-access-test"},
}
# Path parameters that are not ids.
PATH_SAMPLES = {"test_set": "v1"}
# INTERNAL routes whose own switch answers 404 before the staff check while it is off (the default). The staff
# check in the handler is then proved by reading its source.
SWITCH_FIRST = {"POST /api/v1/founder/language-check/{inventory_id}/clear", "POST /api/v1/grader-check/psa/probe"}


class _Row(dict):
    def __missing__(self, key):
        return None


_SELLER = _Row(user_id=SELLER_USER, owner_id=SELLER_OWNER, id=SELLER_OWNER, role="OWNER", founder_authorized=False,
               owner_type="CONSIGNOR", display_name="Seller", founder_slot=None, owner_active=True, active=True,
               membership_active=True)


class _Connection:
    """Knows one ordinary seller membership; never a platform admin; every other read is empty."""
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
        return [_SELLER] if "owner_memberships" in sql else []

    async def fetchrow(self, sql="", *args, **kwargs):
        return _SELLER if "owner_memberships" in sql else None

    async def fetchval(self, sql="", *args, **kwargs):
        return False if "is_platform_admin" in sql else None


class _Pool:
    def acquire(self):
        class _Acquire:
            async def __aenter__(self):
                return _Connection()

            async def __aexit__(self, *exc):
                return False
        return _Acquire()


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
        from app.auth import AuthenticatedUser, require_user
        from app.main import create_app
        application = create_app()
        application.state.db_pool = _Pool()
        application.dependency_overrides[require_user] = lambda: AuthenticatedUser(
            user_id=SELLER_USER, session_id="test")
        yield application
    finally:
        mp.undo()
        get_settings.cache_clear()


@pytest.fixture(scope="module")
def manifest() -> dict[str, list[str]]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _routes(app) -> dict[str, APIRoute]:
    return {f"{method} {route.path}": route for route in app.routes if isinstance(route, APIRoute)
            for method in sorted(route.methods)}


def _dependencies(route: APIRoute) -> set:
    found, stack = set(), [route.dependant]
    while stack:
        dependant = stack.pop()
        for sub in dependant.dependencies:
            found.add(sub.call)
            stack.append(sub)
    return found


def _staff_dependency(route: APIRoute) -> bool:
    from app.access_control import require_platform_admin_request
    return require_platform_admin_request in _dependencies(route)


def _handler_calls_the_staff_check(route: APIRoute) -> bool:
    import inspect
    return "await require_platform_admin(connection)" in inspect.getsource(route.endpoint)


def _asks_for_a_user(route: APIRoute) -> bool:
    from app.auth import require_user
    return require_user in _dependencies(route)


def _call_as_seller(app, key: str, route: APIRoute):
    method, path = key.split(" ", 1)
    for param in route.dependant.path_params:
        sample = PATH_SAMPLES.get(param.name, SAMPLE_ID)
        path = re.sub(r"\{" + re.escape(param.name) + r"(:[a-z]+)?\}", sample, path)
    query, stack = {}, [route.dependant]
    while stack:
        dependant = stack.pop()
        query.update({param.alias: SAMPLE_ID for param in dependant.query_params if param.required})
        stack.extend(dependant.dependencies)
    query.update(SELLER_QUERIES.get(key, {}))
    client = TestClient(app, raise_server_exceptions=False)      # no "with": the lifespan never starts
    body = None if method in {"GET", "HEAD", "OPTIONS", "DELETE"} else SELLER_BODIES.get(key, {})
    return client.request(method, path, params=query, json=body, headers={"Authorization": "Bearer test"})


def _detail(response) -> str:
    if "json" not in response.headers.get("content-type", ""):
        return ""
    detail = response.json().get("detail")
    return detail if isinstance(detail, str) else ""


def test_the_list_has_the_four_headings_and_no_route_twice(manifest):
    assert set(manifest) == {"about", *HEADINGS}
    listed = [key for heading in HEADINGS for key in manifest[heading]]
    twice = sorted({key for key in listed if listed.count(key) > 1})
    assert twice == [], f"listed more than once: {twice}"
    for heading in HEADINGS:
        ordered = sorted(manifest[heading], key=lambda key: (key.split(" ", 1)[1], key))
        assert manifest[heading] == ordered, f"{heading} is not in path order"


def test_every_route_is_on_the_list_and_nothing_listed_is_gone(app, manifest):
    live = set(_routes(app))
    listed = {key for heading in HEADINGS for key in manifest[heading]}
    assert sorted(live - listed) == [], (
        "new routes: add each to tests/fixtures/route_access_manifest.json under INTERNAL, SELLER, PUBLIC or MACHINE")
    assert sorted(listed - live) == [], "listed routes that no longer exist: remove them from the list"


def test_every_internal_route_refuses_an_ordinary_seller(app, manifest):
    routes = _routes(app)
    not_refused, declared, called = [], 0, 0
    for key in manifest["INTERNAL"]:
        route = routes[key]
        if _staff_dependency(route):
            declared += 1
            continue
        response = _call_as_seller(app, key, route)
        switched_off_first = (key in SWITCH_FIRST and response.status_code == 404
                              and _handler_calls_the_staff_check(route))
        if response.status_code == 403 or switched_off_first:
            called += 1
        else:
            not_refused.append(f"{key}: a seller got {response.status_code} "
                               "(422: add a body to SELLER_BODIES so the call reaches the staff check)")
    assert not_refused == [], "\n".join(not_refused)
    assert declared >= 200 and called >= 30, f"the proof thinned out: declared={declared} called={called}"


def test_internal_routes_with_the_declared_check_answer_403_when_called(app, manifest):
    """The declared dependency is real: called through the app, the seller is refused before the handler.

    Left out: routes a switch closes before any check (404 or 409 with the switch off). They still carry the
    dependency, which the test above counts.
    """
    routes = _routes(app)
    wrong = []
    for key in manifest["INTERNAL"]:
        route = routes[key]
        if not _staff_dependency(route):
            continue
        response = _call_as_seller(app, key, route)
        if response.status_code not in {403, 404, 409}:
            wrong.append(f"{key}: {response.status_code}")
        elif response.status_code == 403 and _detail(response) not in STAFF_REFUSALS:
            wrong.append(f"{key}: 403 but not the staff refusal: {_detail(response)!r}")
    assert wrong == [], "\n".join(wrong)


def test_no_route_outside_internal_carries_the_staff_check(app, manifest):
    routes = _routes(app)
    wrong = [key for heading in ("SELLER", "PUBLIC", "MACHINE") for key in manifest[heading]
             if _staff_dependency(routes[key])]
    assert wrong == [], f"staff-only routes listed under another heading: {wrong}"


def test_public_and_machine_routes_ask_for_no_user_and_the_rest_do(app, manifest):
    routes = _routes(app)
    wrong = [f"{key} asks for a signed-in user" for heading in ("PUBLIC", "MACHINE") for key in manifest[heading]
             if _asks_for_a_user(routes[key])]
    wrong += [f"{key} asks for no user" for heading in ("INTERNAL", "SELLER") for key in manifest[heading]
              if not _asks_for_a_user(routes[key])]
    assert wrong == [], "\n".join(wrong)


def test_no_seller_route_answers_a_seller_with_the_staff_refusal(app, manifest):
    """A SELLER route that says "Platform administrator access required" is a seller feature closed to sellers.

    Routes that stop at request validation (422) before their own code runs are not reached by this call.
    """
    routes = _routes(app)
    closed, reached = [], 0
    for key in manifest["SELLER"]:
        response = _call_as_seller(app, key, routes[key])
        if _detail(response) in STAFF_REFUSALS:
            closed.append(f"{key}: {response.status_code} {_detail(response)}")
        if response.status_code != 422:
            reached += 1
    assert closed == [], "\n".join(closed)
    assert reached >= 60, f"only {reached} seller routes ran their own code: the seller fixture is broken"
