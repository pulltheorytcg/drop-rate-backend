"""One HTTP connection per publish: ShopifyAdminClient.session()."""

from __future__ import annotations

import httpx
import pytest

from app import shopify_client as sc


class FakeHttp:
    created: list["FakeHttp"] = []

    def __init__(self, *, timeout):
        self.timeout = timeout
        self.posts = 0
        self.closed = False
        FakeHttp.created.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def aclose(self):
        self.closed = True

    async def post(self, url, **kwargs):
        assert not self.closed
        self.posts += 1
        return httpx.Response(200, json={"data": {"ok": True}}, request=httpx.Request("POST", url))


@pytest.fixture
def client(monkeypatch):
    FakeHttp.created = []
    monkeypatch.setattr(sc.httpx, "AsyncClient", FakeHttp)
    shopify = sc.ShopifyAdminClient(shop_domain="drop-rate.myshopify.com", client_id="id",
                                    client_secret="secret", api_version="2026-01", timeout_seconds=7)

    async def token():
        return "token"

    monkeypatch.setattr(shopify, "access_token", token)
    return shopify


@pytest.mark.asyncio
async def test_without_a_session_each_call_opens_and_closes_its_own_connection(client):
    await client.graphql(query="{ shop { id } }")
    await client.graphql(query="{ shop { id } }")
    assert [h.posts for h in FakeHttp.created] == [1, 1]
    assert all(h.closed for h in FakeHttp.created)


@pytest.mark.asyncio
async def test_calls_inside_a_session_share_one_connection_closed_at_the_end(client):
    async with client.session():
        for _ in range(12):
            await client.graphql(query="{ shop { id } }")
        assert len(FakeHttp.created) == 1 and not FakeHttp.created[0].closed
    assert FakeHttp.created[0].posts == 12 and FakeHttp.created[0].closed
    assert FakeHttp.created[0].timeout == 7


@pytest.mark.asyncio
async def test_nested_sessions_keep_the_outer_connection_open(client):
    async with client.session():
        async with client.session():
            await client.graphql(query="{ shop { id } }")
        assert not FakeHttp.created[0].closed
        await client.graphql(query="{ shop { id } }")
    assert len(FakeHttp.created) == 1 and FakeHttp.created[0].closed


@pytest.mark.asyncio
async def test_session_closes_connection_when_a_call_fails(client):
    async def boom(url, **kwargs):
        raise httpx.ConnectTimeout("slow")

    with pytest.raises(sc.ShopifyApiError):
        async with client.session():
            FakeHttp.created[0].post = boom
            await client.graphql(query="{ shop { id } }")
    assert FakeHttp.created[0].closed and client._http is None
