"""An archived copy goes back on the pooled Shopify listing it left (3 Dec 2026).

Live case: Monkey.D.Luffy OP05-119 (founder copy, saved price £10.66) left a
pool whose only other copy sold at £5.21; the pooled product sits as a DRAFT
at zero stock. Uta OP13-023 (£1.00) left a pool that still has five live
copies at £1.00. Both were "Not on sale yet" with no way back.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi import HTTPException

import app.shopify_pipeline as pipeline
import app.shopify_pool_rejoin as rejoin
from app.shopify_client import ShopifyApiError
from app.shopify_pooling import pooled_product_description_html, raw_pool_identity

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261203194500_shopify_pool_rejoin.sql"

INVENTORY_ID = UUID("33333333-3333-3333-3333-333333333333")
OWNER_ID = UUID("22222222-2222-2222-2222-222222222222")
OTHER_OWNER = UUID("99999999-9999-9999-9999-999999999999")
ACTOR = UUID("11111111-1111-1111-1111-111111111111")
CATALOGUE_ID = "44444444-4444-4444-4444-444444444444"
SHOP = "drop-rate.myshopify.com"
LOCATION = "gid://shopify/Location/40"
PUBLICATION = "gid://shopify/Publication/50"
POOL_PRODUCT = "gid://shopify/Product/900"
POOL_VARIANT = "gid://shopify/ProductVariant/901"
POOL_ITEM = "gid://shopify/InventoryItem/902"
POOL = raw_pool_identity({"catalogue_id": CATALOGUE_ID, "language": "English", "condition": "Near Mint"})
SINGLE_DESCRIPTION = (
    "<p>Pikachu is an individually tracked physical trading card from Drop Rate inventory.</p>"
    "<ul><li><strong>Inventory ID:</strong> INV-OLD</li></ul>"
)
POOLED_DESCRIPTION = pooled_product_description_html(SINGLE_DESCRIPTION)
OWN_LINK = "66666666-6666-6666-6666-666666666666"


def _settings(**overrides):
    values = {
        "shopify_join_existing_pool_enabled": True,
        "shopify_location_gid": LOCATION,
        "shopify_publication_gid": PUBLICATION,
        "shopify_shop_domain": SHOP,
        "shopify_google_publication_gid": None,
        "media_physical_photo_threshold_minor": 5_000,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _item(**overrides) -> dict:
    item = {
        "id": str(INVENTORY_ID), "inventory_code": "INV-OWN", "catalogue_id": CATALOGUE_ID,
        "owner_id": str(OWNER_ID), "status": "APPROVED", "sale_intent": "FOR_SALE", "version": 7,
        "identity_confirmed": True, "acquisition_cost_minor": 50, "store_price_minor": 100,
        "product_type": "CARD", "game": "One Piece", "name": "Uta", "set_name": "Set", "card_number": "OP13-023",
        "variant": "Foil", "rarity": "SR", "language": "English", "catalogue_language": "English",
        "condition": "Near Mint", "condition_review_status": None, "grading_company": None, "grade": None,
        "seal_status": None, "storage_location_id": "55555555-5555-5555-5555-555555555555",
        "registered_location_id": "55555555-5555-5555-5555-555555555555", "registered_location_active": True,
    }
    item.update(overrides)
    return item


def _link(link_id: str, inventory_id, owner_id, *, state="PUBLISHED", price=100, priority=1, **overrides) -> dict:
    row = {
        "id": link_id, "inventory_id": str(inventory_id), "owner_id": str(owner_id), "version": 3,
        "sync_state": state, "listing_key": POOL["listing_key"], "allocation_priority": priority,
        "test_mode": False, "shop_domain": SHOP, "shopify_product_gid": POOL_PRODUCT,
        "shopify_variant_gid": POOL_VARIANT, "shopify_inventory_item_gid": POOL_ITEM,
        "shopify_location_gid": LOCATION, "shopify_publication_gid": PUBLICATION, "sku": POOL["sku"],
        "reserved_order_reference": None, "reserved_line_reference": None,
        # item columns the SQL functions join to
        "store_price_minor": price, "item_status": "APPROVED", "sale_intent": "FOR_SALE",
    }
    row.update(overrides)
    return row


class FakeDB:
    """In-memory stand-in for the migration's functions over tcg.shopify_inventory_links."""

    def __init__(self, links: list[dict], *, item=None, installed=True, rejoin_error=None):
        self.links = {link["id"]: link for link in links}
        self.item = item or _item()
        self.installed = installed
        self.rejoin_error = rejoin_error
        self.locks: set[str] = set()
        self.audit: list[str] = []
        self.calls: list[str] = []
        self.detach_args = None

    def _own(self) -> dict:
        return next(l for l in self.links.values() if l["inventory_id"] == str(INVENTORY_ID))

    def _live(self, own: dict) -> list[dict]:
        return sorted((l for l in self.links.values()
                       if l["id"] != own["id"] and l["sync_state"] == "PUBLISHED" and not l["test_mode"]
                       and l["shop_domain"] == own["shop_domain"]
                       and l["shopify_variant_gid"] == own["shopify_variant_gid"]),
                      key=lambda l: (l["allocation_priority"], l["id"]))

    async def fetchval(self, query, *args):
        sql = " ".join(query.split())
        self.calls.append(sql)
        if "to_regprocedure" in sql:
            return self.installed
        if "pg_try_advisory_lock" in sql:
            if args[0] in self.locks:
                return False
            self.locks.add(args[0])
            return True
        if "pg_advisory_unlock" in sql:
            self.locks.discard(args[0])
            return True
        if "shopify_pool_rejoin_context" in sql:
            assert args[0] == INVENTORY_ID and args[1] == OWNER_ID and args[2] == self.item["version"]
            own = self._own()
            return json.dumps({
                "link": {key: own[key] for key in (
                    "id", "version", "sync_state", "listing_key", "test_mode", "shop_domain",
                    "shopify_product_gid", "shopify_variant_gid", "shopify_inventory_item_gid",
                    "shopify_location_gid", "shopify_publication_gid", "sku")} | {"reserved": False},
                "members": [{
                    "link_id": l["id"], "version": l["version"], "shopify_product_gid": l["shopify_product_gid"],
                    "shopify_inventory_item_gid": l["shopify_inventory_item_gid"],
                    "shopify_location_gid": l["shopify_location_gid"],
                    "shopify_publication_gid": l["shopify_publication_gid"],
                    "store_price_minor": l["store_price_minor"],
                    "sellable": l["item_status"] == "APPROVED" and l["sale_intent"] == "FOR_SALE",
                    "reserved": l["reserved_order_reference"] is not None,
                } for l in self._live(own)],
                "other_live_on_product": 0,
            })
        if "rejoin_shopify_raw_pool_member" in sql:
            if self.rejoin_error:
                raise self.rejoin_error
            own = self.links[str(args[6])]
            if own["sync_state"] == "PUBLISHED":
                return json.dumps(own)
            members = json.loads(args[9])
            assert own["version"] == args[7] and own["sync_state"] == "ARCHIVED"
            assert self.item["store_price_minor"] == args[8]
            assert sorted(m["link_id"] for m in members) == sorted(l["id"] for l in self._live(own))
            for member in members:
                assert self.links[member["link_id"]]["version"] == member["version"]
                assert self.links[member["link_id"]]["store_price_minor"] == args[8]
            own.update(sync_state="PUBLISHED", synced_price_minor=args[8], version=own["version"] + 1)
            self.audit.append("SHOPIFY_RAW_POOL_MEMBER_REJOINED")
            return json.dumps(own)
        if "relink_archived_shopify_link" in sql:
            self.detach_args = args
            own = self.links[str(args[6])]
            own.update(listing_key=f"inventory:{INVENTORY_ID}", allocation_priority=1,
                       shopify_product_gid=args[9], shopify_variant_gid=args[10],
                       shopify_inventory_item_gid=args[11], sku=args[14], sync_state="DRAFT",
                       version=own["version"] + 1)
            self.audit.append("SHOPIFY_RAW_POOL_LINK_DETACHED")
            return json.dumps(own)
        if "shopify_publication_context" in sql:
            return {"item": deepcopy(self.item), "existing_link": deepcopy(self._own()),
                    "pooled_membership": None, "media_assets": [], "shipping_profiles": []}
        if "mark_shopify_inventory_published" in sql:
            own = self._own()
            own.update(sync_state="PUBLISHED")
            return deepcopy(own)
        raise AssertionError(f"Unexpected SQL: {sql}")

    def transaction(self):
        class _Tx:
            async def __aenter__(self_inner):
                return self

            async def __aexit__(self_inner, *exc):
                return False

        return _Tx()


def _pool_product(*, quantity, status="ACTIVE", price="1.00", policy="DENY", sku=None,
                  description=POOLED_DESCRIPTION) -> dict:
    return {
        "id": POOL_PRODUCT, "handle": "drop-rate-inv-anchor", "status": status, "descriptionHtml": description,
        "variants": {"nodes": [{
            "id": POOL_VARIANT, "price": price, "inventoryPolicy": policy, "inventoryQuantity": quantity,
            "inventoryItem": {"id": POOL_ITEM, "sku": sku or POOL["sku"], "tracked": True},
        }]},
    }


class FakeShopify:
    def __init__(self, product: dict | None, *, published=True):
        self.products = {POOL_PRODUCT: deepcopy(product)} if product else {}
        self.published = {POOL_PRODUCT: published}
        self.calls: list[tuple] = []
        self.fail: dict[str, Exception] = {}

    def _variant(self, product_id=POOL_PRODUCT):
        return self.products[product_id]["variants"]["nodes"][0]

    def _maybe_fail(self, name):
        if name in self.fail:
            raise self.fail.pop(name)

    async def find_product_snapshot(self, product_id):
        self.calls.append(("snapshot", product_id))
        product = self.products.get(product_id)
        return deepcopy(product) if product else None

    async def get_product_snapshot(self, product_id):
        product = await self.find_product_snapshot(product_id)
        if product is None:
            raise ShopifyApiError("no product")
        return product

    async def product_published_on_publication(self, *, product_id, publication_id):
        self.calls.append(("published_check", product_id))
        assert publication_id == PUBLICATION
        return self.published.get(product_id, False)

    async def set_inventory_quantity(self, *, inventory_item_id, location_id, quantity,
                                     idempotency_key, change_from_quantity=None):
        self.calls.append(("quantity", inventory_item_id, quantity, change_from_quantity))
        self._maybe_fail("quantity")
        assert location_id == LOCATION
        variant = self._variant()
        if change_from_quantity is not None and variant["inventoryQuantity"] != change_from_quantity:
            raise ShopifyApiError("compare-and-set quantity mismatch")
        variant["inventoryQuantity"] = quantity

    async def set_product_status(self, *, product_id, status):
        self.calls.append(("status", product_id, status))
        self._maybe_fail("status")
        self.products[product_id]["status"] = status

    async def publish_product(self, *, product_id, publication_id):
        self.calls.append(("publish", product_id))
        self._maybe_fail("publish")
        self.published[product_id] = True

    async def unpublish_product(self, *, product_id, publication_id):
        self.calls.append(("unpublish", product_id))
        self.published[product_id] = False

    async def update_product(self, *, product_id, product):
        self.calls.append(("description", product_id))
        self.products[product_id]["descriptionHtml"] = product["descriptionHtml"]
        return self.products[product_id]

    async def update_variant_pool_identity(self, *, product_id, variant_id, price, sku):
        self.calls.append(("price", product_id, price, sku))
        self._maybe_fail("price")
        self._variant(product_id)["price"] = price
        self._variant(product_id)["inventoryItem"]["sku"] = sku

    def writes(self):
        return [call for call in self.calls if call[0] not in {"snapshot", "published_check"}]


def _uta_pool(*, other_price=100):
    """This copy ARCHIVED, plus two live copies: one ours, one another owner's."""
    return [
        _link(OWN_LINK, INVENTORY_ID, OWNER_ID, state="ARCHIVED", priority=1),
        _link("aaaaaaaa-0000-0000-0000-000000000001", uuid4(), OWNER_ID, priority=2, price=other_price),
        _link("aaaaaaaa-0000-0000-0000-000000000002", uuid4(), OTHER_OWNER, priority=3, price=other_price),
    ]


async def _rejoin(db: FakeDB, shopify: FakeShopify, *, settings=None, item=None):
    item = item or db.item
    return await rejoin.rejoin_archived_pool_member(
        db, shopify, settings=settings or _settings(), item=item, existing=db._own(),
        inventory_id=INVENTORY_ID, owner_id=OWNER_ID, actor_user_id=ACTOR, automation_event_id=None,
        request_id="request-1")


# --- re-join adds exactly one unit ------------------------------------------

@pytest.mark.asyncio
async def test_rejoin_adds_exactly_one_unit_with_compare_and_set():
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(_pool_product(quantity=2))

    result = await _rejoin(db, shopify)

    assert result["status"] == "PUBLISHED_TO_POOL" and result["rejoined"] is True
    assert result["pool"]["quantity"] == 3 and result["pool"]["reactivated"] is False
    # One stock write, from exactly the live count to one more.
    assert [c for c in shopify.writes() if c[0] == "quantity"] == [("quantity", POOL_ITEM, 3, 2)]
    assert shopify._variant()["inventoryQuantity"] == 3
    # Price, status and description untouched on a live pool at the same price.
    assert not any(c[0] in {"price", "status", "publish", "description"} for c in shopify.calls)
    assert db._own()["sync_state"] == "PUBLISHED"
    assert db.audit == ["SHOPIFY_RAW_POOL_MEMBER_REJOINED"]
    assert not db.locks


@pytest.mark.asyncio
async def test_another_owners_copy_is_untouched():
    db = FakeDB(_uta_pool())
    before = deepcopy({k: v for k, v in db.links.items() if k != OWN_LINK})
    await _rejoin(db, FakeShopify(_pool_product(quantity=2)))
    after = {k: v for k, v in db.links.items() if k != OWN_LINK}
    assert after == before
    other = next(l for l in after.values() if l["owner_id"] == str(OTHER_OWNER))
    assert other["sync_state"] == "PUBLISHED" and other["version"] == 3


# --- idempotency ------------------------------------------------------------

@pytest.mark.asyncio
async def test_retry_after_success_never_adds_stock_twice():
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(_pool_product(quantity=2))
    await _rejoin(db, shopify)
    writes = len(shopify.writes())

    again = await _rejoin(db, shopify)

    assert again["status"] == "ALREADY_LINKED"
    assert len(shopify.writes()) == writes
    assert shopify._variant()["inventoryQuantity"] == 3


@pytest.mark.asyncio
async def test_retry_through_the_publisher_returns_already_linked(monkeypatch):
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(_pool_product(quantity=2))
    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings())
    await _rejoin(db, shopify)
    writes = len(shopify.writes())
    result = await pipeline.publish_inventory_to_shopify(
        db, inventory_id=INVENTORY_ID, owner_id=OWNER_ID, expected_version=7, actor_user_id=ACTOR,
        automation_event_id=None, request_id="r", test_mode=False, client=shopify)
    assert result["status"] == "ALREADY_LINKED"
    assert len(shopify.writes()) == writes


@pytest.mark.asyncio
async def test_double_tap_while_pool_is_locked_is_retryable_with_no_write():
    db = FakeDB(_uta_pool())
    db.locks.add(POOL["listing_key"])
    shopify = FakeShopify(_pool_product(quantity=2))
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.status_code == 503 and exc.value.detail["retryable"] is True
    assert shopify.calls == []


@pytest.mark.asyncio
async def test_stock_already_above_live_copies_is_never_added_to():
    # e.g. an attempt interrupted after its stock write: never +1 again.
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(_pool_product(quantity=3))
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.status_code == 409 and exc.value.detail["reason_code"] == "POOL_NEEDS_CHECK"
    assert shopify.writes() == [] and db._own()["sync_state"] == "ARCHIVED"


@pytest.mark.asyncio
async def test_checkout_holding_a_unit_is_retryable_before_any_write():
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(_pool_product(quantity=1))
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.status_code == 503 and exc.value.detail["retryable"] is True
    assert shopify.writes() == []


# --- one price per pool -------------------------------------------------------

@pytest.mark.asyncio
async def test_price_mismatch_with_live_copies_fails_closed_and_shows_the_pool_price():
    db = FakeDB(_uta_pool(), item=_item(store_price_minor=1066))
    shopify = FakeShopify(_pool_product(quantity=2, price="1.00"))

    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)

    detail = exc.value.detail
    assert exc.value.status_code == 409 and detail["reason_code"] == "POOL_PRICE_MISMATCH"
    assert detail["pool_price_minor"] == 100 and detail["store_price_minor"] == 1066
    assert "£1.00" in detail["seller_reason"] and detail["retryable"] is False
    # Other copies keep their price; nothing was written anywhere.
    assert shopify.writes() == [] and shopify._variant()["price"] == "1.00"
    assert db._own()["sync_state"] == "ARCHIVED" and not db.locks


@pytest.mark.asyncio
async def test_live_copies_disagreeing_with_the_shared_price_need_a_check():
    db = FakeDB(_uta_pool(other_price=150))
    shopify = FakeShopify(_pool_product(quantity=2, price="1.00"))
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.detail["reason_code"] == "POOL_NEEDS_CHECK"
    assert shopify.writes() == []


@pytest.mark.asyncio
async def test_parked_pool_with_no_live_copies_relists_at_this_copys_own_price():
    # Monkey.D.Luffy: only other copy sold at £5.21; pool product DRAFT at 0.
    db = FakeDB([
        _link(OWN_LINK, INVENTORY_ID, OWNER_ID, state="ARCHIVED", priority=2),
        _link("bbbbbbbb-0000-0000-0000-000000000001", uuid4(), OWNER_ID, state="SOLD", price=521, priority=1),
    ], item=_item(store_price_minor=1066, name="Monkey.D.Luffy"))
    shopify = FakeShopify(_pool_product(quantity=0, status="DRAFT", price="5.21"), published=False)

    result = await _rejoin(db, shopify)

    assert result["pool"] == result["pool"] | {"quantity": 1, "price_minor": 1066, "price_changed": True,
                                               "reactivated": True}
    product = shopify.products[POOL_PRODUCT]
    assert product["status"] == "ACTIVE" and shopify.published[POOL_PRODUCT] is True
    assert shopify._variant()["price"] == "10.66" and shopify._variant()["inventoryQuantity"] == 1
    assert ("quantity", POOL_ITEM, 1, 0) in shopify.calls
    assert db._own()["sync_state"] == "PUBLISHED" and db._own()["synced_price_minor"] == 1066


@pytest.mark.asyncio
@pytest.mark.parametrize("product, reason", [
    (_pool_product(quantity=0, status="DRAFT", policy="CONTINUE"), "overselling"),
    (_pool_product(quantity=0, status="DRAFT", sku="DRP-SOMETHINGELSE0000"), "SKU"),
    (_pool_product(quantity=0, status="DRAFT", description="<p>Hand-edited</p>"), "description"),
])
async def test_parked_pool_is_not_reactivated_when_something_else_is_wrong(product, reason):
    db = FakeDB([_link(OWN_LINK, INVENTORY_ID, OWNER_ID, state="ARCHIVED")])
    shopify = FakeShopify(product, published=False)
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.status_code == 409 and reason in exc.value.detail["message"]
    assert shopify.writes() == [] and shopify.products[POOL_PRODUCT]["status"] == "DRAFT"


@pytest.mark.asyncio
async def test_parked_pool_with_live_copies_on_it_is_not_reactivated():
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(_pool_product(quantity=2, status="ARCHIVED"))
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.detail["reason_code"] == "POOL_NEEDS_CHECK" and shopify.writes() == []


# --- Shopify or database failure: nothing half-done ---------------------------

@pytest.mark.asyncio
async def test_shopify_failure_gives_a_clear_reason_and_undoes_the_price():
    db = FakeDB([_link(OWN_LINK, INVENTORY_ID, OWNER_ID, state="ARCHIVED")], item=_item(store_price_minor=1066))
    shopify = FakeShopify(_pool_product(quantity=0, status="DRAFT", price="5.21"), published=False)
    shopify.fail["quantity"] = ShopifyApiError("Shopify 503")

    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)

    detail = exc.value.detail
    assert exc.value.status_code == 502 and detail["reason_code"] == "POOL_REJOIN_SHOPIFY_FAILED"
    assert detail["seller_reason"] == rejoin.SHOPIFY_FAILED_REASON and detail["retryable"] is True
    assert shopify._variant()["price"] == "5.21" and shopify._variant()["inventoryQuantity"] == 0
    assert shopify.products[POOL_PRODUCT]["status"] == "DRAFT"
    assert db._own()["sync_state"] == "ARCHIVED" and db.audit == [] and not db.locks


@pytest.mark.asyncio
async def test_publication_failure_after_reactivation_restores_everything():
    db = FakeDB([_link(OWN_LINK, INVENTORY_ID, OWNER_ID, state="ARCHIVED")])
    shopify = FakeShopify(_pool_product(quantity=0, status="DRAFT"), published=False)
    shopify.fail["publish"] = ShopifyApiError("publication refused")

    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)

    assert exc.value.status_code == 502
    assert shopify.products[POOL_PRODUCT]["status"] == "DRAFT"
    assert shopify._variant()["inventoryQuantity"] == 0
    assert ("quantity", POOL_ITEM, 0, 1) in shopify.calls  # compare-and-set back down
    assert db._own()["sync_state"] == "ARCHIVED"


@pytest.mark.asyncio
async def test_database_refusal_after_shopify_write_restores_the_stock():
    db = FakeDB(_uta_pool(), rejoin_error=asyncpg.PostgresError("Live pool membership changed before re-join"))
    shopify = FakeShopify(_pool_product(quantity=2))

    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)

    assert exc.value.status_code == 409 and exc.value.detail["retryable"] is True
    assert shopify._variant()["inventoryQuantity"] == 2
    assert ("quantity", POOL_ITEM, 2, 3) in shopify.calls
    assert db._own()["sync_state"] == "ARCHIVED" and not db.locks


# --- other refusals before any write ----------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("settings, installed", [(_settings(shopify_join_existing_pool_enabled=False), True),
                                                 (_settings(), False)])
async def test_switched_off_or_migration_missing_keeps_the_old_reason(settings, installed):
    db = FakeDB(_uta_pool(), installed=installed)
    shopify = FakeShopify(_pool_product(quantity=2))
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify, settings=settings)
    assert exc.value.detail["reason_code"] == "POOL_REJOIN_UNAVAILABLE"
    assert exc.value.detail["seller_reason"] == rejoin.UNAVAILABLE_REASON
    assert shopify.calls == []


@pytest.mark.asyncio
async def test_copy_whose_condition_changed_no_longer_belongs_to_the_pool():
    db = FakeDB(_uta_pool(), item=_item(condition="Lightly Played"))
    shopify = FakeShopify(_pool_product(quantity=2))
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.detail["reason_code"] == "POOL_IDENTITY_CHANGED" and shopify.calls == []


@pytest.mark.asyncio
async def test_missing_pool_product_with_live_copies_on_it_needs_a_check():
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(None)
    with pytest.raises(HTTPException) as exc:
        await _rejoin(db, shopify)
    assert exc.value.detail["reason_code"] == "POOL_NEEDS_CHECK" and shopify.writes() == []


# --- pool product gone: published as its own single listing ------------------

class SingleListingShopify(FakeShopify):
    NEW_PRODUCT = "gid://shopify/Product/10"

    async def list_collections_by_title(self):
        return {}

    async def find_product_by_handle(self, handle):
        self.calls.append(("find_by_handle", handle))
        return None

    async def create_product(self, product):
        self.calls.append(("create_product",))
        self.products[self.NEW_PRODUCT] = {"id": self.NEW_PRODUCT, "status": "DRAFT"}
        return {"id": self.NEW_PRODUCT, "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/20"}]}}

    async def update_variant(self, **kwargs):
        self.calls.append(("update_variant", kwargs["price"]))
        return {"inventoryItem": {"id": "gid://shopify/InventoryItem/30"}}

    async def activate_inventory(self, **kwargs):
        self.calls.append(("activate",))

    async def set_inventory_quantity(self, *, inventory_item_id, **kwargs):
        self.calls.append(("quantity", inventory_item_id, kwargs["quantity"], kwargs.get("change_from_quantity")))

    async def set_product_status(self, *, product_id, status):
        self.calls.append(("status", product_id, status))

    async def product_published_on_publication(self, **kwargs):
        return True


@pytest.mark.asyncio
async def test_pool_product_missing_publishes_this_copy_as_its_own_listing(monkeypatch):
    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings(shopify_join_existing_pool_enabled=True))
    monkeypatch.setattr(pipeline, "_launch_completeness", lambda *a, **k: (
        {"requiredCollections": []},
        {"complete": True, "blockers": [], "mediaReadiness": {"shopifyFileIds": []}, "shippingSpec": {}}))
    monkeypatch.setattr(pipeline, "product_create_input", lambda plan, handle: {"handle": handle})
    monkeypatch.setattr(pipeline, "verify_remote_product", lambda *a, **k: {"complete": True, "blockers": []})

    async def no_join(*args, **kwargs):
        return None

    async def copy_group(*args, **kwargs):
        return {"status": "SYNCED"}

    async def google(*args, **kwargs):
        return {"status": "NOT_CONFIGURED"}

    monkeypatch.setattr(pipeline, "join_existing_raw_pool", no_join)
    monkeypatch.setattr(pipeline, "sync_shopify_copy_group_metadata", copy_group)
    monkeypatch.setattr(pipeline, "sync_google_channel", google)
    db = FakeDB([
        _link(OWN_LINK, INVENTORY_ID, OWNER_ID, state="ARCHIVED", priority=2),
        _link("bbbbbbbb-0000-0000-0000-000000000001", uuid4(), OWNER_ID, state="SOLD", price=521, priority=1),
    ], item=_item(store_price_minor=1066))
    shopify = SingleListingShopify(None)

    result = await pipeline.publish_inventory_to_shopify(
        db, inventory_id=INVENTORY_ID, owner_id=OWNER_ID, expected_version=7, actor_user_id=ACTOR,
        automation_event_id=None, request_id="r", test_mode=False, client=shopify)

    assert result["status"] == "PUBLISHED"
    assert ("create_product",) in shopify.calls and ("update_variant", "10.66") in shopify.calls
    # One unit on the copy's own new product; the vanished pool is not written to.
    assert ("quantity", "gid://shopify/InventoryItem/30", 1, None) in shopify.calls
    assert not any(call[0] == "quantity" and call[1] == POOL_ITEM for call in shopify.calls)
    args = db.detach_args
    assert args[6] == UUID(OWN_LINK) and args[7] == 3
    assert args[9] == SingleListingShopify.NEW_PRODUCT and args[14] == "INV-OWN" and args[15] == 1066
    own = db._own()
    assert own["listing_key"] == f"inventory:{INVENTORY_ID}" and own["sync_state"] == "PUBLISHED"
    assert db.audit == ["SHOPIFY_RAW_POOL_LINK_DETACHED"]
    assert not any("save_shopify_inventory_draft" in call for call in db.calls)


@pytest.mark.asyncio
async def test_publisher_rejoins_and_syncs_copy_group(monkeypatch):
    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings())
    synced = []

    async def copy_group(connection, client, *, catalogue_id):
        synced.append(catalogue_id)
        return {"status": "SYNCED"}

    monkeypatch.setattr(pipeline, "sync_shopify_copy_group_metadata", copy_group)
    db = FakeDB(_uta_pool())
    shopify = FakeShopify(_pool_product(quantity=2))
    result = await pipeline.publish_inventory_to_shopify(
        db, inventory_id=INVENTORY_ID, owner_id=OWNER_ID, expected_version=7, actor_user_id=ACTOR,
        automation_event_id=None, request_id="r", test_mode=False, client=shopify)
    assert result["status"] == "PUBLISHED_TO_POOL" and result["pool"]["quantity"] == 3
    assert synced == [CATALOGUE_ID]


# --- migration contract ----------------------------------------------------------

def test_migration_defines_the_functions_the_module_calls_with_narrow_grants():
    sql = MIGRATION.read_text(encoding="utf-8")
    for signature in (rejoin.REJOIN_FUNCTION_SIGNATURE, rejoin.CONTEXT_FUNCTION_SIGNATURE,
                      rejoin.DETACH_FUNCTION_SIGNATURE):
        name, args = re.match(r"(tcg\.\w+)\((.*)\)", signature).groups()
        compact = re.sub(r"\s+", "", sql)
        assert f"grantexecuteonfunction{name}({args})totcg_api" in compact, name
        assert f"revokeallonfunction{name}({args})fromanon,authenticated,service_role" in compact, name
    assert "security definer" in sql and "insert into tcg.audit_events" in sql
    code = " ".join(line.split("--", 1)[0] for line in sql.lower().splitlines())
    assert "alter table" not in code and "drop " not in code


# --- archived single-copy link (Pikachu 58, 3 Dec 2026) ------------------------

PIKACHU_PRODUCT = "gid://shopify/Product/10769188225371"
OLD_FILE = "gid://shopify/MediaImage/58773330133339"
NEW_FILE = "gid://shopify/MediaImage/59860470038875"


class SingleLinkDB:
    def __init__(self, link: dict, *, installed=True):
        self.link = link
        self.installed = installed
        self.calls: list[str] = []
        self.relink_args = None

    async def fetchval(self, query, *args):
        sql = " ".join(query.split())
        self.calls.append(sql)
        if "to_regprocedure" in sql:
            return self.installed
        if "advisory" in sql:
            return True
        if "shopify_publication_context" in sql:
            return {"item": _item(store_price_minor=813, name="Pikachu"), "existing_link": deepcopy(self.link),
                    "pooled_membership": None, "media_assets": [], "shipping_profiles": []}
        if "relink_archived_shopify_link" in sql:
            self.relink_args = args
            self.link.update(shopify_product_gid=args[9], shopify_variant_gid=args[10],
                             shopify_inventory_item_gid=args[11], sync_state="DRAFT", version=self.link["version"] + 1)
            return json.dumps(self.link)
        if "save_shopify_inventory_draft" in sql:
            assert args[8] == self.link["shopify_product_gid"]
            self.link.update(sync_state="DRAFT")
            return deepcopy(self.link)
        if "mark_shopify_inventory_published" in sql:
            self.link.update(sync_state="PUBLISHED")
            return deepcopy(self.link)
        raise AssertionError(f"Unexpected SQL: {sql}")


class SingleCopyShopify:
    def __init__(self, *, remote_status="DRAFT", gone=False, media=(OLD_FILE,)):
        self.gone = gone
        self.status = remote_status
        self.media = list(media)
        self.calls: list[tuple] = []

    async def list_collections_by_title(self):
        return {}

    async def find_product_by_handle(self, handle):
        self.calls.append(("find_by_handle",))
        if self.gone:
            return None
        return {"id": PIKACHU_PRODUCT, "handle": handle, "status": self.status,
                "metafield": {"value": "INV-OWN"}}

    async def find_product_by_id(self, product_id):
        # Plan 30: a listing whose address changed is found by its linked id.
        self.calls.append(("find_by_id", product_id))
        if self.gone:
            return None
        return {"id": product_id, "handle": "pikachu-58-base-set-english-own000", "status": self.status,
                "metafield": {"value": "INV-OWN"}}

    async def find_product_snapshot(self, product_id):
        self.calls.append(("find_snapshot", product_id))
        return None if self.gone else {"id": product_id}

    async def update_product(self, *, product_id, product):
        self.calls.append(("update_product", product_id))
        return {"id": product_id, "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/54211614933339"}]}}

    async def create_product(self, product):
        self.calls.append(("create_product",))
        return {"id": "gid://shopify/Product/77", "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/78"}]}}

    async def attach_file_to_product(self, *, file_id, product_id):
        self.calls.append(("attach", file_id))
        if file_id not in self.media:
            self.media.append(file_id)

    async def product_media_images(self, product_id):
        self.calls.append(("media_list", product_id))
        return [{"id": media_id, "width": 600, "height": 825} for media_id in self.media]

    async def detach_file_from_product(self, *, file_id, product_id):
        self.calls.append(("detach", file_id))
        self.media.remove(file_id)

    async def update_variant(self, **kwargs):
        product = "77" if self.gone else "56344907088219"
        return {"inventoryItem": {"id": f"gid://shopify/InventoryItem/{product}"}}

    async def activate_inventory(self, **kwargs):
        pass

    async def set_inventory_quantity(self, **kwargs):
        pass

    async def get_product_snapshot(self, product_id):
        return {"id": product_id, "media": {"nodes": [{"id": m} for m in self.media]}}

    async def set_product_status(self, *, product_id, status):
        self.calls.append(("status", status))

    async def publish_product(self, **kwargs):
        pass

    async def product_published_on_publication(self, **kwargs):
        return True


def _single_link(**overrides):
    link = {"id": OWN_LINK, "inventory_id": str(INVENTORY_ID), "owner_id": str(OWNER_ID), "version": 3,
            "sync_state": "ARCHIVED", "listing_key": f"catalogue:{INVENTORY_ID}", "allocation_priority": 1,
            "test_mode": False, "shop_domain": SHOP, "shopify_product_gid": PIKACHU_PRODUCT,
            "shopify_variant_gid": "gid://shopify/ProductVariant/54211614933339",
            "shopify_inventory_item_gid": "gid://shopify/InventoryItem/56344907088219"}
    link.update(overrides)
    return link


@pytest.fixture
def single_copy_pipeline(monkeypatch):
    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings())
    monkeypatch.setattr(pipeline, "_launch_completeness", lambda *a, **k: (
        {"requiredCollections": []},
        {"complete": True, "blockers": [], "mediaReadiness": {"shopifyFileIds": [NEW_FILE]}, "shippingSpec": {}}))
    monkeypatch.setattr(pipeline, "product_create_input", lambda plan, handle: {"handle": handle})

    def verify(plan, snapshot, *, expected_media_file_ids, **kwargs):
        # The real rule: the gallery must be exactly the approved files.
        actual = {node["id"] for node in snapshot["media"]["nodes"]}
        blockers = [] if actual == expected_media_file_ids else ["remote media"]
        return {"complete": not blockers, "blockers": blockers}

    async def no_join(*args, **kwargs):
        return None

    async def copy_group(*args, **kwargs):
        return {"status": "SYNCED"}

    async def google(*args, **kwargs):
        return {"status": "NOT_CONFIGURED"}

    monkeypatch.setattr(pipeline, "verify_remote_product", verify)
    monkeypatch.setattr(pipeline, "join_existing_raw_pool", no_join)
    monkeypatch.setattr(pipeline, "sync_shopify_copy_group_metadata", copy_group)
    monkeypatch.setattr(pipeline, "sync_google_channel", google)


async def _publish_single(db, shopify):
    return await pipeline.publish_inventory_to_shopify(
        db, inventory_id=INVENTORY_ID, owner_id=OWNER_ID, expected_version=7, actor_user_id=ACTOR,
        automation_event_id=None, request_id="r", test_mode=False, client=shopify)


@pytest.mark.asyncio
async def test_relisted_copy_drops_its_old_unapproved_picture_and_goes_live(single_copy_pipeline):
    # Pikachu 58: its own DRAFT product kept the first picture; the re-made
    # stock picture was attached next to it and verification refused it (502).
    db = SingleLinkDB(_single_link())
    shopify = SingleCopyShopify(media=(OLD_FILE,))

    result = await _publish_single(db, shopify)

    assert result["status"] == "PUBLISHED"
    assert ("detach", OLD_FILE) in shopify.calls and shopify.media == [NEW_FILE]
    assert ("detach", NEW_FILE) not in shopify.calls
    assert db.relink_args is None and db.link["shopify_product_gid"] == PIKACHU_PRODUCT


@pytest.mark.asyncio
async def test_live_product_gallery_is_never_trimmed(single_copy_pipeline):
    db = SingleLinkDB(_single_link())
    shopify = SingleCopyShopify(remote_status="ACTIVE", media=(OLD_FILE,))
    with pytest.raises(HTTPException) as exc:
        await _publish_single(db, shopify)
    assert exc.value.status_code == 502 and exc.value.detail["blockers"] == ["remote media"]
    assert not any(call[0] in {"media_list", "detach"} for call in shopify.calls)


@pytest.mark.asyncio
async def test_archived_copy_whose_own_product_is_gone_gets_a_fresh_listing(single_copy_pipeline):
    db = SingleLinkDB(_single_link())
    shopify = SingleCopyShopify(gone=True, media=())

    result = await _publish_single(db, shopify)

    assert result["status"] == "PUBLISHED"
    assert ("find_snapshot", PIKACHU_PRODUCT) in shopify.calls and ("create_product",) in shopify.calls
    args = db.relink_args
    assert args[6] == UUID(OWN_LINK) and args[7] == 3
    assert args[9] == "gid://shopify/Product/77" and args[11] == "gid://shopify/InventoryItem/77"
    assert db.link["sync_state"] == "PUBLISHED"
    assert not any("save_shopify_inventory_draft" in call for call in db.calls)


@pytest.mark.asyncio
async def test_product_gone_without_the_migration_fails_closed_before_creating(single_copy_pipeline):
    db = SingleLinkDB(_single_link(), installed=False)
    shopify = SingleCopyShopify(gone=True, media=())
    with pytest.raises(HTTPException) as exc:
        await _publish_single(db, shopify)
    assert exc.value.status_code == 409 and "repair is required" in exc.value.detail
    assert ("create_product",) not in shopify.calls


@pytest.mark.asyncio
async def test_handle_miss_with_product_still_present_never_creates_a_duplicate(single_copy_pipeline):
    # Search can miss a product that still exists (or its address changed,
    # Plan 30): the linked product is found by its id, never duplicated.
    db = SingleLinkDB(_single_link())
    shopify = SingleCopyShopify(media=())

    async def handle_miss(handle):
        return None

    shopify.find_product_by_handle = handle_miss
    try:
        await _publish_single(db, shopify)
    except HTTPException:
        pass  # any later refusal is fine; what matters is which product was touched
    assert ("find_by_id", PIKACHU_PRODUCT) in shopify.calls
    assert ("create_product",) not in shopify.calls
    assert ("update_product", PIKACHU_PRODUCT) in shopify.calls


@pytest.mark.asyncio
async def test_linked_product_carrying_another_items_id_is_refused(single_copy_pipeline):
    db = SingleLinkDB(_single_link())
    shopify = SingleCopyShopify(media=())

    async def handle_miss(handle):
        return None

    async def other_item(product_id):
        return {"id": product_id, "handle": "x", "status": "DRAFT", "metafield": {"value": "INV-SOMEONE-ELSE"}}

    shopify.find_product_by_handle = handle_miss
    shopify.find_product_by_id = other_item
    with pytest.raises(HTTPException) as exc:
        await _publish_single(db, shopify)
    assert exc.value.status_code == 409
    assert not any(call[0] in {"create_product", "update_product"} for call in shopify.calls)
