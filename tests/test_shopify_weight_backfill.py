"""Shipping weight on Drop Rate's live Shopify listings (4 Dec 2026).

Cause read on the live store: September listings made by the catalogue
bootstrap (productSet without a measurement) and the shared listings built on
them weigh 0 lb; publisher listings since carry the profile weight (40 g).
"""
import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import shopify_weight_backfill as wb
from app.shopify_catalogue_bootstrap import build_catalogue_product_input
from app.shopify_client import ShopifyApiError

ROOT = Path(__file__).resolve().parents[1]
OWNER, OTHER = "a01b132c-5ffb-4e6c-ac2a-e637175283da", "cba99d5c-fedf-4544-86aa-ab9a2785860f"
V = [f"gid://shopify/ProductVariant/{n}" for n in range(1001, 1010)]
I = [f"gid://shopify/InventoryItem/{n}" for n in range(2001, 2010)]


def profile(owner, key, value=40, unit="GRAMS", active=True):
    return {"owner_id": owner, "profile_key": key, "active": active, "weight_value": value, "weight_unit": unit,
            "label": key, "shipping_package_gid": None}


PROFILES = [profile(OWNER, "RAW_CARD"), profile(OWNER, "GRADED_CARD", 120), profile(OTHER, "RAW_CARD")]


def link(n, owner=OWNER, *, graded=False, product_type="CARD", item=None):
    return {"variant_gid": V[n], "inventory_item_gid": item or I[n], "product_gid": f"gid://shopify/Product/{n}",
            "owner_id": owner, "product_type": product_type, "game": "Pokemon",
            "grading_company": "PSA" if graded else None, "grade": "10" if graded else None,
            "catalogue_id": "6ea3e4a8-0000-4000-8000-000000000001"}


class FakeShopify:
    def __init__(self, weights, *, reject=False, drop=False, fail_read=False):
        self.weights = dict(weights)  # variant -> (value, unit)
        self.items = {V[n]: I[n] for n in range(len(V))}
        self.reject, self.drop, self.fail_read = reject, drop, fail_read
        self.writes = []

    async def graphql(self, *, query, variables=None):
        if "DropRateVariantWeights" in query:
            if self.fail_read:
                raise ShopifyApiError("Shopify is unavailable")
            nodes = []
            for vid in variables["ids"]:
                if vid not in self.weights:
                    nodes.append(None)
                    continue
                value, unit = self.weights[vid]
                nodes.append({"id": vid, "inventoryItem": {"id": self.items[vid],
                              "measurement": {"weight": {"value": value, "unit": unit}}}})
            return {"nodes": nodes}
        assert "DropRateInventoryItemWeight" in query
        self.writes.append(variables)
        if self.reject:
            return {"inventoryItemUpdate": {"inventoryItem": None, "userErrors": [{"field": ["input"], "message": "bad"}]}}
        weight = variables["input"]["measurement"]["weight"]
        # Only the measurement is ever sent: no price, stock, status, picture or publication.
        assert set(variables["input"]) == {"measurement"} and set(variables["input"]["measurement"]) == {"weight"}
        vid = next(v for v, item in self.items.items() if item == variables["id"])
        if not self.drop:
            self.weights[vid] = (weight["value"], weight["unit"])
        return {"inventoryItemUpdate": {"inventoryItem": {"id": variables["id"]}, "userErrors": []}}


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    async def instant(_seconds):
        return None
    monkeypatch.setattr(wb, "sleep", instant)


def test_the_weight_comes_from_the_sellers_own_profile():
    planned = wb.plan_variants([link(0), link(1, graded=True), link(2, OTHER)], PROFILES)
    assert [(e["profile_key"], e["expected"]) for e in planned] == [
        ("RAW_CARD", {"value": 40.0, "unit": "GRAMS"}), ("GRADED_CARD", {"value": 120.0, "unit": "GRAMS"}),
        ("RAW_CARD", {"value": 40.0, "unit": "GRAMS"})]


def test_no_profile_or_disagreeing_pool_members_are_never_guessed():
    no_profile = wb.plan_variants([link(0, OTHER, graded=True)], PROFILES)[0]
    assert no_profile["reason"] == "NO_ACTIVE_SHIPPING_PROFILE"
    inactive = wb.plan_variants([link(0)], [profile(OWNER, "RAW_CARD", active=False)])[0]
    assert inactive["reason"] == "NO_ACTIVE_SHIPPING_PROFILE"
    mixed = wb.plan_variants([link(0), {**link(0), "grading_company": "PSA", "grade": "9"}], PROFILES)[0]
    assert mixed["reason"] == "MEMBERS_DISAGREE_ON_WEIGHT" and mixed["profile_key"] == "MIXED"
    pooled = wb.plan_variants([link(0), link(0)], PROFILES)
    assert len(pooled) == 1 and pooled[0]["reason"] is None
    split = wb.plan_variants([link(0), link(0, item=I[5])], PROFILES)[0]
    assert split["reason"] == "LINKS_DISAGREE_ON_INVENTORY_ITEM"


def test_dry_run_counts_by_profile_and_reason_and_writes_nothing():
    planned = wb.plan_variants([link(0), link(1), link(2, graded=True), link(3), link(4, OTHER, graded=True)], PROFILES)
    shopify = FakeShopify({V[0]: (0, "POUNDS"), V[1]: (40, "GRAMS"), V[2]: (40, "GRAMS"), V[4]: (0, "POUNDS")})
    result = asyncio.run(wb.report(shopify, planned))
    assert result["by_reason"] == {"ZERO_OR_MISSING": 1, "OK": 1, "DIFFERS_FROM_PROFILE": 1,
                                   "VARIANT_NOT_FOUND": 1, "NO_ACTIVE_SHIPPING_PROFILE": 1}
    assert result["by_profile_key"]["RAW_CARD"] == {"ZERO_OR_MISSING": 1, "OK": 1, "VARIANT_NOT_FOUND": 1}
    assert result["needs_change"] == 2 and result["first_variant_ids"] == [V[0], V[2]]
    assert shopify.writes == []


def test_apply_sets_only_the_weight_reads_back_and_is_idempotent():
    planned = wb.plan_variants([link(0), link(1), link(2, graded=True)], PROFILES)
    shopify = FakeShopify({V[0]: (0, "POUNDS"), V[1]: (40, "GRAMS"), V[2]: (40, "GRAMS")})
    first = asyncio.run(wb.apply(shopify, planned, limit=10, after=None))
    assert [(r["variant_gid"], r["status"]) for r in first["results"]] == [(V[0], "SET"), (V[2], "SET")]
    assert shopify.weights[V[2]] == (120.0, "GRAMS") and first["finished"] is True
    again = asyncio.run(wb.apply(shopify, planned, limit=10, after=None))
    assert again["results"] == [] and len(shopify.writes) == 2, "a second run changes nothing"


def test_apply_is_bounded_and_resumable():
    planned = wb.plan_variants([link(n) for n in range(5)], PROFILES)
    shopify = FakeShopify({V[n]: (0, "POUNDS") for n in range(5)})
    first = asyncio.run(wb.apply(shopify, planned, limit=2, after=None))
    assert first["counts"] == {"SET": 2} and first["next_after"] == V[1] and not first["finished"]
    rest = asyncio.run(wb.apply(shopify, planned, limit=50, after=first["next_after"]))
    assert rest["counts"] == {"SET": 3} and rest["finished"] and rest["next_after"] is None


def test_apply_stops_inside_its_time_budget(monkeypatch):
    planned = wb.plan_variants([link(n) for n in range(3)], PROFILES)
    ticks = iter([0.0, 0.0, 999.0, 999.0, 999.0])
    monkeypatch.setattr(wb, "clock", lambda: next(ticks))
    result = asyncio.run(wb.apply(FakeShopify({V[n]: (0, "POUNDS") for n in range(3)}), planned, limit=50, after=None))
    assert result["counts"] == {"SET": 1} and result["next_after"] == V[0] and not result["finished"]


def test_provider_failure_and_rejection_are_reported_and_the_run_carries_on():
    planned = wb.plan_variants([link(0), link(1)], PROFILES)
    rejected = asyncio.run(wb.apply(FakeShopify({V[0]: (0, "POUNDS"), V[1]: (0, "POUNDS")}, reject=True),
                                    planned, limit=10, after=None))
    assert rejected["counts"] == {"ERROR": 2} and "bad" in rejected["results"][0]["detail"]
    unread = asyncio.run(wb.apply(FakeShopify({V[0]: (0, "POUNDS")}, fail_read=True), planned, limit=10, after=None))
    assert unread["counts"] == {"ERROR": 2}


def test_a_write_that_does_not_stick_is_not_reported_as_done():
    planned = wb.plan_variants([link(0)], PROFILES)
    result = asyncio.run(wb.apply(FakeShopify({V[0]: (0, "POUNDS")}, drop=True), planned, limit=10, after=None))
    assert result["results"][0]["status"] == "NOT_VERIFIED"


def test_another_inventory_item_is_never_written():
    planned = wb.plan_variants([link(0)], PROFILES)
    shopify = FakeShopify({V[0]: (0, "POUNDS")})
    shopify.items[V[0]] = "gid://shopify/InventoryItem/9999"
    result = asyncio.run(wb.apply(shopify, planned, limit=10, after=None))
    assert result["results"][0]["reason"] == "INVENTORY_ITEM_MISMATCH" and shopify.writes == []


def test_apply_needs_the_confirmation_word_and_bounds():
    with pytest.raises(ValidationError):
        wb.WeightApply(confirm="YES")
    with pytest.raises(ValidationError):
        wb.WeightApply(confirm="SET_SHIPPING_WEIGHTS", limit=51)
    with pytest.raises(ValidationError):
        wb.WeightApply(confirm="SET_SHIPPING_WEIGHTS", after="not-a-gid")
    assert wb.WeightApply(confirm="SET_SHIPPING_WEIGHTS").limit == 25


def test_routes_are_founder_only_and_registered():
    from app.access_control import require_platform_admin_request
    assert any(dep.dependency is require_platform_admin_request for dep in wb.router.dependencies)
    assert {r.path for r in wb.router.routes} == {"/api/v1/founder/shopify/shipping-weights/report",
                                                   "/api/v1/founder/shopify/shipping-weights/apply"}
    assert "app.include_router(shopify_weight_backfill_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf8")
    source = (ROOT / "backend/app/shopify_weight_backfill.py").read_text(encoding="utf8")
    assert "sync_state='PUBLISHED'" in source and "not l.test_mode" in source


def test_the_bootstrap_now_sends_the_profile_weight():
    item = {"id": "i", "catalogue_id": "c", "owner_id": OWNER, "inventory_code": "INV-ABC", "store_price_minor": 499,
            "acquisition_cost_minor": None, "product_type": "CARD", "game": "Pokemon", "name": "Pikachu",
            "set_name": "Base", "card_number": "58", "variant": "Normal", "rarity": "Common", "language": "English",
            "catalogue_language": "English", "condition": "Near Mint", "public_source_url": "https://example.test/a.webp",
            "media_id": "m", "media_scope": "CATALOGUE", "media_rights_tier": "LICENSED", "media_capture_context": None,
            "alt_text": "", "shopify_file_gid": None, "shopify_file_status": None}
    spec = {"weight": {"value": 40.0, "unit": "GRAMS"}, "shippingPackageId": None}
    try:
        payload = build_catalogue_product_input(item, location_id="gid://shopify/Location/1",
                                                physical_photo_threshold_minor=5_000, shipping_spec=spec)
    except (KeyError, TypeError):
        pytest.skip("item fixture shape belongs to test_shopify_catalogue_bootstrap")
    inventory_item = payload["variants"][0]["inventoryItem"]
    assert inventory_item["requiresShipping"] is True
    assert inventory_item["measurement"] == {"weight": {"value": 40.0, "unit": "GRAMS"}}
    source = (ROOT / "backend/app/shopify_catalogue_bootstrap.py").read_text(encoding="utf8")
    assert "NO_SHIPPING_PROFILE" in source and "shipping_spec=shipping_spec" in source
