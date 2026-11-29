from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.shopify_client import ShopifyApiError
from app.shopify_google_channel import GOOGLE_MIN_IMAGE_PX, google_image_ok, sync_google_channel

GOOGLE = "gid://shopify/Publication/9"
PRODUCT = "gid://shopify/Product/1"


class FakeShopify:
    def __init__(self, size, *, on_google=False, fail=None):
        self.size, self.on_google, self.fail = size, on_google, fail
        self.calls: list[str] = []

    async def product_featured_image_size(self, product_id):
        assert product_id == PRODUCT
        if self.fail == "size":
            raise ShopifyApiError("boom")
        return self.size

    async def publish_product(self, *, product_id, publication_id):
        assert publication_id == GOOGLE
        self.calls.append("publish")
        if self.fail == "publish":
            raise ShopifyApiError("denied")
        self.on_google = True

    async def unpublish_product(self, *, product_id, publication_id):
        assert publication_id == GOOGLE
        self.calls.append("unpublish")
        self.on_google = False

    async def product_published_on_publication(self, *, product_id, publication_id):
        assert publication_id == GOOGLE
        return self.on_google if self.fail != "stuck" else True


SETTINGS = SimpleNamespace(shopify_google_publication_gid=GOOGLE)


@pytest.mark.parametrize("size, ok", [
    ((500, 500), True), ((600, 838), True), ((499, 900), False),
    ((900, 499), False), ((251, 350), False), (None, False),
])
def test_google_needs_both_sides_at_least_500(size, ok):
    assert GOOGLE_MIN_IMAGE_PX == 500
    assert google_image_ok(size) is ok


@pytest.mark.asyncio
async def test_large_image_is_offered_to_google():
    shop = FakeShopify((600, 838))
    result = await sync_google_channel(shop, settings=SETTINGS, product_id=PRODUCT)
    assert result["status"] == "OFFERED_TO_GOOGLE" and shop.calls == ["publish"]


@pytest.mark.asyncio
async def test_small_image_is_kept_off_google_even_if_already_there():
    shop = FakeShopify((251, 350), on_google=True)
    result = await sync_google_channel(shop, settings=SETTINGS, product_id=PRODUCT)
    assert result["status"] == "IMAGE_TOO_SMALL" and shop.calls == ["unpublish"]
    assert shop.on_google is False


@pytest.mark.asyncio
async def test_unknown_image_size_fails_closed():
    shop = FakeShopify(None, on_google=True)
    result = await sync_google_channel(shop, settings=SETTINGS, product_id=PRODUCT)
    assert result["status"] == "IMAGE_SIZE_UNKNOWN" and shop.calls == ["unpublish"]


@pytest.mark.asyncio
async def test_repeat_run_is_idempotent():
    shop = FakeShopify((600, 838))
    first = await sync_google_channel(shop, settings=SETTINGS, product_id=PRODUCT)
    second = await sync_google_channel(shop, settings=SETTINGS, product_id=PRODUCT)
    assert first["status"] == second["status"] == "OFFERED_TO_GOOGLE"


@pytest.mark.asyncio
async def test_not_configured_leaves_google_alone():
    shop = FakeShopify((251, 350), on_google=True)
    result = await sync_google_channel(
        shop, settings=SimpleNamespace(shopify_google_publication_gid=None), product_id=PRODUCT)
    assert result == {"status": "NOT_CONFIGURED"} and shop.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", ["size", "publish"])
async def test_shopify_errors_never_raise_into_the_shop_publication(fail):
    shop = FakeShopify((600, 838), fail=fail)
    result = await sync_google_channel(shop, settings=SETTINGS, product_id=PRODUCT)
    assert result["status"] == "ERROR"


@pytest.mark.asyncio
async def test_remote_state_mismatch_is_reported():
    shop = FakeShopify((251, 350), fail="stuck")
    result = await sync_google_channel(shop, settings=SETTINGS, product_id=PRODUCT)
    assert result["status"] == "ERROR" and "did not match" in result["detail"]
