from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID

import asyncpg
import pytest
from fastapi import HTTPException

import app.shopify_pool_join as join
from app.shopify_client import ShopifyApiError
from app.shopify_pooling import raw_pool_identity

INVENTORY_ID = UUID("33333333-3333-3333-3333-333333333333")
OWNER_ID = UUID("22222222-2222-2222-2222-222222222222")
EVENT_ID = UUID("11111111-1111-1111-1111-111111111111")
CATALOGUE_ID = "44444444-4444-4444-4444-444444444444"
LOCATION = "gid://shopify/Location/40"
PUBLICATION = "gid://shopify/Publication/50"
ANCHOR = "gid://shopify/Product/900"
ANCHOR_VARIANT = "gid://shopify/ProductVariant/901"
ANCHOR_ITEM = "gid://shopify/InventoryItem/902"
DRAFT = "gid://shopify/Product/10"
DRAFT_ITEM = "gid://shopify/InventoryItem/30"
SINGLE_DESCRIPTION = (
    "<p>Pikachu is an individually tracked physical trading card from Drop Rate inventory.</p>"
    "<ul><li><strong>Inventory ID:</strong> INV-OLD</li></ul>"
)


def _settings(**overrides):
    values = {
        "shopify_join_existing_pool_enabled": True,
        "shopify_location_gid": LOCATION,
        "shopify_publication_gid": PUBLICATION,
        "shopify_shop_domain": "drop-rate.myshopify.com",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _item(**overrides) -> dict:
    item = {
        "id": str(INVENTORY_ID),
        "inventory_code": "INV-NEW",
        "catalogue_id": CATALOGUE_ID,
        "owner_id": str(OWNER_ID),
        "status": "APPROVED",
        "sale_intent": "FOR_SALE",
        "version": 4,
        "identity_confirmed": True,
        "store_price_minor": 499,
        "product_type": "CARD",
        "language": "English",
        "catalogue_language": "English",
        "condition": "Near Mint",
        "grading_company": None,
        "grade": None,
        "storage_location_id": "55555555-5555-5555-5555-555555555555",
    }
    item.update(overrides)
    return item


def _member(index: int = 1, **overrides) -> dict:
    row = {
        "inventory_id": f"00000000-0000-0000-0000-00000000000{index}",
        "catalogue_id": CATALOGUE_ID,
        "owner_id": "99999999-9999-9999-9999-999999999999",
        "inventory_code": f"INV-OLD-{index}",
        "status": "APPROVED",
        "sale_intent": "FOR_SALE",
        "identity_confirmed": True,
        "language": "English",
        "catalogue_language": "English",
        "condition": "Near Mint",
        "grading_company": None,
        "grade": None,
        "acquisition_cost_minor": 100,
        "storage_location_id": "55555555-5555-5555-5555-555555555555",
        "store_price_minor": 499,
        "product_type": "CARD",
        "link_id": f"aaaaaaaa-0000-0000-0000-00000000000{index}",
        "created_by_user_id": None,  # published by automation
        "listing_key": f"inventory:00000000-0000-0000-0000-00000000000{index}",
        "allocation_priority": 1,
        "shop_domain": "drop-rate.myshopify.com",
        "shopify_product_gid": ANCHOR,
        "shopify_variant_gid": ANCHOR_VARIANT,
        "shopify_inventory_item_gid": ANCHOR_ITEM,
        "shopify_location_gid": LOCATION,
        "shopify_publication_gid": PUBLICATION,
        "sku": f"INV-OLD-{index}",
        "sync_state": "PUBLISHED",
        "test_mode": False,
        "synced_price_minor": 499,
        "linked_at": f"2026-11-0{index}T00:00:00Z",
        "reserved_order_reference": None,
        "reserved_line_reference": None,
        "link_version": 3,
        "has_listing_membership": False,
        "has_active_reservation": False,
    }
    row.update(overrides)
    return row


def _anchor_snapshot(*, quantity=1, sku="INV-OLD-1", description=SINGLE_DESCRIPTION,
                     status="ACTIVE", policy="DENY", price="4.99") -> dict:
    return {
        "id": ANCHOR,
        "handle": "drop-rate-inv-old-1",
        "status": status,
        "descriptionHtml": description,
        "variants": {"nodes": [{
            "id": ANCHOR_VARIANT,
            "price": price,
            "inventoryPolicy": policy,
            "inventoryQuantity": quantity,
            "inventoryItem": {"id": ANCHOR_ITEM, "sku": sku, "tracked": True},
        }]},
    }


class FakeShopify:
    """Stateful enough to verify read-back and compensation."""

    def __init__(self, anchor: dict):
        self.products = {
            ANCHOR: deepcopy(anchor),
            DRAFT: {
                "id": DRAFT,
                "status": "DRAFT",
                "variants": {"nodes": [{
                    "id": "gid://shopify/ProductVariant/20",
                    "inventoryQuantity": 1,
                    "inventoryItem": {"id": DRAFT_ITEM, "sku": "INV-NEW", "tracked": True},
                }]},
            },
        }
        self.calls: list[tuple] = []
        self.published = True

    def _variant(self, product_id):
        return self.products[product_id]["variants"]["nodes"][0]

    async def get_product_snapshot(self, product_id):
        self.calls.append(("snapshot", product_id))
        return deepcopy(self.products[product_id])

    async def product_published_on_publication(self, **kwargs):
        self.calls.append(("published_check", kwargs["product_id"]))
        return self.published

    async def set_inventory_quantity(self, *, inventory_item_id, location_id, quantity,
                                     idempotency_key, change_from_quantity=None):
        self.calls.append(("quantity", inventory_item_id, quantity, change_from_quantity))
        product = ANCHOR if inventory_item_id == ANCHOR_ITEM else DRAFT
        variant = self._variant(product)
        if change_from_quantity is not None and variant["inventoryQuantity"] != change_from_quantity:
            raise ShopifyApiError("compare-and-set quantity mismatch")
        variant["inventoryQuantity"] = quantity

    async def set_product_status(self, *, product_id, status):
        self.calls.append(("status", product_id, status))
        self.products[product_id]["status"] = status

    async def update_product(self, *, product_id, product):
        self.calls.append(("description", product_id))
        self.products[product_id]["descriptionHtml"] = product["descriptionHtml"]

    async def update_variant_pool_identity(self, *, product_id, variant_id, price, sku):
        self.calls.append(("sku", product_id, sku))
        self._variant(product_id)["inventoryItem"]["sku"] = sku

    async def set_product_metafields(self, *, product_id, metafields):
        self.calls.append(("metafields", product_id))
        return []


class FakeConnection:
    def __init__(self, rows, *, lock=True, function_installed=True, join_error=None):
        self.rows = rows
        self.lock = lock
        self.function_installed = function_installed
        self.join_error = join_error
        self.join_args = None
        self.unlocked = False

    async def fetchval(self, query, *args):
        normalized = " ".join(query.split())
        if "to_regprocedure" in normalized:
            return self.function_installed
        if "pg_try_advisory_lock" in normalized:
            return self.lock
        if "pg_advisory_unlock" in normalized:
            self.unlocked = True
            return True
        if "join_shopify_raw_pool_member" in normalized:
            if self.join_error:
                raise self.join_error
            self.join_args = args
            return json.dumps({"id": "link-new", "sync_state": "PUBLISHED",
                               "listing_key": args[6], "allocation_priority": 2})
        raise AssertionError(f"Unexpected SQL: {normalized}")

    def transaction(self):
        connection = self

        class _Tx:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *exc):
                return False

        return _Tx()


@pytest.fixture(autouse=True)
def _rows(monkeypatch):
    state = {"rows": [_member()]}

    async def load_rows(connection, **kwargs):
        assert kwargs["catalogue_id"] == UUID(CATALOGUE_ID)
        assert kwargs["language_key"] == "english"
        assert kwargs["condition_key"] == "near mint"
        return deepcopy(connection.rows)

    monkeypatch.setattr(join, "_load_rows", load_rows)
    return state


async def _join(connection, shopify, *, settings=None, item=None):
    return await join.join_existing_raw_pool(
        connection,
        shopify,
        settings=settings or _settings(),
        item=item or _item(),
        inventory_id=INVENTORY_ID,
        owner_id=OWNER_ID,
        actor_user_id=None,
        automation_event_id=EVENT_ID,
        request_id="request-1",
        draft_product_id=DRAFT,
        draft_inventory_item_id=DRAFT_ITEM,
    )


# --- pure eligibility -----------------------------------------------------

def test_single_live_copy_published_by_automation_is_a_join_target():
    target, reasons = join.join_target(_item(), [_member()], settings=_settings())
    assert reasons == []
    assert target["product_gid"] == ANCHOR
    assert target["quantity"] == 1


@pytest.mark.parametrize("member, reason", [
    (_member(store_price_minor=599, synced_price_minor=599), "different Store Price"),
    (_member(grading_company="PSA", grade="10"), "graded"),
    (_member(reserved_order_reference="order-1"), "reserved by order"),
    (_member(has_active_reservation=True), "actively reserved"),
    (_member(identity_confirmed=False), "identity not confirmed"),
    (_member(shopify_location_gid="gid://shopify/Location/41"), "location"),
])
def test_unsafe_live_offer_is_never_joined(member, reason):
    target, reasons = join.join_target(_item(), [member], settings=_settings())
    assert target is None
    assert any(reason in r for r in reasons), reasons


def test_copies_split_across_products_are_left_for_phase_b():
    second = _member(2, shopify_product_gid="gid://shopify/Product/950",
                     shopify_variant_gid="gid://shopify/ProductVariant/951",
                     shopify_inventory_item_gid="gid://shopify/InventoryItem/952")
    target, reasons = join.join_target(_item(), [_member(), second], settings=_settings())
    assert target is None
    assert any("split across several" in r for r in reasons)


@pytest.mark.parametrize("override, reason", [
    ({"grading_company": "PSA", "grade": "9"}, "graded inventory"),
    ({"identity_confirmed": False}, "identity not confirmed"),
    ({"product_type": "SEALED"}, "non-card inventory"),
    ({"storage_location_id": None}, "missing storage location"),
])
def test_new_copy_blockers(override, reason):
    assert reason in join.new_copy_blockers(_item(**override), settings=_settings())


def test_quantity_drift_is_retryable_but_overselling_policy_is_not():
    target = {"variant_gid": ANCHOR_VARIANT, "inventory_item_gid": ANCHOR_ITEM,
              "price_minor": 499, "quantity": 1}
    problems, retryable = join.anchor_snapshot_problems(_anchor_snapshot(quantity=0), target)
    assert problems and retryable
    problems, retryable = join.anchor_snapshot_problems(_anchor_snapshot(policy="CONTINUE"), target)
    assert problems and not retryable


# --- orchestration --------------------------------------------------------

@pytest.mark.asyncio
async def test_new_copy_joins_single_live_offer_and_never_goes_live_alone():
    shopify = FakeShopify(_anchor_snapshot())
    connection = FakeConnection([_member()])

    result = await _join(connection, shopify)

    pool = raw_pool_identity(_item())
    assert result["status"] == "PUBLISHED_TO_POOL"
    assert result["pool"]["quantity"] == 2
    assert result["pool"]["sku"] == pool["sku"]
    # The new copy's own product is zeroed and archived, never ACTIVE.
    assert ("status", DRAFT, "ARCHIVED") in shopify.calls
    assert not any(call[0] == "status" and call[2] == "ACTIVE" for call in shopify.calls)
    assert shopify.products[DRAFT]["status"] == "ARCHIVED"
    # The live offer becomes pooled and gains exactly one unit, compare-and-set.
    assert ("quantity", ANCHOR_ITEM, 2, 1) in shopify.calls
    assert shopify._variant(ANCHOR)["inventoryItem"]["sku"] == pool["sku"]
    assert "Inventory ID:" not in shopify.products[ANCHOR]["descriptionHtml"]
    # Database: exact actor, pool identity and the live member at its version.
    args = connection.join_args
    assert args[0] == INVENTORY_ID and args[1] == OWNER_ID and args[2] == 4
    assert args[3] is None and args[4] == EVENT_ID
    assert args[6] == pool["listing_key"] and args[7] == pool["sku"]
    assert args[10] == ANCHOR and args[11] == ANCHOR_VARIANT and args[12] == ANCHOR_ITEM
    assert json.loads(args[15]) == [{"link_id": _member()["link_id"], "version": 3}]
    assert connection.unlocked


@pytest.mark.asyncio
async def test_already_pooled_offer_only_gains_quantity():
    pool = raw_pool_identity(_item())
    pooled_description = join.pooled_product_description_html(SINGLE_DESCRIPTION)
    members = [
        _member(1, listing_key=pool["listing_key"], sku=pool["sku"], allocation_priority=1),
        _member(2, listing_key=pool["listing_key"], sku=pool["sku"], allocation_priority=2),
    ]
    shopify = FakeShopify(_anchor_snapshot(quantity=2, sku=pool["sku"], description=pooled_description))

    result = await _join(FakeConnection(members), shopify)

    assert result["pool"]["quantity"] == 3
    assert not any(call[0] in {"description", "sku"} for call in shopify.calls)
    assert ("quantity", ANCHOR_ITEM, 3, 2) in shopify.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("settings, connection_kwargs", [
    (_settings(shopify_join_existing_pool_enabled=False), {}),
    (_settings(), {"function_installed": False}),
])
async def test_disabled_or_uninstalled_join_publishes_alone_without_remote_writes(settings, connection_kwargs):
    shopify = FakeShopify(_anchor_snapshot())
    assert await _join(FakeConnection([_member()], **connection_kwargs), shopify, settings=settings) is None
    assert shopify.calls == []


@pytest.mark.asyncio
async def test_no_live_offer_publishes_alone():
    shopify = FakeShopify(_anchor_snapshot())
    connection = FakeConnection([])
    assert await _join(connection, shopify) is None
    assert shopify.calls == []
    assert connection.unlocked


@pytest.mark.asyncio
async def test_busy_pool_is_retryable_before_any_remote_write():
    shopify = FakeShopify(_anchor_snapshot())
    with pytest.raises(HTTPException) as exc:
        await _join(FakeConnection([_member()], lock=False), shopify)
    assert exc.value.status_code == 503 and exc.value.detail["retryable"] is True
    assert shopify.calls == []


@pytest.mark.asyncio
async def test_checkout_holding_stock_is_retryable_before_any_write():
    shopify = FakeShopify(_anchor_snapshot(quantity=0))
    connection = FakeConnection([_member()])
    with pytest.raises(HTTPException) as exc:
        await _join(connection, shopify)
    assert exc.value.status_code == 503
    assert [call[0] for call in shopify.calls] == ["snapshot"]
    assert connection.unlocked


@pytest.mark.asyncio
async def test_unrecognised_live_description_publishes_alone_before_any_write():
    shopify = FakeShopify(_anchor_snapshot(description="<p>Hand-edited copy</p>"))
    assert await _join(FakeConnection([_member()]), shopify) is None
    assert all(call[0] in {"snapshot", "published_check"} for call in shopify.calls)


@pytest.mark.asyncio
async def test_database_failure_restores_live_offer_and_keeps_new_copy_unpublished():
    shopify = FakeShopify(_anchor_snapshot())
    connection = FakeConnection(
        [_member()],
        join_error=asyncpg.PostgresError("Live pool membership changed before pool join"),
    )

    with pytest.raises(asyncpg.PostgresError):
        await _join(connection, shopify)

    # Quantity restored with compare-and-set from the joined value.
    assert ("quantity", ANCHOR_ITEM, 1, 2) in shopify.calls
    assert shopify._variant(ANCHOR)["inventoryQuantity"] == 1
    assert shopify._variant(ANCHOR)["inventoryItem"]["sku"] == "INV-OLD-1"
    assert shopify.products[ANCHOR]["descriptionHtml"] == SINGLE_DESCRIPTION
    # The new copy goes back to an unpublished draft for a clean retry.
    assert shopify.products[DRAFT]["status"] == "DRAFT"
    assert connection.unlocked


@pytest.mark.asyncio
async def test_read_back_mismatch_compensates_before_database_write(monkeypatch):
    shopify = FakeShopify(_anchor_snapshot())
    original = shopify.set_product_status

    async def archive_silently_fails(*, product_id, status):
        if product_id == DRAFT and status == "ARCHIVED":
            shopify.calls.append(("status", product_id, status))
            return  # Shopify accepted but did not persist
        await original(product_id=product_id, status=status)

    monkeypatch.setattr(shopify, "set_product_status", archive_silently_fails)
    connection = FakeConnection([_member()])

    with pytest.raises(RuntimeError, match="was not archived"):
        await _join(connection, shopify)

    assert connection.join_args is None
    assert shopify._variant(ANCHOR)["inventoryQuantity"] == 1
