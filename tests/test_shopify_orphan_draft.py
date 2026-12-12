"""Stop selling deletes a Shopify draft a failed publish left with no link row (plan 16 WP-A4.4)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from app import shopify_pipeline as pipeline
from app.shopify_client import ShopifyApiError

OWNER, USER, ITEM = uuid4(), uuid4(), uuid4()
CODE = "INV-PKM-000123"
HANDLE = "drop-rate-inv-pkm-000123"
PRODUCT = "gid://shopify/Product/99"
# Plan 30: a draft made since 12 Dec 2026 carries the readable address.
READABLE = "seel-021-094-phantasmal-flames-english-pkm000"
ITEM_ROW = {
    "inventory_code": CODE, "language": "English", "condition": "Near Mint", "grading_company": None,
    "grade": None, "seal_status": None, "product_type": "CARD", "game": "Pokemon", "name": "Seel",
    "set_name": "Phantasmal Flames", "card_number": "021/094", "variant": "Normal",
    "catalogue_language": "English",
}


class World:
    def __init__(self):
        self.item_code: str | None = CODE  # None: unknown item or a link row exists
        self.lock_free = True
        self.locks: list[str] = []
        self.audit: list[tuple] = []
        self.sql: list[str] = []


class Shopify:
    def __init__(self, remote=None):
        self.remote = remote
        self.deleted: list[str] = []
        self.keep_after_delete = False
        self.delete_error: Exception | None = None
        self.lookups: list[str] = []

    async def find_product_by_handle(self, handle):
        assert handle in {READABLE, HANDLE}
        self.lookups.append(handle)
        if self.remote is not None and self.remote.get("handle") == handle:
            return self.remote
        return None

    async def delete_product(self, *, product_id):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(product_id)
        if not self.keep_after_delete:
            self.remote = None


def _draft(**overrides):
    return {"id": PRODUCT, "handle": HANDLE, "status": "DRAFT", "metafield": {"value": CODE}, **overrides}


@pytest.fixture
def world(monkeypatch):
    state = World()

    class Connection:
        async def fetch(self, sql, *args):
            state.sql.append(sql)
            assert "from tcg.shopify_inventory_links" in sql and args[0] == OWNER
            return []  # no DRAFT/PUBLISHED/ERROR link: nothing for the normal withdrawal

        async def fetchval(self, sql, *args):
            state.sql.append(sql)
            if "pg_try_advisory_lock" in sql:
                assert args == (f"shopify-publication:{ITEM}",)
                if state.lock_free:
                    state.locks.append("lock")
                return state.lock_free
            if "pg_advisory_unlock" in sql:
                state.locks.append("unlock")
                return True
            raise AssertionError(sql)

        async def fetchrow(self, sql, *args):
            state.sql.append(sql)
            assert "select i.inventory_code, i.language" in sql
            assert "not exists(select 1 from tcg.shopify_inventory_links" in sql
            assert args == (ITEM, OWNER)
            return None if state.item_code is None else {**ITEM_ROW, "inventory_code": state.item_code}

        async def execute(self, sql, *args):
            # tcg_api has no INSERT on tcg.audit_events: only the SECURITY DEFINER writer.
            assert "insert into" not in sql.lower()
            assert sql.startswith("select tcg.record_shopify_orphan_draft_deleted_audit(")
            # The writer takes the actor from the session (tcg.current_user_id()).
            state.audit.append((self.user_id, *args))
            return "SELECT 1"

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id):
        assert user_id == USER
        connection = Connection()
        connection.user_id = str(user_id)
        yield connection

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield Connection()

    state.pool = Pool()
    monkeypatch.setattr(pipeline, "user_connection", user_connection)
    return state


async def _withdraw(world, shopify, monkeypatch, ids=None):
    monkeypatch.setattr(pipeline, "_client", lambda: shopify)
    return await pipeline.withdraw_shopify_for_inventory(
        world.pool, ids or [str(ITEM)], owner_id=OWNER, actor_user_id=USER,
        request_id="req-1", reason="PERSONAL_COLLECTION")


@pytest.mark.asyncio
async def test_orphan_draft_is_deleted_verified_and_audited(world, monkeypatch):
    shopify = Shopify(remote=_draft())
    results = await _withdraw(world, shopify, monkeypatch)
    assert results == [{"inventory_id": str(ITEM), "status": "ORPHAN_DRAFT_DELETED", "retryable": False}]
    assert shopify.deleted == [PRODUCT]
    assert world.locks == ["lock", "unlock"]
    (actor, request_id, entity, old), = world.audit
    assert actor == str(USER) and entity == ITEM
    assert json.loads(old) == {"shopify_product_gid": PRODUCT, "handle": HANDLE, "status": "DRAFT"}


@pytest.mark.asyncio
async def test_no_remote_product_means_nothing_to_do(world, monkeypatch):
    shopify = Shopify(remote=None)
    assert await _withdraw(world, shopify, monkeypatch) == []
    assert shopify.deleted == [] and world.audit == []


@pytest.mark.asyncio
async def test_item_with_any_link_row_is_never_touched_remotely(world, monkeypatch):
    world.item_code = None  # the SQL's not-exists guard found a link (or the item is not this owner's)
    shopify = Shopify(remote=_draft())
    assert await _withdraw(world, shopify, monkeypatch) == []
    assert shopify.deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [
    _draft(status="ACTIVE"),
    _draft(status="ARCHIVED"),
    _draft(metafield={"value": "INV-PKM-999999"}),
    _draft(metafield=None),
    _draft(id=None),
], ids=["active", "archived", "other-item", "no-metafield", "no-id"])
async def test_anything_but_this_items_own_draft_is_kept(world, monkeypatch, remote):
    shopify = Shopify(remote=remote)
    results = await _withdraw(world, shopify, monkeypatch)
    assert results[0]["status"] == "ORPHAN_CHECK_SKIPPED"
    assert results[0]["reason"] == "REMOTE_PRODUCT_NOT_AN_OWNED_DRAFT"
    assert shopify.deleted == [] and world.audit == []


@pytest.mark.asyncio
async def test_publication_in_progress_skips_without_remote_calls(world, monkeypatch):
    world.lock_free = False
    shopify = Shopify(remote=_draft())
    results = await _withdraw(world, shopify, monkeypatch)
    assert results == [{"inventory_id": str(ITEM), "status": "ORPHAN_CHECK_SKIPPED",
                        "reason": "PUBLICATION_IN_PROGRESS"}]
    assert shopify.deleted == [] and world.locks == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["delete-rejected", "still-there"])
async def test_shopify_failure_is_reported_not_raised_and_never_audited(world, monkeypatch, failure):
    shopify = Shopify(remote=_draft())
    if failure == "delete-rejected":
        shopify.delete_error = ShopifyApiError("Shopify rejected product delete")
    else:
        shopify.keep_after_delete = True
    results = await _withdraw(world, shopify, monkeypatch)
    assert results == [{"inventory_id": str(ITEM), "status": "ORPHAN_CHECK_FAILED", "retryable": True}]
    assert world.audit == [] and world.locks == ["lock", "unlock"]


@pytest.mark.asyncio
async def test_shopify_not_configured_skips_quietly(world, monkeypatch):
    def not_configured():
        raise pipeline.HTTPException(409, "Shopify is not configured")

    monkeypatch.setattr(pipeline, "_client", not_configured)
    results = await pipeline.withdraw_shopify_for_inventory(
        world.pool, [str(ITEM)], owner_id=OWNER, actor_user_id=USER,
        request_id="req-1", reason="PERSONAL_COLLECTION")
    assert results == []


@pytest.mark.asyncio
async def test_bulk_withdrawals_do_not_fan_out_remote_lookups(world, monkeypatch):
    shopify = Shopify(remote=_draft())
    ids = [str(ITEM)] + [str(uuid4()) for _ in range(pipeline.ORPHAN_DRAFT_CHECK_LIMIT)]
    assert await _withdraw(world, shopify, monkeypatch, ids=ids) == []
    assert shopify.deleted == []


@pytest.mark.asyncio
async def test_orphan_draft_with_the_readable_address_is_found_first(world, monkeypatch):
    shopify = Shopify(remote=_draft(handle=READABLE))
    results = await _withdraw(world, shopify, monkeypatch)
    assert results == [{"inventory_id": str(ITEM), "status": "ORPHAN_DRAFT_DELETED", "retryable": False}]
    assert shopify.lookups[0] == READABLE
    (actor, request_id, entity, old), = world.audit
    assert json.loads(old)["handle"] == READABLE


@pytest.mark.asyncio
async def test_orphan_draft_with_the_old_address_is_still_found(world, monkeypatch):
    shopify = Shopify(remote=_draft())
    await _withdraw(world, shopify, monkeypatch)
    assert shopify.lookups[:2] == [READABLE, HANDLE]
    assert shopify.deleted == [PRODUCT]
