"""Admin routes for the two one-off Shopify jobs (SEO text re-sync, small pictures).

Same fakes as the module tests (tests/test_shopify_google_seo_text.py and
tests/test_listing_image_backfill.py). CLAUDE.md §13: admin only, exact confirm
word, report writes nothing, apply touches only the named products, limits,
time budget, a second apply is a no-op, audit failure stops before Shopify.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import access_control, shopify_google_channel
from app import listing_image_backfill as backfill
from app import listing_image_size as sizing
from app import shopify_ops
from app import shopify_seo_resync as seo_resync
from app.access_control import require_platform_admin_request
from app.auth import require_user
from test_listing_image_backfill import Database, Shop, jpeg
from test_shopify_google_seo_text import FakeShopify, _shop

ROOT = Path(__file__).resolve().parents[1]
USER = uuid4()
SEO_REPORT = "/api/v1/shopify/seo-resync/report"
SEO_APPLY = "/api/v1/shopify/seo-resync/apply"
IMG_REPORT = "/api/v1/shopify/small-images/report"
IMG_APPLY = "/api/v1/shopify/small-images/apply"


def gid(n):
    return f"gid://shopify/Product/{n}"


class OpsDb(Database):
    """The image test database plus SEO candidate rows and audit rows; refuses writes when read-only."""

    def __init__(self):
        super().__init__()
        self.seo_rows, self.audits, self.modes = [], [], []
        self.readonly = False
        self.fail_audit = False

    async def fetch(self, sql, *args):
        if sql == seo_resync.CANDIDATES_SQL:
            return list(self.seo_rows)
        return await super().fetch(sql, *args)

    async def fetchval(self, sql, *args):
        assert not (self.readonly and sql == backfill.RETIRE_SQL), "write in a read-only transaction"
        return await super().fetchval(sql, *args)

    async def fetchrow(self, sql, *args):
        assert not self.readonly, "write in a read-only transaction"
        return await super().fetchrow(sql, *args)

    async def execute(self, sql, *args):
        assert sql == shopify_ops.AUDIT_SQL
        assert not self.readonly, "write in a read-only transaction"
        if self.fail_audit:
            raise RuntimeError("audit insert refused")
        self.audits.append({"action": args[2], "entity_type": args[3], "run_id": args[4], "values": args[5]})


def with_session(client):
    @asynccontextmanager
    async def session():
        yield client

    client.session = session
    return client


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def env(monkeypatch):
    db = OpsDb()
    state = {"db": db, "shopify": None, "clients_made": 0, "clock": Clock(), "source": jpeg(251, 350),
             "google": []}

    @asynccontextmanager
    async def fake_user_connection(pool, user_id, request_id, *, readonly_snapshot=False):
        assert user_id == USER
        db.modes.append(readonly_snapshot)
        db.readonly = readonly_snapshot
        try:
            yield db
        finally:
            db.readonly = False

    def fake_client():
        state["clients_made"] += 1
        return with_session(state["shopify"])

    async def no_wait(seconds):
        return None

    async def admin_ok(connection):
        return {"access_role": "PLATFORM_ADMIN"}

    async def fetch_source(url):
        return state["source"]

    async def google(shopify, *, settings, product_id):
        state["google"].append(product_id)
        return {"status": "OFFERED_TO_GOOGLE"}

    monkeypatch.setattr(shopify_ops, "user_connection", fake_user_connection)
    monkeypatch.setattr(shopify_ops, "_client", fake_client)
    monkeypatch.setattr(shopify_ops, "require_platform_admin", admin_ok)
    monkeypatch.setattr(shopify_ops, "get_settings",
                        lambda: SimpleNamespace(shopify_google_publication_gid="gid://shopify/Publication/9"))
    monkeypatch.setattr(shopify_ops, "clock", state["clock"])
    monkeypatch.setattr(shopify_ops, "sleep", no_wait)
    monkeypatch.setattr(backfill.asyncio, "sleep", no_wait)
    monkeypatch.setattr(sizing, "fetch_source", fetch_source)
    monkeypatch.setattr(shopify_google_channel, "sync_google_channel", google)

    async def fake_upload(client, picture, *, filename, alt_text):
        client.uploads += 1
        file_id = f"gid://shopify/MediaImage/new{client.uploads}"
        client.files[file_id] = {"fileStatus": "READY", "size": (picture.width, picture.height)}
        return {"id": file_id, "fileStatus": "PROCESSING"}

    monkeypatch.setattr(sizing, "upload_picture", fake_upload)
    return state


def make_app(*, admin=True):
    app = FastAPI()
    app.include_router(shopify_ops.router)
    app.state.db_pool = object()

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.request_id = "ops-test"
        return await call_next(request)

    app.dependency_overrides[require_user] = lambda: SimpleNamespace(user_id=USER)
    if admin:
        app.dependency_overrides[require_platform_admin_request] = lambda: {"access_role": "PLATFORM_ADMIN"}
    return TestClient(app, raise_server_exceptions=False)


def seo_world(env, n=3):
    rows, products = _shop(n)
    env["db"].seo_rows = rows
    env["shopify"] = FakeShopify(products)
    return env["shopify"]


def small_card(env, n):
    shop = env["shopify"]
    if not isinstance(shop, Shop):
        shop = env["shopify"] = Shop()
    catalogue = uuid4()
    old = f"gid://shopify/MediaImage/old{n}"
    shop.add(gid(n), old, (251, 350))
    env["db"].listing(gid(n), catalogue=catalogue)
    env["db"].asset(catalogue, gid=old)
    return shop


# --- Access ------------------------------------------------------------------

def test_non_admin_is_refused_on_every_route_before_anything_runs(env, monkeypatch):
    class OwnerConnection:
        async def fetch(self, sql):
            return [{"user_id": "u", "owner_id": "o", "role": "OWNER", "membership_active": True,
                     "display_name": "Consignor", "owner_type": "CONSIGNOR", "owner_active": True,
                     "founder_slot": None, "founder_authorized": False}]

    @asynccontextmanager
    async def owner_connection(pool, user_id, request_id):
        yield OwnerConnection()

    monkeypatch.setattr(access_control, "user_connection", owner_connection)
    seo_world(env)
    client = make_app(admin=False)
    for method, path, body in (
        ("get", SEO_REPORT, None),
        ("post", SEO_APPLY, {"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(1)]}),
        ("get", IMG_REPORT, None),
        ("post", IMG_APPLY, {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(1)]}),
    ):
        response = client.request(method, path, json=body)
        assert response.status_code == 403, (path, response.text)
    assert env["clients_made"] == 0 and env["db"].modes == [] and env["db"].audits == []


def test_every_route_is_guarded_and_registered_with_the_shopify_admin_routes():
    paths = set()
    for route in shopify_ops.router.routes:
        paths.add(route.path)
        assert any(dep.dependency is require_platform_admin_request for dep in route.dependencies)
    assert paths == {SEO_REPORT, SEO_APPLY, IMG_REPORT, IMG_APPLY}
    main = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert ("app.include_router(shopify_ops_router, dependencies=[Depends(require_platform_admin_request)])"
            in main)
    module = (ROOT / "backend" / "app" / "shopify_ops.py").read_text(encoding="utf-8")
    for scheduled in ("create_task", "run_loop", "add_job", "@app.on_event"):
        assert scheduled not in module


# --- Confirm word and limits ----------------------------------------------------

@pytest.mark.parametrize("path,body", [
    (SEO_APPLY, {"product_ids": [gid(1)]}),
    (SEO_APPLY, {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(1)]}),
    (SEO_APPLY, {"confirm": "resync_seo_text", "product_ids": [gid(1)]}),
    (SEO_APPLY, {"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(n) for n in range(51)]}),
    (SEO_APPLY, {"confirm": "RESYNC_SEO_TEXT", "product_ids": []}),
    (SEO_APPLY, {"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(1), gid(1)]}),
    (SEO_APPLY, {"confirm": "RESYNC_SEO_TEXT", "product_ids": ["1"]}),
    (IMG_APPLY, {"product_ids": [gid(1)]}),
    (IMG_APPLY, {"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(1)]}),
    (IMG_APPLY, {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(n) for n in range(11)]}),
    (IMG_APPLY, {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(1), gid(1)]}),
])
def test_wrong_missing_confirm_and_over_limit_are_refused(env, path, body):
    shop = seo_world(env)
    response = make_app().post(path, json=body)
    assert response.status_code == 422
    assert env["clients_made"] == 0 and env["db"].modes == [] and env["db"].audits == []
    assert shop.updates == []


def test_report_limit_is_bounded(env):
    seo_world(env)
    assert make_app().get(SEO_REPORT, params={"limit": 101}).status_code == 422


# --- SEO text ---------------------------------------------------------------------

def test_seo_report_shows_before_and_after_and_writes_nothing(env):
    shop = seo_world(env, 3)
    response = make_app().get(SEO_REPORT)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "DRY_RUN" and body["counts"] == {"WOULD_UPDATE": 3}
    assert body["would_change_product_ids"] == [gid(0), gid(1), gid(2)]
    assert body["results"][0]["before"]["title"] != body["results"][0]["after"]["title"]
    assert body["remaining"] == 0 and body["next_after"] is None
    assert shop.updates == [] and env["db"].audits == []
    assert env["db"].modes and all(env["db"].modes)  # read-only snapshot only


def test_seo_apply_touches_only_the_named_products_and_audits(env):
    shop = seo_world(env, 3)
    response = make_app().post(SEO_APPLY, json={"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(1)]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"] == {"UPDATED": 1} and body["changed_product_ids"] == [gid(1)]
    assert [product for product, _ in shop.updates] == [gid(1)]
    assert all(set(payload) == {"seo"} for _, payload in shop.updates)
    assert [a["action"] for a in env["db"].audits] == ["SHOPIFY_SEO_RESYNC_REQUESTED", "SHOPIFY_SEO_RESYNC_APPLIED"]
    assert {a["entity_type"] for a in env["db"].audits} == {"SHOPIFY_OPS_RUN"}
    assert env["db"].audits[0]["run_id"] == env["db"].audits[1]["run_id"]
    assert str(env["db"].audits[0]["run_id"]) == body["audit_run_id"]


def test_seo_second_apply_changes_nothing(env):
    shop = seo_world(env, 2)
    client = make_app()
    payload = {"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(0), gid(1)]}
    assert client.post(SEO_APPLY, json=payload).json()["counts"] == {"UPDATED": 2}
    second = client.post(SEO_APPLY, json=payload).json()
    assert second["counts"] == {"UNCHANGED": 2} and second["changed_product_ids"] == []
    assert len(shop.updates) == 2


def test_seo_unknown_product_is_refused_with_nothing_changed(env):
    shop = seo_world(env, 2)
    response = make_app().post(SEO_APPLY, json={"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(0), gid(99)]})
    assert response.status_code == 422
    assert response.json()["detail"]["product_ids"] == [gid(99)]
    assert shop.updates == [] and env["db"].audits == []


def test_seo_audit_failure_stops_before_shopify_is_written(env):
    shop = seo_world(env, 1)
    env["db"].fail_audit = True
    response = make_app().post(SEO_APPLY, json={"confirm": "RESYNC_SEO_TEXT", "product_ids": [gid(0)]})
    assert response.status_code == 500
    assert shop.updates == []


class SlowShopify(FakeShopify):
    def __init__(self, products, clock, seconds):
        super().__init__(products)
        self.clock, self.seconds = clock, seconds

    async def get_product_snapshot(self, product_id):
        self.clock.now += self.seconds
        return await super().get_product_snapshot(product_id)


def test_seo_time_budget_reports_what_remains_and_pages_on(env):
    rows, products = _shop(4)
    env["db"].seo_rows = rows
    env["shopify"] = SlowShopify(products, env["clock"], 15)
    client = make_app()
    first = client.get(SEO_REPORT).json()
    # 0 s, 15 s and 30 s start a product; at 45 s the 40 s budget is used up.
    assert first["counts"] == {"WOULD_UPDATE": 3, "NOT_REACHED": 1} and first["time_budget_reached"] is True
    assert first["remaining"] == 1 and first["next_after"] == gid(2)
    env["clock"].now = 0
    second = client.get(SEO_REPORT, params={"after": first["next_after"]}).json()
    assert second["counts"] == {"WOULD_UPDATE": 1} and second["remaining"] == 0


def test_seo_apply_time_budget_leaves_the_rest_untouched(env):
    rows, products = _shop(3)
    env["db"].seo_rows = rows
    shop = env["shopify"] = SlowShopify(products, env["clock"], 15)  # before + after read = 30 s a product
    body = make_app().post(SEO_APPLY, json={"confirm": "RESYNC_SEO_TEXT",
                                            "product_ids": [gid(0), gid(1), gid(2)]}).json()
    assert body["counts"] == {"UPDATED": 2, "NOT_REACHED": 1}
    assert body["not_reached_product_ids"] == [gid(2)] and body["remaining"] == 1
    assert [product for product, _ in shop.updates] == [gid(0), gid(1)]


# --- Small pictures ------------------------------------------------------------------

def test_image_report_lists_fixes_and_ebay_listings_and_writes_nothing(env):
    shop = small_card(env, 1)
    small_card(env, 2)
    env["db"].ebay[env["db"].live[0]["inventory_id"]] = "110012345678"
    response = make_app().get(IMG_REPORT)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "DRY_RUN" and body["counts"] == {"WOULD_FIX": 2}
    assert body["would_change_product_ids"] == [gid(1), gid(2)]
    assert body["ebay_listings_probably_showing_old_picture"] == [
        {"product_id": gid(1), "status": "WOULD_FIX", "ebay_listing_ids": ["110012345678"]}]
    assert body["remaining"] == 0 and body["next_after"] is None
    assert shop.calls == [] and shop.uploads == 0
    assert env["db"].retired == [] and env["db"].inserted == [] and env["db"].audits == []
    assert env["db"].modes and all(env["db"].modes)


def test_image_apply_touches_only_the_named_product_and_audits(env):
    shop = small_card(env, 1)
    small_card(env, 2)
    response = make_app().post(IMG_APPLY, json={"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(1)]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"] == {"FIXED": 1} and body["changed_product_ids"] == [gid(1)]
    assert {call[1] for call in shop.calls} == {gid(1)}
    assert shop.products[gid(2)] == ["gid://shopify/MediaImage/old2"]
    assert env["google"] == [gid(1)]
    assert [a["action"] for a in env["db"].audits] == ["SHOPIFY_SMALL_IMAGES_REQUESTED",
                                                       "SHOPIFY_SMALL_IMAGES_APPLIED"]


def test_image_second_apply_changes_nothing(env):
    shop = small_card(env, 1)
    client = make_app()
    payload = {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(1)]}
    assert client.post(IMG_APPLY, json=payload).json()["counts"] == {"FIXED": 1}
    calls, uploads = list(shop.calls), shop.uploads
    second = client.post(IMG_APPLY, json=payload).json()
    assert second["counts"] == {"ALREADY_OK": 1} and second["changed_product_ids"] == []
    assert shop.calls == calls and shop.uploads == uploads and len(env["db"].inserted) == 1


def test_image_unknown_product_is_refused_with_nothing_changed(env):
    shop = small_card(env, 1)
    response = make_app().post(IMG_APPLY, json={"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(7)]})
    assert response.status_code == 422 and response.json()["detail"]["product_ids"] == [gid(7)]
    assert shop.calls == [] and env["db"].audits == []


def test_image_held_pictures_need_include_held(env):
    shop = small_card(env, 1)
    env["db"].assets[0]["provider_asset_id"] = "bandai:BT18-004:temporary-sale-reference"
    client = make_app()
    payload = {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [gid(1)]}
    assert client.post(IMG_APPLY, json=payload).json()["counts"] == {"HELD_FOR_CHECK": 1}
    assert shop.calls == []
    assert client.post(IMG_APPLY, json={**payload, "include_held": True}).json()["counts"] == {"FIXED": 1}


class SlowShop(Shop):
    def __init__(self, clock, seconds):
        super().__init__()
        self.clock, self.seconds, self.reads = clock, seconds, 0

    async def product_media_images(self, product_id):
        self.reads += 1
        self.clock.now += self.seconds
        return await super().product_media_images(product_id)


def test_image_report_time_budget_reports_what_remains_and_pages_on(env):
    env["shopify"] = SlowShop(env["clock"], 25)
    for n in (1, 2, 3):
        small_card(env, n)
    client = make_app()
    first = client.get(IMG_REPORT).json()
    assert first["counts"] == {"WOULD_FIX": 2, "NOT_REACHED": 1} and first["remaining"] == 1
    assert first["not_reached_product_ids"] == [gid(3)] and first["next_after"] == gid(2)
    env["clock"].now = 0
    second = client.get(IMG_REPORT, params={"after": first["next_after"]}).json()
    assert second["counts"] == {"WOULD_FIX": 1} and second["remaining"] == 0


def test_image_apply_time_budget_leaves_the_rest_untouched(env):
    shop = env["shopify"] = SlowShop(env["clock"], 25)
    for n in (1, 2):
        small_card(env, n)
    body = make_app().post(IMG_APPLY, json={"confirm": "ENLARGE_SMALL_IMAGES",
                                            "product_ids": [gid(1), gid(2)]}).json()
    # Planning both reads 50 s, so no picture is started: nothing half-done.
    assert body["counts"] == {"NOT_REACHED": 2} and body["remaining"] == 2
    assert shop.calls == [] and shop.uploads == 0 and env["db"].retired == []


def test_seo_retry_wait_never_runs_past_the_deadline():
    import asyncio

    from app.shopify_client import ShopifyApiError

    rows, products = _shop(1)
    clock = Clock()
    waits = []

    class Throttled(FakeShopify):
        async def get_product_snapshot(self, product_id):
            raise ShopifyApiError("throttled", status_code=429, retryable=True)

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    report = asyncio.run(seo_resync.resync_seo_text(
        seo_resync.group_products(rows), client=Throttled(products), apply=False,
        deadline=8.0, clock=clock, sleep=sleep))
    # First retry waits 5 s (inside the budget); the next would wait 10 s and is not tried.
    assert waits == [5.0] and report["counts"] == {"ERROR": 1}
