"""Plan 30 (owner decision 13 Dec 2026): One Piece listings whose picture is
Bandai's "SAMPLE"-watermarked card-list image are kept off the Google &
YouTube channel, for new listings (standing rule) and live ones (founder route).
"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from app import shopify_google_channel as google
from app import shopify_one_off_jobs as jobs
from app.shopify_client import ShopifyApiError

from test_listing_image_backfill import OWNER  # noqa: F401
from test_shopify_one_off_jobs import env  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[1]
PUBLICATION = "gid://shopify/Publication/9"


class Shop:
    def __init__(self, *, published=True, size=(600, 838), fail=None, stays=False):
        self.published = {}
        self.default = published
        self.size, self.fail, self.stays = size, fail, stays
        self.calls: list[tuple] = []

    @asynccontextmanager
    async def session(self):
        yield self

    async def product_featured_image_size(self, product_id):
        self.calls.append(("size", product_id))
        return self.size

    async def publish_product(self, *, product_id, publication_id):
        self.calls.append(("publish", product_id))
        self.published[product_id] = True

    async def unpublish_product(self, *, product_id, publication_id):
        self.calls.append(("unpublish", product_id))
        if self.fail:
            raise self.fail
        if not self.stays:
            self.published[product_id] = False

    async def product_published_on_publication(self, *, product_id, publication_id):
        return self.published.get(product_id, self.default)

    async def graphql(self, *, query, variables):
        return {"nodes": [{"id": gid, "publishedOnPublication": self.published.get(gid, self.default)}
                          for gid in variables["ids"]]}


SETTINGS = type("S", (), {"shopify_google_publication_gid": PUBLICATION})()


def _sync(shop, **kwargs):
    return asyncio.run(google.sync_google_channel(shop, settings=SETTINGS, product_id="gid://shopify/Product/1",
                                                  **kwargs))


# --- Standing rule at publication ---------------------------------------------

def test_withheld_listing_is_taken_off_google_whatever_its_picture_size() -> None:
    shop = Shop()
    result = _sync(shop, withhold_reason=google.SAMPLE_WATERMARK_PICTURE)
    assert result["status"] == google.SAMPLE_WATERMARK_PICTURE
    assert ("unpublish", "gid://shopify/Product/1") in shop.calls
    assert not any(call[0] in {"publish", "size"} for call in shop.calls)


def test_listing_without_a_reason_is_still_offered_as_before() -> None:
    shop = Shop(published=False)
    assert _sync(shop)["status"] == "OFFERED_TO_GOOGLE"
    assert ("publish", "gid://shopify/Product/1") in shop.calls


def test_withhold_that_does_not_read_back_is_an_error_not_a_failed_publication() -> None:
    assert _sync(Shop(stays=True), withhold_reason=google.SAMPLE_WATERMARK_PICTURE)["status"] == "ERROR"
    failing = Shop(fail=ShopifyApiError("Shopify is unavailable", retryable=True))
    assert _sync(failing, withhold_reason=google.SAMPLE_WATERMARK_PICTURE)["status"] == "ERROR"


class Conn:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if self.error:
            raise self.error
        return self.answer


def test_withhold_reason_comes_from_the_copies_own_picture_records() -> None:
    conn = Conn(answer=True)
    item = uuid4()
    assert asyncio.run(google.google_withhold_reason(conn, [item, None])) == google.SAMPLE_WATERMARK_PICTURE
    assert conn.calls == [(google.SAMPLE_WATERMARK_SQL, ([str(item)],))]
    none = Conn(answer=False)
    assert asyncio.run(google.google_withhold_reason(none, [item])) is None
    assert [sql for sql, _ in none.calls] == [google.SAMPLE_WATERMARK_SQL, google.PRE_RELEASE_STANDARD_SQL]
    assert asyncio.run(google.google_withhold_reason(Conn(answer=True), [])) is None


def test_a_failed_check_withholds_rather_than_offers() -> None:
    reason = asyncio.run(google.google_withhold_reason(Conn(error=RuntimeError("db")), [uuid4()]))
    assert reason == "WITHHOLD_CHECK_FAILED"


@pytest.mark.parametrize(("url", "sample"), [
    ("https://en.onepiece-cardgame.com/images/cardlist/card/OP07-029.png", True),
    ("https://www.onepiece-cardgame.com/images/cardlist/card/OP07-029_p1.png", True),
    ("http://onepiece-cardgame.com/x.png", True),
    ("https://onepiece-cardgame.com.evil.example/x.png", False),
    ("https://cdn.shopify.com/s/files/onepiece-cardgame.com.png", False),
    ("https://images.pokemontcg.io/sv3/211.png", False),
])
def test_sample_host_pattern(url, sample) -> None:
    # PostgreSQL's ~* uses the same syntax for this pattern; case-insensitive.
    assert bool(re.search(google.SAMPLE_WATERMARK_HOST_PATTERN, url, re.IGNORECASE)) is sample


def test_sql_keeps_listings_with_our_own_photo_on_google() -> None:
    sql = google.SAMPLE_WATERMARK_SQL
    assert "scope = 'INVENTORY_ITEM'" in sql and "and not exists" in sql
    assert "approval_status = 'APPROVED'" in sql and "revoked_at is null" in sql


def test_every_publish_point_asks_for_the_withhold_reason() -> None:
    pipeline = (ROOT / "backend/app/shopify_pipeline.py").read_text(encoding="utf-8")
    pooling = (ROOT / "backend/app/shopify_pooling.py").read_text(encoding="utf-8")
    for source in (pipeline, pooling):
        calls = source.count("await sync_google_channel(")
        assert calls and source.count("withhold_reason=await google_withhold_reason(") == calls


# --- Founder route for live listings ------------------------------------------

class SampleDb:
    def __init__(self, products, sample, pre_release=()):
        self.products, self.sample, self.pre_release = products, sample, set(pre_release)
        self.audits, self.readonly = [], []

    async def fetch(self, sql, *args):
        assert sql == jobs.GOOGLE_SAMPLE_CANDIDATES_SQL
        return [{"shopify_product_gid": gid, "links": json.dumps(links)} for gid, links in self.products.items()]

    async def fetchval(self, sql, *args):
        if sql == google.SAMPLE_WATERMARK_SQL:
            return any(link_id in self.sample for link_id in args[0])
        assert sql == google.PRE_RELEASE_STANDARD_SQL
        return any(link_id in self.pre_release for link_id in args[0])

    async def execute(self, sql, *args):
        assert sql == jobs.AUDIT_SQL
        self.audits.append(args)


def _world(env):
    a, b, c = (str(uuid4()) for _ in range(3))
    products = {
        "gid://shopify/Product/1": [{"link_id": str(uuid4()), "owner_id": str(OWNER), "inventory_id": a}],
        "gid://shopify/Product/2": [{"link_id": str(uuid4()), "owner_id": str(OWNER), "inventory_id": b},
                                    {"link_id": str(uuid4()), "owner_id": str(OWNER), "inventory_id": c}],
        "gid://shopify/Product/3": [{"link_id": str(uuid4()), "owner_id": str(OWNER), "inventory_id": str(uuid4())}],
    }
    env.db = SampleDb(products, sample={a, b})
    env.shop = Shop(published=True)
    env.shop.published["gid://shopify/Product/2"] = False  # already off Google
    return products


def test_report_counts_sample_listings_and_those_still_on_google_and_writes_nothing(env) -> None:
    _world(env)
    body = env.client.get("/api/v1/shopify/google-sample/report").json()
    assert body["sample_picture_listings"] == 2
    assert body["on_google_now"] == 1
    assert body["product_ids_to_apply"] == ["gid://shopify/Product/1"]
    assert not any(call[0] == "unpublish" for call in env.shop.calls)
    assert env.db.audits == []


def test_apply_withholds_named_listings_reads_back_and_audits_each_copy(env) -> None:
    _world(env)
    body = env.client.post("/api/v1/shopify/google-sample/apply", json={
        "confirm": jobs.GOOGLE_SAMPLE_CONFIRMATION,
        "product_ids": ["gid://shopify/Product/1", "gid://shopify/Product/2"]}).json()
    assert body["counts"] == {"WITHHELD": 2}
    assert [call for call in env.shop.calls if call[0] == "unpublish"] == [
        ("unpublish", "gid://shopify/Product/1"), ("unpublish", "gid://shopify/Product/2")]
    assert len(env.db.audits) == 3  # one per linked copy
    assert {args[2] for args in env.db.audits} == {"SHOPIFY_GOOGLE_CHANNEL_WITHHELD"}


def test_apply_refuses_listings_without_a_sample_picture_and_changes_nothing(env) -> None:
    _world(env)
    response = env.client.post("/api/v1/shopify/google-sample/apply", json={
        "confirm": jobs.GOOGLE_SAMPLE_CONFIRMATION,
        "product_ids": ["gid://shopify/Product/1", "gid://shopify/Product/3"]})
    assert response.status_code == 422
    assert env.shop.calls == []


def test_apply_needs_the_exact_confirmation_word_and_a_platform_admin(env) -> None:
    _world(env)
    bad = env.client.post("/api/v1/shopify/google-sample/apply", json={
        "confirm": "yes", "product_ids": ["gid://shopify/Product/1"]})
    assert bad.status_code == 422
    env.role = "OWNER"
    refused = env.client.get("/api/v1/shopify/google-sample/report")
    assert refused.status_code in {401, 403}
    assert env.shop.calls == []


class PreReleaseConn:
    async def fetchval(self, sql, *args):
        return sql == google.PRE_RELEASE_STANDARD_SQL


def test_pre_release_with_the_standard_print_picture_is_withheld() -> None:
    reason = asyncio.run(google.google_withhold_reason(PreReleaseConn(), [uuid4()]))
    assert reason == google.PRE_RELEASE_STANDARD_PICTURE


def test_pre_release_rule_matches_only_bandai_dragon_ball_card_list_pictures() -> None:
    import re
    pattern = re.compile(google.STANDARD_PRINT_HOST_PATTERN, re.I)
    assert pattern.search("https://www.dbs-cardgame.com/images/cardlist/cardimg/BT18-004.png")
    assert not pattern.search("https://dbs-cardgame.com.evil.example/images/cardlist/x.png")
    assert "pre-?release" in google.PRE_RELEASE_STANDARD_SQL


def test_report_and_apply_include_pre_release_listings(env) -> None:
    a = str(uuid4())
    products = {"gid://shopify/Product/9": [{"link_id": str(uuid4()), "owner_id": str(OWNER), "inventory_id": a}]}
    env.db = SampleDb(products, sample=set(), pre_release={a})
    env.shop = Shop(published=True)
    body = env.client.get("/api/v1/shopify/google-sample/report").json()
    assert body["reasons"][google.PRE_RELEASE_STANDARD_PICTURE] == 1
    assert body["product_ids_to_apply"] == ["gid://shopify/Product/9"]
    applied = env.client.post("/api/v1/shopify/google-sample/apply", json={
        "confirm": jobs.GOOGLE_SAMPLE_CONFIRMATION, "product_ids": ["gid://shopify/Product/9"]}).json()
    assert applied["counts"] == {"WITHHELD": 1}


def test_a_bandai_picture_still_waiting_for_approval_is_withheld_too() -> None:
    # 24 Dec 2026: six live One Piece listings showed a SAMPLE picture whose
    # record was PENDING, so the approved-only check left them on Google.
    for sql in (google.SAMPLE_WATERMARK_SQL, google.PRE_RELEASE_STANDARD_SQL):
        assert "a.approval_status in ('APPROVED', 'PENDING') and a.revoked_at is null" in sql
        assert "REJECTED" not in sql
    # Only our own approved photo keeps a listing on Google.
    own_photo = google.SAMPLE_WATERMARK_SQL.split("and not exists", 1)[1]
    assert "approval_status = 'APPROVED'" in own_photo and "PENDING" not in own_photo
