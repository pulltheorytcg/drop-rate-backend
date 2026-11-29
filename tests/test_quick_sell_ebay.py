"""Sell also lists on eBay through the backend channel, never at Shopify's expense."""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import quick_sell as qs

OWNER, USER, ITEM = uuid4(), uuid4(), uuid4()
REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                          state=SimpleNamespace(request_id="req-ebay"))
USER_OBJ = SimpleNamespace(user_id=USER)
ACCESS = {"owner_id": OWNER, "owner_type": "FOUNDER", "access_role": "PLATFORM_ADMIN"}


def _settings(**changes):
    values = dict(ebay_seller_sync_enabled=True, ebay_publish_enabled=True,
                  ebay_shared_store_owner_id=str(OWNER))
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.fixture
def harness(monkeypatch):
    state = {"row": {"version": 7, "product_type": "CARD"}, "calls": [],
             "error": None, "settings": _settings()}

    class Connection:
        async def fetchrow(self, sql, *args):
            assert args == (ITEM, OWNER)
            return state["row"]

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    async def publish(inventory_id, payload, request, user):
        state["calls"].append((inventory_id, payload.version))
        if state["error"]:
            raise state["error"]
        return {"status": "LIVE"}

    monkeypatch.setattr(qs, "user_connection", connection)
    monkeypatch.setattr(qs, "publish_inventory_to_ebay", publish)
    monkeypatch.setattr(qs, "get_settings", lambda: state["settings"])
    return state


async def _run(access=ACCESS):
    return await qs._list_on_ebay(ITEM, REQUEST, USER_OBJ, access)


@pytest.mark.asyncio
async def test_live_shopify_card_is_listed_on_ebay_with_current_version(harness):
    assert await _run() == "LIVE"
    assert harness["calls"] == [(ITEM, 7)]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"ebay_seller_sync_enabled": False},
    {"ebay_publish_enabled": False},
    {"ebay_shared_store_owner_id": None},
])
async def test_switched_off_channel_does_nothing(harness, changes):
    harness["settings"] = _settings(**changes)
    assert await _run() is None
    assert harness["calls"] == []


@pytest.mark.asyncio
async def test_missing_settings_fields_are_treated_as_off(harness):
    harness["settings"] = SimpleNamespace()
    assert await _run() is None


@pytest.mark.asyncio
async def test_unsupported_product_or_owner_is_not_sent(harness):
    harness["row"] = {"version": 7, "product_type": "SEALED"}
    assert await _run() == "NOT_SUPPORTED"
    harness["row"] = {"version": 7, "product_type": "CARD"}
    assert await _run({**ACCESS, "owner_type": "VISITOR"}) == "NOT_SUPPORTED"
    assert harness["calls"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    HTTPException(409, {"blockers": ["exact storefront-allowed canonical front image"]}),
    HTTPException(502, "eBay seller API rejected the request"),
    RuntimeError("provider exploded"),
])
async def test_ebay_refusal_never_raises_into_the_shopify_sale(harness, error):
    harness["error"] = error
    assert await _run() == "NOT_LISTED"


@pytest.mark.asyncio
async def test_card_gone_after_shopify_publish_is_not_listed(harness):
    harness["row"] = None
    assert await _run() == "NOT_LISTED"
    assert harness["calls"] == []
