"""Shopify webhooks act as the system admin when the link's creator is a seller.

Since sellers publish their own cards (#1154) the Shopify link records the
seller as its creator. Order, cancellation and refund webhooks used that
creator as the database actor and refused anyone who was not a platform
admin, so the first sale of a seller-published card would not have recorded.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import shopify_pipeline
from app.shopify_pipeline import ShopifyProcessingError, _set_shopify_actor


class FakeConnection:
    def __init__(self, admins):
        self.admins = {str(value) for value in admins}
        self.current = None
        self.tried = []

    async def execute(self, sql, value):
        assert "set_config('tcg.user_id',$1,true)" in sql
        self.current = value
        self.tried.append(value)

    async def fetchval(self, sql):
        assert sql == "select tcg.is_platform_admin()"
        return self.current in self.admins


def _settings(monkeypatch, system_actor):
    monkeypatch.setattr(shopify_pipeline, "get_settings",
                        lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=system_actor))


def test_admin_creator_is_used_as_before(monkeypatch):
    admin, system = uuid4(), str(uuid4())
    _settings(monkeypatch, system)
    connection = FakeConnection({admin, system})
    asyncio.run(_set_shopify_actor(connection, admin))
    assert connection.tried == [str(admin)] and connection.current == str(admin)


def test_seller_creator_falls_back_to_the_system_admin(monkeypatch):
    seller, system = uuid4(), str(uuid4())
    _settings(monkeypatch, system)
    connection = FakeConnection({system})
    asyncio.run(_set_shopify_actor(connection, seller))
    assert connection.tried == [str(seller), system] and connection.current == system


def test_missing_creator_uses_the_system_admin(monkeypatch):
    system = str(uuid4())
    _settings(monkeypatch, system)
    connection = FakeConnection({system})
    asyncio.run(_set_shopify_actor(connection, None))
    assert connection.tried == [system] and connection.current == system


@pytest.mark.parametrize("system_is_admin, system_configured", [(False, True), (False, False)])
def test_fails_closed_without_any_admin_actor(monkeypatch, system_is_admin, system_configured):
    seller, system = uuid4(), str(uuid4())
    _settings(monkeypatch, system if system_configured else None)
    connection = FakeConnection({system} if system_is_admin else set())
    with pytest.raises(ShopifyProcessingError) as error:
        asyncio.run(_set_shopify_actor(connection, seller))
    assert error.value.code == "SHOPIFY_ACTOR_NOT_ADMIN"
