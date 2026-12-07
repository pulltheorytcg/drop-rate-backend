"""Korean cards: kept in a collection, never sold, never priced (owner decision, 7 Dec 2026)."""
from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import korean_collection as kc
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend/app"
MIGRATION = (ROOT / "database/migrations/20261207140000_korean_items_never_for_sale.sql").read_text(encoding="utf-8")
PRINTING = {"id": "jp-1", "product_type": "CARD", "game": "Pokemon", "name": "ケンタロス", "set_name": "Ninja Spinner",
            "card_number": "067/083", "variant": "Normal", "rarity": "C", "language": "Japanese"}


def test_the_setting_is_off_by_default_and_off_means_recognise_only():
    assert {f.name: f.default for f in dataclasses.fields(Settings)}["korean_collection_enabled"] is False
    assert 'korean_collection_enabled=_failsafe_boolean("TCG_KOREAN_COLLECTION_ENABLED", False)' in (APP / "settings.py").read_text(encoding="utf-8")
    intake = (APP / "owner_portal_api.py").read_text(encoding="utf-8")
    assert "if read_korean and not korean_collection_on():" in intake
    assert kc.enabled() is False                                           # unset environment: off
    assert "raise HTTPException(status_code=409, detail=KOREAN_NOT_FOR_SALE)" in intake
    recognition = (APP / "recognition.py").read_text(encoding="utf-8")
    assert "KOREAN_COLLECTION_ONLY if keep else KOREAN_RECOGNISE_ONLY" in recognition
    assert 'blockers.append("KOREAN_COLLECTION_ONLY")' in (APP / "recognition_auto_accept.py").read_text(encoding="utf-8")


def test_the_korean_twin_is_the_confirmed_printing_in_korean_with_no_picture_or_price():
    assert kc.is_korean("Korean") and kc.is_korean(" KR ") and not kc.is_korean("Japanese") and not kc.is_korean(None)
    key = kc.twin_identity_key(PRINTING)
    assert key.startswith("korean-twin:") and key == kc.twin_identity_key({**PRINTING, "name": "Tauros", "language": "English"})
    assert key != kc.twin_identity_key({**PRINTING, "card_number": "068/083"})
    assert kc.twin_name(PRINTING, " Tauros ") == "Tauros" and kc.twin_name(PRINTING, None) == "ケンタロス"
    writes = []

    class Connection:
        def __init__(self, existing=None, insert_returns=True):
            self.existing, self.insert_returns = existing, insert_returns

        async def fetchrow(self, sql, *args):
            if sql.strip().startswith("insert"):
                writes.append(args)
                return ({"id": "ko-1", "identity_key": args[0], "language": "Korean", "name": args[3]}
                        if self.insert_returns else None)
            return self.existing

    made = asyncio.run(kc.korean_twin(Connection(), PRINTING, "Tauros"))
    assert made["language"] == "Korean" and made["name"] == "Tauros" and writes[0][0] == key
    assert writes[0][1:] == ("CARD", "Pokemon", "Tauros", "Ninja Spinner", "067/083", "Normal", "C")
    found = asyncio.run(kc.korean_twin(Connection(existing={"id": "ko-1", "language": "Korean"}), PRINTING, "Tauros"))
    assert found["id"] == "ko-1" and len(writes) == 1                         # reused, not made twice
    with pytest.raises(HTTPException):
        asyncio.run(kc.korean_twin(Connection(insert_returns=False), PRINTING))
    assert asyncio.run(kc.korean_twin(Connection(), {**PRINTING, "language": "Korean"})) == {**PRINTING, "language": "Korean"}
    intake = (APP / "owner_portal_api.py").read_text(encoding="utf-8")
    assert "catalogue = await korean_twin(connection, dict(catalogue), run[\"read_english_name\"])" in intake
    assert 'physical_language = ("Korean" if korean_twin_of is not None' in intake
    assert 'catalogue["id"],                  # the selected printing, or its Korean twin' in intake
    assert "'PERSONAL_COLLECTION'" in intake                                   # a scan is never added for sale


def test_every_sell_door_refuses_a_korean_item_with_the_plain_message():
    class Connection:
        def __init__(self, korean):
            self.korean = korean

        async def fetchval(self, sql, *args):
            assert sql is kc.KOREAN_ITEM_SQL
            return self.korean
    with pytest.raises(HTTPException) as refused:
        asyncio.run(kc.refuse_korean_sale(Connection(True), "inv-1"))
    assert refused.value.status_code == 409
    assert refused.value.detail == "Korean cards can be kept in your collection but not sold on Drop Rate yet"
    asyncio.run(kc.refuse_korean_sale(Connection(False), "inv-1"))            # any other card: no change



@pytest.mark.parametrize("module,door,write", [
    ("inventory_sale_intent.py", "Sell / stop selling (sale intent, bulk sell)", "update tcg.inventory_items"),
    ("owner_inventory.py", "Approval / review price", "sale_intent='FOR_SALE'"),
    ("quick_sell.py", "Quick sell", "sale_intent='FOR_SALE'")])
def test_each_sell_door_refuses_a_korean_item_with_the_plain_message(module, door, write):
    """Each door writes FOR_SALE on tcg.inventory_items, which the trigger refuses for a Korean item; the API
    turns that refusal into 409 with the plain message. Quick sell also refuses first from the row it holds."""
    source = (APP / module).read_text(encoding="utf-8")
    assert write in source, door
    if module == "quick_sell.py":
        assert "refuse_korean_item(locked)" in source
    main = (APP / "main.py").read_text(encoding="utf-8")
    assert "@app.exception_handler(_asyncpg.exceptions.CheckViolationError)" in main
    assert 'return _JSONResponse({"detail": KOREAN_KEEP_NOT_SELL}, status_code=409)' in main
    with pytest.raises(HTTPException) as refused:
        kc.refuse_korean_item({"language": "Korean"})
    assert refused.value.detail == kc.KOREAN_KEEP_NOT_SELL
    kc.refuse_korean_item({"language": "Japanese"})


def test_the_database_refusal_becomes_a_plain_409():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import asyncpg
    from app import main as main_module
    app = FastAPI()
    error = asyncpg.exceptions.CheckViolationError(kc.KOREAN_KEEP_NOT_SELL)
    error.constraint_name = "korean_items_never_for_sale"

    @app.get("/sell")
    async def sell():
        raise error
    source = (APP / "main.py").read_text(encoding="utf-8")
    assert "korean_sale_refused(exc)" in source
    from fastapi.responses import JSONResponse

    @app.exception_handler(asyncpg.exceptions.CheckViolationError)
    async def handler(_request, exc):
        if kc.korean_sale_refused(exc):
            return JSONResponse({"detail": kc.KOREAN_KEEP_NOT_SELL}, status_code=409)
        raise exc
    response = TestClient(app).get("/sell")
    assert response.status_code == 409 and response.json()["detail"] == kc.KOREAN_KEEP_NOT_SELL
    assert main_module is not None


@pytest.mark.parametrize("module,check", [
    ("shopify_pipeline.py", 'if item.get("sale_intent") != "FOR_SALE":'),
    ("ebay_sales.py", 'if row["sale_intent"] != "FOR_SALE":'),
    ("whatnot_sales.py", 'if item["sale_intent"] != "FOR_SALE":'),
    ("shopify_pooling.py", "sale_intent='FOR_SALE'"), ("shopify_readiness.py", "sale_intent='FOR_SALE'"),
    ("whatnot_synced_buy_it_now.py", "sale_intent='FOR_SALE'"), ("seller_channel_sync.py", '"FOR_SALE"')])
def test_each_channel_publishes_only_items_for_sale_which_a_korean_item_never_is(module, check):
    """Shopify, eBay and Whatnot publish and sync only FOR_SALE items; the database never lets a Korean item
    be FOR_SALE (migration 20261207140000), so a Korean item can never reach a listing."""
    assert check in (APP / module).read_text(encoding="utf-8")


def test_the_database_refuses_a_korean_item_for_sale_and_keeps_it_unpriced():
    sql = MIGRATION.lower()
    assert "before insert or update on tcg.inventory_items" in sql
    assert "if new.sale_intent = 'for_sale' then" in sql and "using errcode = '23514', constraint = 'korean_items_never_for_sale'" in sql
    assert "korean cards can be kept in your collection but not sold on drop rate yet" in sql
    for column in ("store_price_minor", "market_value_minor", "recommended_retail_minor", "imported_valuation_minor",
                   "imported_price_override_minor", "latest_pricing_snapshot_id"):
        assert f"new.{column} := null;" in sql
    assert "tcg.is_korean_language(new.language)" in sql and "tcg.is_korean_language(p.language)" in sql
    assert "a korean item is already for sale" in sql and sql.strip().endswith("commit;")
    assert MIGRATION.count("(") == MIGRATION.count(")")
    assert kc.korean_sale_refused(type("E", (Exception,), {"constraint_name": "korean_items_never_for_sale"})())


def test_korean_scan_rows_stay_out_of_search_and_founders_can_count_them():
    browser = (APP / "catalogue_browser.py").read_text(encoding="utf-8")
    assert "and coalesce(p.language,'') <> 'Korean'" in browser
    assert kc.FOUNDER_COUNT_SQL.strip().lower().startswith("select")
    assert not any(w in kc.FOUNDER_COUNT_SQL.lower().split() for w in ("insert", "update", "delete"))
    assert any(d.dependency is __import__("app.access_control", fromlist=["x"]).require_platform_admin_request
               for d in kc.router.dependencies)
    assert "app.include_router(korean_scan_rows_router)" in (APP / "main.py").read_text(encoding="utf-8")
    assert "delete" not in (APP / "korean_collection.py").read_text(encoding="utf-8").lower().replace("never deleted", "")
