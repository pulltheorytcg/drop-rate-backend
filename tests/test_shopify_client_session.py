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


@pytest.mark.asyncio
@pytest.mark.parametrize("payload, ok", [
    ({"deletedProductId": "gid://shopify/Product/9", "userErrors": []}, True),
    ({"deletedProductId": None, "userErrors": [{"field": ["id"], "message": "Product does not exist"}]}, False),
    ({"deletedProductId": None, "userErrors": []}, False),
    ({"deletedProductId": "gid://shopify/Product/8", "userErrors": []}, False),
], ids=["confirmed", "user-error", "unconfirmed", "wrong-product"])
async def test_delete_product_requires_shopify_to_confirm_this_product(monkeypatch, client, payload, ok):
    seen = {}

    async def graphql(*, query, variables=None):
        seen["query"], seen["variables"] = query, variables
        return {"productDelete": payload}

    monkeypatch.setattr(client, "graphql", graphql)
    if ok:
        await client.delete_product(product_id="gid://shopify/Product/9")
    else:
        with pytest.raises(sc.ShopifyApiError):
            await client.delete_product(product_id="gid://shopify/Product/9")
    assert "productDelete(input: $input)" in seen["query"]
    assert seen["variables"] == {"input": {"id": "gid://shopify/Product/9"}}


# --- GraphQL throttle: HTTP 200 with errors[].extensions.code THROTTLED ------

def _throttled(cost=None, code="THROTTLED"):
    payload = {"errors": [{"message": "Throttled", "extensions": {"code": code}}]}
    if cost is not None:
        payload["extensions"] = {"cost": cost}
    return payload


def _cost(requested=120, available=20, rate=50.0):
    return {"requestedQueryCost": requested, "actualQueryCost": None,
            "throttleStatus": {"maximumAvailable": 2000.0,
                               "currentlyAvailable": available, "restoreRate": rate}}


async def _graphql_error(monkeypatch, client, payload):
    async def post(self, url, **kwargs):
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(FakeHttp, "post", post)
    with pytest.raises(sc.ShopifyApiError) as caught:
        await client.graphql(query="{ shop { id } }")
    return caught.value


@pytest.mark.asyncio
async def test_throttled_graphql_reply_is_retryable_with_the_wait_shopify_implies(monkeypatch, client):
    exc = await _graphql_error(monkeypatch, client, _throttled(_cost()))
    assert exc.retryable is True and exc.code == "THROTTLED"
    assert exc.retry_after_seconds == pytest.approx(2.0)  # (120 - 20) / 50
    assert exc.status_code is None
    assert exc.detail == "Shopify Admin API returned GraphQL errors"  # unchanged


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", [
    None,
    {"requestedQueryCost": 120},
    _cost(rate=0),
    _cost(rate="fast"),
    _cost(requested=None),
    _cost(available=True),
], ids=["no-cost", "no-status", "zero-rate", "text-rate", "no-requested", "bool-available"])
async def test_throttled_reply_without_usable_figures_is_retryable_with_no_wait(monkeypatch, client, cost):
    exc = await _graphql_error(monkeypatch, client, _throttled(cost))
    assert exc.retryable is True and exc.code == "THROTTLED"
    assert exc.retry_after_seconds is None


@pytest.mark.asyncio
async def test_throttle_wait_is_never_negative(monkeypatch, client):
    exc = await _graphql_error(monkeypatch, client, _throttled(_cost(requested=10, available=500)))
    assert exc.retry_after_seconds == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    _throttled(_cost(), code="ACCESS_DENIED"),
    _throttled(_cost(), code="MAX_COST_EXCEEDED"),
    {"errors": [{"message": "Field 'x' doesn't exist"}], "extensions": {"cost": _cost()}},
    {"errors": ["Throttled"], "extensions": {"cost": _cost()}},
    {"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}},
                {"message": "Denied", "extensions": {"code": "ACCESS_DENIED"}}]},
    {"errors": "THROTTLED"},
], ids=["access-denied", "max-cost", "no-code", "text-error", "mixed", "not-a-list"])
async def test_other_graphql_errors_stay_not_retryable(monkeypatch, client, payload):
    exc = await _graphql_error(monkeypatch, client, payload)
    assert exc.retryable is False
    assert exc.code is None and exc.retry_after_seconds is None
    assert exc.detail == "Shopify Admin API returned GraphQL errors"
