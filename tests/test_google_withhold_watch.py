"""Scheduled check that keeps rule-withheld listings off Google (shopify_google_watch.py).

Owner request 29 Dec 2026. The rule and the founder route are covered in
test_plan30_google_sample.py; this covers the loop's pass and the PENDING-picture gap.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from app import shopify_google_channel as google
from app import shopify_google_watch as watch
from app import shopify_one_off_jobs as jobs
from app.shopify_client import ShopifyApiError

ROOT = Path(__file__).resolve().parents[1]
PUBLICATION = "gid://shopify/Publication/9"
SETTINGS = type("S", (), {"shopify_google_publication_gid": PUBLICATION})()
ACTOR = uuid4()
OWNER = str(uuid4())


async def _no_sleep(_seconds):
    return None


class Shop:
    def __init__(self, on_google=(), fail=(), stays=()):
        self.on_google, self.fail, self.stays = set(on_google), set(fail), set(stays)
        self.calls: list[tuple] = []

    async def graphql(self, *, query, variables):
        assert variables["publication"] == PUBLICATION and len(variables["ids"]) <= 50
        return {"nodes": [{"id": gid, "publishedOnPublication": gid in self.on_google} for gid in variables["ids"]]}

    async def unpublish_product(self, *, product_id, publication_id):
        assert publication_id == PUBLICATION
        self.calls.append(("unpublish", product_id))
        if product_id in self.fail:
            raise ShopifyApiError("Shopify is unavailable", retryable=True)
        if product_id not in self.stays:
            self.on_google.discard(product_id)

    async def product_published_on_publication(self, *, product_id, publication_id):
        return product_id in self.on_google

    def __getattr__(self, name):  # any other Shopify write is a test failure
        raise AssertionError(f"unexpected Shopify call: {name}")


class Db:
    """products: {gid: [inventory ids]}; sample / pre_release / broken: sets of inventory ids."""

    def __init__(self, products, sample=(), pre_release=(), broken=(), audit_fails=False):
        self.links = {gid: [{"link_id": str(uuid4()), "owner_id": OWNER, "inventory_id": item} for item in items]
                      for gid, items in products.items()}
        self.sample, self.pre_release, self.broken = set(sample), set(pre_release), set(broken)
        self.audit_fails, self.audits, self.readonly = audit_fails, [], []

    async def fetch(self, sql, *args):
        assert sql == jobs.GOOGLE_SAMPLE_CANDIDATES_SQL
        return [{"shopify_product_gid": gid, "links": json.dumps(links)} for gid, links in self.links.items()]

    async def fetchval(self, sql, ids):
        if set(ids) & self.broken:
            raise RuntimeError("db")
        wanted = self.sample if sql == google.SAMPLE_WATERMARK_SQL else self.pre_release
        return bool(set(ids) & wanted)

    async def execute(self, sql, *args):
        assert sql == jobs.AUDIT_SQL
        if self.audit_fails:
            raise RuntimeError("audit")
        self.audits.append(args)


@pytest.fixture
def db(monkeypatch):
    holder = {}

    @asynccontextmanager
    async def fake_connection(pool, user_id, request_id, *, readonly_snapshot=False):
        assert user_id == ACTOR
        pool.readonly.append(readonly_snapshot)
        yield pool

    monkeypatch.setattr(watch, "user_connection", fake_connection)
    return holder


def _pass(database, shop, **kwargs):
    return asyncio.run(watch.run_pass(database, shop, SETTINGS, ACTOR, sleep=_no_sleep, **kwargs))


def _gid(number):
    return f"gid://shopify/Product/{number}"


def test_rule_counts_a_picture_still_awaiting_review() -> None:
    first, own_photo = google.SAMPLE_WATERMARK_SQL.split("and not exists(")
    assert "a.approval_status in ('APPROVED', 'PENDING')" in first and "revoked_at is null" in first
    # Our own photo must still be an approved one to keep a listing on Google.
    assert "a.approval_status = 'APPROVED'" in own_photo and "PENDING" not in own_photo


def test_pass_removes_withheld_listings_from_google_only_reads_back_and_audits_each_copy(db) -> None:
    a, b, c, d, e = (str(uuid4()) for _ in range(5))
    database = Db({_gid(1): [a], _gid(2): [b, c], _gid(3): [d], _gid(4): [e]}, sample={a, b}, pre_release={d})
    shop = Shop(on_google={_gid(1), _gid(2), _gid(4)})  # 3 is withheld but already off; 4 is clean
    result = _pass(database, shop)
    assert result["counts"] | {} == {"withheld_by_rule": 3, "on_google": 2, "removed": 2, "still_on_google": 0,
                                     "errors": 0, "audit_missing": 0, "left_for_next_pass": 0}
    assert shop.calls == [("unpublish", _gid(1)), ("unpublish", _gid(2))]
    assert shop.on_google == {_gid(4)}  # the clean listing stays offered
    assert len(database.audits) == 3  # one per linked copy
    assert {args[2] for args in database.audits} == {"SHOPIFY_GOOGLE_CHANNEL_WITHHELD"}
    assert {args[1] for args in database.audits} == {ACTOR}
    assert all(json.loads(args[5])["source"] == "SCHEDULED_WATCH" for args in database.audits)
    assert database.readonly[0] is True  # the rule is read in a read-only snapshot


def test_second_pass_changes_and_audits_nothing(db) -> None:
    a = str(uuid4())
    database, shop = Db({_gid(1): [a]}, sample={a}), Shop(on_google={_gid(1)})
    _pass(database, shop)
    again = _pass(database, shop)
    assert again["counts"]["removed"] == 0 and again["counts"]["on_google"] == 0
    assert shop.calls == [("unpublish", _gid(1))] and len(database.audits) == 1


def test_a_failed_check_never_takes_a_listing_off_google(db) -> None:
    a = str(uuid4())
    database, shop = Db({_gid(1): [a]}, broken={a}), Shop(on_google={_gid(1)})
    result = _pass(database, shop)
    assert result["counts"]["withheld_by_rule"] == 0 and shop.calls == [] and database.audits == []


def test_shopify_failure_on_one_listing_does_not_stop_the_rest_and_is_recorded(db) -> None:
    a, b, c = (str(uuid4()) for _ in range(3))
    database = Db({_gid(1): [a], _gid(2): [b], _gid(3): [c]}, sample={a, b, c})
    shop = Shop(on_google={_gid(1), _gid(2), _gid(3)}, fail={_gid(1)}, stays={_gid(2)})
    counts = _pass(database, shop)["counts"]
    assert (counts["errors"], counts["still_on_google"], counts["removed"]) == (1, 1, 1)
    by_status = {json.loads(args[5])["status"]: json.loads(args[5])["google"] for args in database.audits}
    assert by_status == {"ERROR": True, "STILL_ON_GOOGLE": True, "WITHHELD": False}


def test_missing_audit_is_counted_not_hidden(db) -> None:
    a = str(uuid4())
    database, shop = Db({_gid(1): [a]}, sample={a}, audit_fails=True), Shop(on_google={_gid(1)})
    counts = _pass(database, shop)["counts"]
    assert counts["removed"] == 1 and counts["audit_missing"] == 1


def test_one_pass_removes_at_most_the_cap(db) -> None:
    items = {_gid(n): [str(uuid4())] for n in range(1, watch.MAX_PER_PASS + 8)}
    database = Db(items, sample={ids[0] for ids in items.values()})
    shop = Shop(on_google=set(items))
    counts = _pass(database, shop)["counts"]
    assert counts["removed"] == watch.MAX_PER_PASS and counts["left_for_next_pass"] == 7
    assert _pass(database, shop)["counts"]["removed"] == 7


def test_dry_run_and_missing_publication_write_nothing(db) -> None:
    a = str(uuid4())
    database, shop = Db({_gid(1): [a]}, sample={a}), Shop(on_google={_gid(1)})
    dry = _pass(database, shop, apply=False)
    assert dry["status"] == "DRY_RUN" and dry["product_ids"] == [_gid(1)] and shop.calls == []
    unset = type("S", (), {"shopify_google_publication_gid": None})()
    assert asyncio.run(watch.run_pass(database, shop, unset, ACTOR)) == {"status": "NOT_CONFIGURED"}
    assert database.audits == []


def test_switch_defaults_on_and_can_be_turned_off(monkeypatch) -> None:
    monkeypatch.delenv(watch.SWITCH, raising=False)
    assert watch.enabled() is True
    monkeypatch.setenv(watch.SWITCH, "false")
    assert watch.enabled() is False


def test_the_module_never_offers_a_product_and_the_app_starts_the_loop() -> None:
    source = (ROOT / "backend/app/shopify_google_watch.py").read_text(encoding="utf-8")
    assert "publish_product(" not in source.replace("unpublish_product(", "")
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "shopify_google_watch.run_loop(" in main
