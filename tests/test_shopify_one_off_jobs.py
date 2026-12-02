"""Founder routes for the SEO text re-sync and the small-picture backfill.

CLAUDE.md §13: non-admin refused, wrong/missing confirmation refused, report
writes nothing, apply touches only the named products, over-limit refused,
unknown product refused, time budget honoured (incl. a retry wait that would
pass it), idempotent second apply, audit rows written per linked item, and the
routes keep working with production-like variables present (the fakes, never
real Shopify or a real database, are used).

The Shopify and database fakes are the ones the two jobs' own tests use.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import access_control
from app import listing_image_size as sizing
from app import shopify_google_channel
from app import shopify_one_off_jobs as jobs
from app.auth import AuthenticatedUser, require_user
from app.shopify_client import ShopifyApiError
from app.shopify_seo_resync import CANDIDATES_SQL, group_products, resync_seo_text

from test_listing_image_backfill import OWNER, USER, small_card, world  # noqa: F401 - world is a fixture
from test_shopify_google_seo_text import FakeShopify, _card, _live, _row

SEO = "/api/v1/shopify/seo-resync"
IMAGES = "/api/v1/shopify/small-images"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SeoShop(FakeShopify):
    """FakeShopify from the SEO tests, plus a session and an optional clock tick per read."""

    def __init__(self, products, *, clock=None, tick=0.0, **kwargs):
        super().__init__(products, **kwargs)
        self.clock, self.tick, self.reads = clock, tick, []

    @asynccontextmanager
    async def session(self):
        yield self

    async def get_product_snapshot(self, product_id):
        self.reads.append(product_id)
        if self.clock is not None:
            self.clock.now += self.tick
        return await super().get_product_snapshot(product_id)


class Db:
    """One fake connection for the routes: SEO candidates, the backfill's own fake, audit inserts."""

    def __init__(self, seo_rows=None, backfill=None):
        self.seo_rows, self.backfill = seo_rows or [], backfill
        self.audits, self.readonly = [], []

    async def fetch(self, sql, *args):
        if sql == CANDIDATES_SQL:
            return list(self.seo_rows)
        return await self.backfill.fetch(sql, *args)

    async def fetchval(self, sql, *args):
        return await self.backfill.fetchval(sql, *args)

    async def fetchrow(self, sql, *args):
        return await self.backfill.fetchrow(sql, *args)

    async def execute(self, sql, *args):
        assert sql == jobs.AUDIT_SQL, sql
        owner, actor, action, entity, old, new, notes = args
        self.audits.append({"owner_id": owner, "actor": actor, "action": action, "entity_id": entity,
                            "old": old, "new": new})


@pytest.fixture
def env(monkeypatch):
    """App with the real router and the real platform-admin dependency over fakes."""
    # Production-like variables present, as in Railway's pre-deploy: nothing may read them.
    for name, value in {"TCG_SHOPIFY_SHOP_DOMAIN": "real-shop.myshopify.com", "TCG_SHOPIFY_CLIENT_ID": "real-id",
                        "TCG_SHOPIFY_CLIENT_SECRET": "real-secret",
                        "TCG_DATABASE_URL": "postgresql://prod.invalid/db"}.items():
        monkeypatch.setenv(name, value)
    state = SimpleNamespace(role="PLATFORM_ADMIN", db=Db(), shop=None, clients=0, clock=Clock(), slept=[])

    @asynccontextmanager
    async def fake_user_connection(pool, user_id, request_id, *, readonly_snapshot=False):
        assert user_id == USER
        state.db.readonly.append(readonly_snapshot)
        yield state.db

    async def fake_context(connection):
        return {"access_role": state.role}

    def fake_client(settings):
        state.clients += 1
        return state.shop

    async def fake_sleep(seconds):
        state.slept.append(seconds)
        state.clock.now += seconds

    monkeypatch.setattr(access_control, "user_connection", fake_user_connection)
    monkeypatch.setattr(access_control, "current_access_context", fake_context)
    monkeypatch.setattr(jobs, "user_connection", fake_user_connection)
    monkeypatch.setattr(jobs, "shopify_client_for", fake_client)
    monkeypatch.setattr(jobs, "get_settings", lambda: SimpleNamespace(
        shopify_google_publication_gid="gid://shopify/Publication/9"))
    monkeypatch.setattr(jobs, "clock", state.clock)
    monkeypatch.setattr(jobs, "sleep", fake_sleep)
    app = FastAPI()
    app.state.db_pool = object()
    app.include_router(jobs.router)

    @app.middleware("http")
    async def request_id(request, call_next):  # as the real app's middleware does
        request.state.request_id = "test-request"
        return await call_next(request)

    app.dependency_overrides[require_user] = lambda: AuthenticatedUser(user_id=USER, session_id="s")
    state.client = TestClient(app)
    return state


def seo_world(env, n=3, **shop_kwargs):
    rows, products = [], {}
    for index in range(n):
        item = _card(inventory_code=f"INV-{index}", card_number=f"{index:03d}/197", id=str(uuid4()),
                     owner_id=str(OWNER))
        gid = f"gid://shopify/Product/{index + 1}"
        row = _row(gid, item)
        row.update(link_id=uuid4(), link_owner_id=OWNER)
        rows.append(row)
        products[gid] = _live(gid, item)
    env.db = Db(seo_rows=rows)
    env.shop = SeoShop(products, **shop_kwargs)
    return rows, products


def apply_seo(env, ids, confirm="RESYNC_SEO_TEXT"):
    return env.client.post(f"{SEO}/apply", json={"confirm": confirm, "product_ids": ids})


# --- access -------------------------------------------------------------------

@pytest.mark.parametrize("method,path,body", [
    ("get", f"{SEO}/report", None),
    ("post", f"{SEO}/apply", {"confirm": "RESYNC_SEO_TEXT", "product_ids": ["gid://shopify/Product/1"]}),
    ("get", f"{IMAGES}/report", None),
    ("post", f"{IMAGES}/apply", {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": ["gid://shopify/Product/1"]}),
])
def test_non_admin_is_refused_before_anything_runs(env, method, path, body):
    seo_world(env)
    env.role = "OWNER"
    response = getattr(env.client, method)(path, **({"json": body} if body else {}))
    assert response.status_code == 403
    assert env.clients == 0 and env.shop.reads == [] and env.shop.updates == [] and env.db.audits == []


def test_main_registers_the_router_with_the_platform_admin_dependency():
    from pathlib import Path
    main = (Path(__file__).resolve().parents[1] / "backend" / "app" / "main.py").read_text()
    assert ("app.include_router(shopify_one_off_jobs_router, dependencies=[Depends(require_platform_admin_request)])"
            in main)
    assert [d.dependency for d in jobs.router.dependencies] == [access_control.require_platform_admin_request]


def test_unconfigured_shopify_is_a_clear_503():
    settings = SimpleNamespace(shopify_shop_domain=None, shopify_client_id=None, shopify_client_secret=None)
    with pytest.raises(jobs.HTTPException) as caught:
        jobs.shopify_client_for(settings)
    assert caught.value.status_code == 503


# --- SEO re-sync ----------------------------------------------------------------

def test_seo_report_lists_before_and_after_and_writes_nothing(env):
    seo_world(env)
    response = env.client.get(f"{SEO}/report", params={"limit": 2})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "DRY_RUN" and body["counts"] == {"WOULD_UPDATE": 2, "NOT_REACHED": 1}
    assert body["product_ids_to_apply"] == ["gid://shopify/Product/1", "gid://shopify/Product/2"]
    first = body["would_change"][0]
    assert first["before"]["title"].startswith("Tyranitar ex | 211/197") and first["after"]["title"] != \
        first["before"]["title"]
    assert body["products_not_checked"] == 1 and body["resume_after"] == "gid://shopify/Product/2"
    assert env.shop.updates == [] and env.db.audits == []
    assert env.db.readonly == [False, True]  # admin check, then the candidates in a read-only snapshot
    # Paging: the next report starts after the last product looked at.
    nxt = env.client.get(f"{SEO}/report", params={"after": body["resume_after"]}).json()
    assert nxt["product_ids_to_apply"] == ["gid://shopify/Product/3"] and nxt["resume_after"] is None


@pytest.mark.parametrize("body", [
    {"product_ids": ["gid://shopify/Product/1"]},
    {"confirm": "resync_seo_text", "product_ids": ["gid://shopify/Product/1"]},
    {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": ["gid://shopify/Product/1"]},
    {"confirm": "RESYNC_SEO_TEXT", "product_ids": []},
    {"confirm": "RESYNC_SEO_TEXT", "product_ids": ["1"]},
])
def test_seo_apply_needs_the_exact_confirmation_and_product_ids(env, body):
    seo_world(env)
    assert env.client.post(f"{SEO}/apply", json=body).status_code == 422
    assert env.clients == 0 and env.shop.updates == []


def test_seo_apply_refuses_more_than_fifty(env):
    seo_world(env)
    ids = [f"gid://shopify/Product/{n}" for n in range(1, 52)]
    assert apply_seo(env, ids).status_code == 422
    assert env.clients == 0 and env.shop.updates == []


def test_seo_apply_refuses_an_unknown_product_and_changes_nothing(env):
    seo_world(env)
    response = apply_seo(env, ["gid://shopify/Product/1", "gid://shopify/Product/999"])
    assert response.status_code == 422
    assert response.json()["detail"]["product_ids"] == ["gid://shopify/Product/999"]
    assert env.clients == 0 and env.shop.updates == [] and env.db.audits == []


def test_seo_apply_touches_only_the_named_products_and_audits_each_link(env):
    rows, products = seo_world(env)
    response = apply_seo(env, ["gid://shopify/Product/2"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"] == {"UPDATED": 1} and body["remaining_product_ids"] == []
    [product] = body["products"]
    assert product["status"] == "UPDATED" and product["audit_recorded"] is True
    assert product["after"] == products["gid://shopify/Product/2"]["seo"]
    assert [gid for gid, _ in env.shop.updates] == ["gid://shopify/Product/2"]
    assert all(set(change) == {"seo"} for _, change in env.shop.updates)  # SEO only
    assert set(env.shop.reads) == {"gid://shopify/Product/2"}
    [audit] = env.db.audits
    assert audit["action"] == "SHOPIFY_SEO_TEXT_RESYNCED" and audit["entity_id"] == rows[1]["link_id"]
    assert audit["owner_id"] == OWNER and audit["actor"] == USER


def test_seo_second_apply_changes_nothing(env):
    seo_world(env)
    ids = ["gid://shopify/Product/1", "gid://shopify/Product/3"]
    assert apply_seo(env, ids).json()["counts"] == {"UPDATED": 2}
    updates, audits = len(env.shop.updates), len(env.db.audits)
    again = apply_seo(env, ids).json()
    assert again["counts"] == {"UNCHANGED": 2}
    assert len(env.shop.updates) == updates and len(env.db.audits) == audits


def test_seo_apply_stops_at_a_read_back_mismatch_and_says_what_remains(env):
    seo_world(env, truncate_title_to=20)
    ids = ["gid://shopify/Product/1", "gid://shopify/Product/2", "gid://shopify/Product/3"]
    body = apply_seo(env, ids).json()
    assert body["stopped"] == "READ_BACK_MISMATCH" and body["counts"] == {"MISMATCH": 1}
    assert body["remaining_product_ids"] == ids[1:]
    assert len(env.shop.updates) == 1
    assert env.db.audits[0]["action"] == "SHOPIFY_SEO_TEXT_RESYNC_UNVERIFIED"


def test_seo_apply_honours_the_time_budget(env, monkeypatch):
    monkeypatch.setattr(jobs, "SEO_TIME_BUDGET_SECONDS", 45.0)
    seo_world(env, n=6, clock=env.clock, tick=20.0)
    ids = [f"gid://shopify/Product/{n}" for n in range(1, 7)]
    body = apply_seo(env, ids).json()
    # Product 1: reads at 20 s and 40 s; product 2 starts at 40.5 s (< 45) and finishes; none after.
    assert body["counts"] == {"UPDATED": 2, "NOT_REACHED": 4}
    assert body["time_budget_reached"] is True and body["stopped"] is None
    assert body["remaining_product_ids"] == ids[2:]
    assert [gid for gid, _ in env.shop.updates] == ids[:2] and len(env.db.audits) == 2
    assert env.slept == [0.5]  # the script's pacing between products


def test_seo_report_honours_the_time_budget(env):
    seo_world(env, n=5, clock=env.clock, tick=30.0)
    body = env.client.get(f"{SEO}/report", params={"limit": 50}).json()
    assert body["counts"] == {"WOULD_UPDATE": 2, "NOT_REACHED": 3}
    assert body["time_budget_reached"] and body["products_not_checked"] == 3
    assert body["resume_after"] == "gid://shopify/Product/2"


class Throttled(FakeShopify):
    def __init__(self, products, *, clock, throttle_on):
        super().__init__(products)
        self.clock, self.throttle_on, self.calls = clock, throttle_on, []

    async def get_product_snapshot(self, product_id):
        self.calls.append("read")
        if self.throttle_on == "read" or (self.throttle_on == "read_back" and len(self.calls) > 1):
            raise ShopifyApiError("Throttled", status_code=429, retryable=True)
        return await super().get_product_snapshot(product_id)


def _products(n=2):
    rows, live = [], {}
    for index in range(n):
        item = _card(inventory_code=f"INV-{index}", card_number=f"{index:03d}/197")
        gid = f"gid://shopify/Product/{index + 1}"
        rows.append(_row(gid, item))
        live[gid] = _live(gid, item)
    return group_products(rows), live


async def _no_sleep(seconds):
    raise AssertionError("no retry wait may begin past the deadline")


def test_a_retry_wait_past_the_deadline_is_not_begun_and_nothing_is_written():
    products, live = _products()
    clock = Clock()
    shop = Throttled(live, clock=clock, throttle_on="read")
    report = asyncio.run(resync_seo_text(products, client=shop, apply=True, deadline=clock.now + 3,
                                         clock=clock, sleep=_no_sleep))
    assert report["counts"] == {"NOT_REACHED": 2} and report["time_budget_reached"] is True
    assert report["results"][0]["reason"] == "TIME_BUDGET" and shop.updates == []


def test_a_write_not_read_back_in_time_stops_the_run_and_is_reported():
    products, live = _products()
    clock = Clock()
    shop = Throttled(live, clock=clock, throttle_on="read_back")
    written = []

    async def on_written(product, result):
        written.append(result["status"])

    report = asyncio.run(resync_seo_text(products, client=shop, apply=True, deadline=clock.now + 3,
                                         clock=clock, sleep=_no_sleep, on_written=on_written))
    assert report["stopped"] == "TIME_BUDGET_BEFORE_READ_BACK"
    assert report["results"][0]["status"] == "ERROR" and len(shop.updates) == 1 and written == ["ERROR"]
    assert len(report["results"]) == 1  # product 2 never started


def test_without_a_deadline_the_script_behaviour_is_unchanged():
    products, live = _products()
    shop = FakeShopify(live)
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    report = asyncio.run(resync_seo_text(products, client=shop, apply=True, sleep=sleep))
    assert report["counts"] == {"UPDATED": 2} and report["time_budget_reached"] is False
    assert waits == [0.5]


# --- small pictures -------------------------------------------------------------

@pytest.fixture
def images(env, world, monkeypatch):  # noqa: F811 - world fixture from the backfill tests
    shop = world["shop"]

    @asynccontextmanager
    async def session():
        yield shop

    shop.session = session
    env.shop = shop
    env.db = Db(backfill=world["db"])
    monkeypatch.setattr(shopify_google_channel, "sync_google_channel", world["google_sync"])
    monkeypatch.setattr(sizing, "fetch_source", world["fetch"])
    world["env"] = env
    shop.reads, shop.updates = [], []  # for the shared access test's assertions
    return world


def cards(world, n):
    ids = []
    for index in range(1, n + 1):
        product = f"gid://shopify/Product/{index}"
        small_card(world, product=product, old=f"gid://shopify/MediaImage/old{index}")
        world["db"].live[-1]["link_id"] = uuid4()
        ids.append(product)
    return ids


def apply_images(env, ids, confirm="ENLARGE_SMALL_IMAGES", **extra):
    return env.client.post(f"{IMAGES}/apply", json={"confirm": confirm, "product_ids": ids, **extra})


def test_images_report_is_the_dry_run_and_writes_nothing(images):
    env = images["env"]
    ids = cards(images, 2)
    images["db"].ebay[images["db"].live[0]["inventory_id"]] = "1234567890"
    body = env.client.get(f"{IMAGES}/report").json()
    assert body["mode"] == "DRY_RUN" and body["counts"] == {"WOULD_FIX": 2}
    assert body["product_ids_to_fix"] == ids and body["products_not_checked"] == 0
    assert body["ebay_listings_probably_showing_old_picture"] == [
        {"product_id": ids[0], "status": "WOULD_FIX", "ebay_listing_ids": ["1234567890"]}]
    assert images["shop"].calls == [] and images["shop"].uploads == 0
    assert images["db"].retired == [] and images["db"].inserted == [] and env.db.audits == []


@pytest.mark.parametrize("body", [
    {"product_ids": ["gid://shopify/Product/1"]},
    {"confirm": "RESYNC_SEO_TEXT", "product_ids": ["gid://shopify/Product/1"]},
    {"confirm": "ENLARGE_SMALL_IMAGES", "product_ids": [f"gid://shopify/Product/{n}" for n in range(1, 12)]},
])
def test_images_apply_refuses_wrong_confirmation_and_over_limit(images, body):
    env = images["env"]
    cards(images, 1)
    assert env.client.post(f"{IMAGES}/apply", json=body).status_code == 422
    assert env.clients == 0 and images["shop"].calls == []


def test_images_apply_refuses_an_unknown_product(images):
    env = images["env"]
    cards(images, 1)
    response = apply_images(env, ["gid://shopify/Product/1", "gid://shopify/Product/77"])
    assert response.status_code == 422 and "Product/77" in response.json()["detail"]["message"]
    assert images["shop"].calls == [] and images["db"].retired == []


def test_images_apply_touches_only_the_named_products_and_audits(images):
    env = images["env"]
    ids = cards(images, 3)
    body = apply_images(env, [ids[1]]).json()
    assert body["counts"] == {"FIXED": 1} and body["remaining_product_ids"] == []
    assert {call[1] for call in images["shop"].calls} == {ids[1]}
    assert images["shop"].products[ids[0]] == ["gid://shopify/MediaImage/old1"]
    assert images["shop"].products[ids[2]] == ["gid://shopify/MediaImage/old3"]
    [audit] = env.db.audits
    assert audit["action"] == "SHOPIFY_LISTING_IMAGE_ENLARGED" and audit["owner_id"] == OWNER
    assert audit["entity_id"] == images["db"].live[1]["link_id"]
    assert body["results"][0]["audit_recorded"] is True and "picture" not in body["results"][0]


def test_images_held_pictures_need_include_held(images):
    env = images["env"]
    small_card(images, provider_asset_id="bt-pre:temporary-sale-reference")
    images["db"].live[-1]["link_id"] = uuid4()
    assert apply_images(env, ["gid://shopify/Product/1"]).json()["counts"] == {"HELD_FOR_CHECK": 1}
    assert images["shop"].calls == []
    assert apply_images(env, ["gid://shopify/Product/1"], include_held=True).json()["counts"] == {"FIXED": 1}


def test_images_second_apply_changes_nothing(images):
    env = images["env"]
    ids = cards(images, 2)
    assert apply_images(env, ids).json()["counts"] == {"FIXED": 2}
    calls, uploads, audits = list(images["shop"].calls), images["shop"].uploads, len(env.db.audits)
    again = apply_images(env, ids).json()
    assert again["counts"] == {"ALREADY_OK": 2} and again["remaining_product_ids"] == []
    assert images["shop"].calls == calls and images["shop"].uploads == uploads and len(env.db.audits) == audits


def test_images_apply_honours_the_time_budget(images, monkeypatch):
    env = images["env"]
    monkeypatch.setattr(jobs, "IMAGES_TIME_BUDGET_SECONDS", 35.0)
    ids = cards(images, 3)
    shop = images["shop"]
    real = shop.product_media_images

    async def slow(product_id):
        env.clock.now += 10.0
        return await real(product_id)

    shop.product_media_images = slow
    body = apply_images(env, ids).json()
    # Checks at 10/20/30 s; the first picture starts at 30 s and finishes; the rest wait.
    assert body["counts"] == {"FIXED": 1, "NOT_REACHED": 2}
    assert body["time_budget_reached"] is True and body["remaining_product_ids"] == ids[1:]
    assert {call[1] for call in shop.calls} == {ids[0]} and len(env.db.audits) == 1
    # A later call carries on from the same state.
    env.clock.now += 1000
    shop.product_media_images = real
    assert apply_images(env, ids[1:]).json()["counts"] == {"FIXED": 2}


def test_images_report_honours_the_time_budget_and_pages(images, monkeypatch):
    env = images["env"]
    monkeypatch.setattr(jobs, "IMAGES_TIME_BUDGET_SECONDS", 35.0)
    ids = cards(images, 5)
    shop = images["shop"]
    real = shop.product_media_images

    async def slow(product_id):
        env.clock.now += 20.0
        return await real(product_id)

    shop.product_media_images = slow
    body = env.client.get(f"{IMAGES}/report").json()
    assert body["products_checked"] == 2 and body["products_not_checked"] == 3
    assert body["resume_after"] == ids[1] and body["time_budget_reached"] is True
    nxt = env.client.get(f"{IMAGES}/report", params={"after": body["resume_after"]}).json()
    assert nxt["product_ids_to_fix"][0] == ids[2]
    assert shop.calls == [] and shop.uploads == 0


def test_images_report_pages_with_next_after_until_done(images):
    env = images["env"]
    ids = cards(images, 5)
    first = env.client.get(f"{IMAGES}/report", params={"limit": 2}).json()
    assert first["product_ids_to_fix"] == ids[:2] and first["next_after"] == ids[1]
    second = env.client.get(f"{IMAGES}/report", params={"limit": 2, "after": first["next_after"]}).json()
    assert second["product_ids_to_fix"] == ids[2:4] and second["next_after"] == ids[3]
    last = env.client.get(f"{IMAGES}/report", params={"limit": 2, "after": second["next_after"]}).json()
    assert last["product_ids_to_fix"] == ids[4:] and last["next_after"] is None
    assert env.client.get(f"{IMAGES}/report", params={"limit": 1001}).status_code == 422
