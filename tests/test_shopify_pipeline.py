from pathlib import Path

import pytest

from app.shopify_pipeline import (
    ShopifyProcessingError,
    _build_media_intake_queue,
    _handle,
    _minor,
    _money,
    _parse_order_lines,
    _product_gid_matches,
    _refund_shipping_minor,
    _test_sync_missing,
    _title,
    _variant_gid,
)


ROOT = Path(__file__).parents[1]
PIPELINE = ROOT / "backend" / "app" / "shopify_pipeline.py"
SHOPIFY = ROOT / "backend" / "app" / "shopify.py"
CLIENT = ROOT / "backend" / "app" / "shopify_client.py"
MAIN = ROOT / "backend" / "app" / "main.py"
SHOPIFY_SETTINGS = ROOT / "backend" / "app" / "static" / "shopify-settings.js"
MEDIA_CONDITION = ROOT / "backend" / "app" / "static" / "media-condition.js"
MIGRATION = ROOT / "migrations" / "006_shopify_inventory_links.sql"
PENDING_MIGRATION = ROOT / "database" / "migrations" / "20260924230955_shopify_pending_order_reservations.sql"
FINAL_ORDER_MIGRATION = ROOT / "database" / "migrations" / "20260924232925_remove_pending_finance_order_status.sql"
SHIPPING_REFUND_MIGRATION = ROOT / "database" / "migrations" / "20260924235450_shopify_shipping_refunds.sql"
MEDIA_REGISTRY_MIGRATION = ROOT / "database" / "migrations" / "20260925154423_media_assets_registry.sql"
SHIPPING_PROFILE_MIGRATION = ROOT / "database" / "migrations" / "20260925162748_shopify_shipping_profiles.sql"
FULFILMENT_COST_MIGRATION = ROOT / "database" / "migrations" / "20260925172500_fulfilment_cost_components.sql"
FULFILMENT_ALLOCATION_MIGRATION = ROOT / "database" / "migrations" / "20260925182500_fulfilment_material_allocation.sql"
SHOPIFY_AUTOMATION_MIGRATION = ROOT / "database" / "migrations" / "20260928183039_shopify_automation_publication.sql"


def test_money_helpers_are_penny_exact() -> None:
    assert _money(0) == "0.00"
    assert _money(187) == "1.87"
    assert _money(12345) == "123.45"
    assert _minor("1.87", field="price") == 187
    assert _minor("1.875", field="price") == 188
    with pytest.raises(ShopifyProcessingError, match="Negative"):
        _minor("-0.01", field="price")


def test_shopify_variant_ids_fail_closed() -> None:
    assert _variant_gid("123") == "gid://shopify/ProductVariant/123"
    gid = "gid://shopify/ProductVariant/456"
    assert _variant_gid(gid) == gid
    with pytest.raises(ShopifyProcessingError):
        _variant_gid("")
    with pytest.raises(ShopifyProcessingError):
        _variant_gid("not-a-variant")


def test_product_gid_matching_never_fuzzy_matches() -> None:
    gid = "gid://shopify/Product/123456"
    assert _product_gid_matches(gid, 123456)
    assert _product_gid_matches(gid, "123456")
    assert not _product_gid_matches(gid, "12345")
    assert not _product_gid_matches(gid, None)


def test_test_product_handle_is_inventory_specific_and_deterministic() -> None:
    assert _handle("INV-ABC-001") == "drop-rate-inv-abc-001"
    assert _handle("INV ABC 001") == "drop-rate-inv-abc-001"


def test_test_sync_gate_reports_exact_local_blockers() -> None:
    ready = {
        "status": "APPROVED",
        "identity_confirmed": True,
        "acquisition_cost_minor": 187,
        "product_type": "CARD",
        "grading_company": None,
        "grade": None,
        "condition": "Near Mint",
        "condition_review_status": "VERIFIED_NEAR_MINT",
        "seal_status": None,
        "language": "English",
        "catalogue_language": None,
        "store_price_minor": 499,
        "storage_location_id": "location-id",
        "registered_location_id": "location-id",
        "registered_location_active": True,
    }
    assert _test_sync_missing(ready) == []

    blocked = {
        **ready,
        "status": "DRAFT",
        "identity_confirmed": False,
        "store_price_minor": None,
        "storage_location_id": None,
        "registered_location_id": None,
        "registered_location_active": None,
    }
    assert _test_sync_missing(blocked) == [
        "APPROVED status",
        "identity confirmation",
        "store price",
        "registered storage location",
    ]


def test_comic_operational_gate_never_requires_seal_status() -> None:
    comic = {
        "status": "APPROVED", "sale_intent": "FOR_SALE", "identity_confirmed": True,
        "acquisition_cost_minor": 250, "product_type": "COMIC", "card_number": "1",
        "variant": "Single Issue · Printing 2 · Ryan Stegman Variant",
        "condition": "Mint", "grading_company": None, "grade": None,
        "seal_status": None, "language": "English", "catalogue_language": "English",
        "store_price_minor": 1000, "storage_location_id": "location-id",
        "registered_location_id": "location-id", "registered_location_active": True,
    }
    assert _test_sync_missing(comic) == []
    assert _test_sync_missing({**comic, "variant": ""}) == ["comic printing / cover variant"]
    assert _test_sync_missing({**comic, "condition": None}) == ["comic condition / grade"]


def test_shopify_test_status_exposes_same_gate_blockers_to_dashboard() -> None:
    source = PIPELINE.read_text()
    frontend = SHOPIFY_SETTINGS.read_text()
    assert "missing = _test_sync_missing(" in source
    assert "physical_photo_threshold_minor=settings.media_physical_photo_threshold_minor" in source
    assert source.count("missing = _test_sync_missing(") >= 2
    assert '"readiness": {' in source
    assert '"blockers": blocker_counts' in source
    assert "Eligible inventory" in frontend
    assert "Closest item to ready" in frontend
    assert "Readiness ·" in frontend


def test_single_item_sync_requires_all_local_sellability_gates() -> None:
    source = PIPELINE.read_text()
    assert "if not settings.shopify_test_publish_enabled" in source
    assert "if settings.shopify_publish_enabled" in source
    assert 'item["status"] != "APPROVED"' in source
    assert 'not item["identity_confirmed"]' in source
    assert 'missing.append("acquisition cost")' not in source
    assert 'item["product_type"] == "CARD"' in source
    assert 'missing.append("photo-backed Near Mint verification")' in source
    assert 'missing.append("graded slab verification")' in source
    assert 'missing.append("card language")' in source
    assert 'item["store_price_minor"] is None' in source
    assert 'item["storage_location_id"] is None' in source
    assert 'if not launch["complete"]:' in source
    assert "product_create_input(plan, handle=handle)" in source


def test_shopify_api_failures_return_safe_gateway_response() -> None:
    source = MAIN.read_text()
    assert "except ShopifyApiError as exc:" in source
    assert '"detail": "Shopify operation failed"' in source
    assert '"retryable": exc.retryable' in source
    assert "status_code=502" in source


def test_remote_retry_identity_is_inventory_id_not_title_similarity() -> None:
    source = PIPELINE.read_text()
    completeness = (
        ROOT / "backend" / "app" / "shopify_completeness.py"
    ).read_text()
    assert '"namespace": "drop_rate"' in completeness
    assert '"inventory_id"' in completeness
    assert 'remote_inventory_code != item["inventory_code"]' in source
    assert "deterministic Shopify handle belongs to a different inventory item" in source


def test_order_line_parser_requires_exact_ids_prices_and_gbp() -> None:
    payload = {
        "id": 1001,
        "currency": "GBP",
        "line_items": [{
            "id": 2001,
            "quantity": 1,
            "variant_id": 3001,
            "price": "0.49",
            "total_discount": "0.00",
            "sku": "INV-1",
            "product_id": 4001,
        }],
    }
    order_reference, specs, variants = _parse_order_lines(
        payload,
        event_label="created order",
    )
    assert order_reference == "1001"
    assert variants == ["gid://shopify/ProductVariant/3001"]
    assert specs[0]["line_reference"] == "2001"
    assert specs[0]["unit_price_minor"] == 49

    bad = {**payload, "currency": "USD"}
    with pytest.raises(ShopifyProcessingError, match="Only GBP"):
        _parse_order_lines(bad, event_label="created order")


def test_shipping_refund_parser_is_penny_exact_and_gbp_only() -> None:
    payload = {
        "refund_shipping_lines": [{
            "subtotal_amount_set": {
                "shop_money": {"amount": "4.99", "currency_code": "GBP"}
            }
        }]
    }
    assert _refund_shipping_minor(payload) == 499
    assert _refund_shipping_minor({"refund_shipping_lines": []}) == 0
    assert _refund_shipping_minor({}) == 0

    bad = {
        "refund_shipping_lines": [{
            "subtotal_amount_set": {
                "shop_money": {"amount": "4.99", "currency_code": "USD"}
            }
        }]
    }
    with pytest.raises(
        ShopifyProcessingError,
        match="shipping refund currency",
    ):
        _refund_shipping_minor(bad)


def test_shipping_refund_ledger_type_is_versioned() -> None:
    sql = SHIPPING_REFUND_MIGRATION.read_text().casefold()
    assert "financial_ledger_entries_entry_type_check" in sql
    assert "'shipping_refund'::text" in sql


def test_shopify_refund_reverses_shipping_and_caps_over_refunds() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def _process_refund(")
    refund = source[start:]
    assert "shipping_refund_minor = _refund_shipping_minor(payload)" in refund
    assert "entry_type='SHIPPING_REFUND'" in refund
    assert "'SHIPPING_REFUND',$4" in refund
    assert "SHIPPING_REFUND_EXCEEDS_REVENUE" in refund
    assert "SHIPPING_REFUND_WITHOUT_REVENUE" in refund
    assert "SHIPPING_REFUND_ALLOCATION_EXCEEDED" in refund
    assert "allocate_minor(" in refund
    assert "for update" in refund
    assert "entry_type in ('SALE_REVENUE','SHIPPING_REVENUE')" in refund
    assert "entry_type in ('REFUND','SHIPPING_REFUND')" in refund
    assert "REFUND_EXCEEDS_GROSS_REVENUE" in refund
    assert '"shipping_refund_minor": shipping_refund_minor' in refund


def test_unpaid_shopify_orders_use_reservations_not_finance_order_state() -> None:
    reservation_sql = PENDING_MIGRATION.read_text().casefold()
    final_sql = FINAL_ORDER_MIGRATION.read_text().casefold()
    assert "reserved_order_reference text" in reservation_sql
    assert "reserved_line_reference text" in reservation_sql
    assert "reserved_at timestamptz" in reservation_sql
    assert "shopify_inventory_links_reservation_tuple_check" in reservation_sql
    assert "shopify_inventory_links_reserved_order_idx" in reservation_sql
    assert "where status='pending'" in final_sql
    assert "'paid'::text" in final_sql
    assert "'partially_refunded'::text" in final_sql
    assert "'refunded'::text" in final_sql
    assert "'cancelled'::text" in final_sql
    constraint_start = final_sql.index("add constraint orders_status_check")
    assert "'pending'::text" not in final_sql[constraint_start:]


def test_order_create_reserves_without_creating_financial_records() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def _process_created_order(")
    end = source.index("async def _process_paid_order(", start)
    created = source[start:end]
    assert "set status='RESERVED'" in created
    assert "reserved_order_reference=$2" in created
    assert "shopify_webhook_events" in created
    assert "ORDER_ALREADY_CANCELLED" in created
    assert "insert into tcg.orders" not in created
    assert "financial_ledger_entries" not in created
    assert "order_items(" not in created


def test_paid_order_consumes_matching_reservation_or_falls_back_to_approved() -> None:
    source = PIPELINE.read_text()
    assert 'link["inventory_status"] == "APPROVED"' in source
    assert 'link["inventory_status"] == "RESERVED"' in source
    assert 'link["reserved_order_reference"] == order_reference' in source
    assert "INVENTORY_RESERVED_OTHER_ORDER" in source
    assert 'expected_status = link["inventory_status"]' in source
    assert "reserved_order_reference=null" in source
    assert "reserved_line_reference=null" in source
    assert "reserved_at=null" in source


def test_cancel_releases_reservation_without_writing_unpaid_finance_order() -> None:
    source = PIPELINE.read_text()
    created_start = source.index("async def _process_created_order(")
    paid_start = source.index("async def _process_paid_order(", created_start)
    created = source[created_start:paid_start]
    cancel_start = source.index("async def _process_cancelled_order(")
    refund_start = source.index("async def _process_refund(", cancel_start)
    cancelled = source[cancel_start:refund_start]
    assert "set status='APPROVED'" in cancelled
    assert "where sil.reserved_order_reference=$1" in cancelled
    assert "PENDING_ORDER_RELEASED" in cancelled
    assert "MANAGED_ORDER_CANCELLED_WITHOUT_RESERVATION" in cancelled
    assert "insert into tcg.orders" not in cancelled
    assert "shopify_webhook_events" in created
    assert "ORDER_ALREADY_CANCELLED" in created


def test_out_of_order_shopify_webhooks_resolve_owner_before_order_lookup() -> None:
    source = PIPELINE.read_text()
    scope_start = source.index("async def _resolve_order_scopes(")
    scope_end = source.index("async def _select_order_units(", scope_start)
    scope = source[scope_start:scope_end]
    assert "sync_state in ('PUBLISHED','SOLD','ARCHIVED','ERROR')" in scope

    create_start = source.index("async def _process_created_order(")
    create_end = source.index("async def _process_paid_order(", create_start)
    created = source[create_start:create_end]
    assert created.index("_resolve_order_scopes(") < created.index(
        "select id,status from tcg.orders"
    )
    assert created.index("_set_shopify_actor(") < created.index(
        "select id,status from tcg.orders"
    )
    assert "ORDER_ALREADY_FINALIZED" in created

    paid_start = source.index("async def _process_paid_order(")
    paid_end = source.index("async def _process_cancelled_order(", paid_start)
    paid = source[paid_start:paid_end]
    assert paid.index("_resolve_order_scopes(") < paid.index(
        "select id,status from tcg.orders"
    )
    assert paid.index("_set_shopify_actor(") < paid.index(
        "select id,status from tcg.orders"
    )
    assert "ORDER_ALREADY_RECORDED" in paid


def test_failed_webhook_deliveries_remain_retryable() -> None:
    source = SHOPIFY.read_text()
    assert 'if event["status"] in {"PROCESSED", "IGNORED"}:' in source
    assert "FAILED" not in source[
        source.index('if event["status"] in {"PROCESSED", "IGNORED"}:'):
        source.index('if initial_status == "IGNORED":')
    ]


def test_shopify_test_sync_fails_before_remote_create_when_launch_incomplete() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def publish_inventory_to_shopify(")
    end = source.index('@router.post("/test-sync/{inventory_id}")', start)
    sync = source[start:end]
    completeness_pos = sync.index('if not launch["complete"]:')
    create_pos = sync.index("shopify.create_product(")
    assert completeness_pos < create_pos
    assert "No remote product was created or published." in sync
    assert "resolve_media(" in source
    assert 'channel="SHOPIFY"' in source
    assert "ACTIVE_FAIL_CLOSED" in source
    assert "approval_status='APPROVED'" in source
    assert "rights_status='VERIFIED'" in source
    assert "shopify_publication_context(" in sync


def test_shopify_shipping_profile_registry_is_rls_protected_and_audited() -> None:
    sql = SHIPPING_PROFILE_MIGRATION.read_text().casefold()
    assert "create table tcg.shopify_shipping_profiles" in sql
    assert "enable row level security" in sql
    assert "create policy own_records" in sql
    assert "grant select, insert, update" in sql
    assert "revoke delete" in sql
    assert "weight_value" in sql
    assert "weight_unit" in sql
    assert "shopify_shipping_profiles_audit" in sql
    assert "shipping profile key is immutable once created" in sql
    assert "audit_shopify_shipping_profile_change" in sql
    assert "security definer" in sql
    assert (
        "revoke all on function tcg.audit_shopify_shipping_profile_change() "
        "from public"
    ) in sql


def test_fulfilment_cost_registry_is_owner_scoped_audited_and_penny_exact() -> None:
    sql = FULFILMENT_COST_MIGRATION.read_text().casefold()
    assert "create table tcg.fulfilment_cost_components" in sql
    assert "enable row level security" in sql
    assert "create policy own_records" in sql
    assert "revoke delete" in sql
    assert "native_unit_cost_minor" in sql
    assert "accounting_unit_cost_minor_gbp" in sql
    assert "fulfilment_cost_components_audit" in sql
    assert "fulfilment cost owner is immutable once created" in sql


def test_fulfilment_cost_api_is_versioned_owner_scoped_and_gbp_only() -> None:
    source = PIPELINE.read_text()
    assert (
        '@router.put(\n'
        '    "/shipping-profiles/{profile_id}/cost-components/{component_key}"\n'
        ')' in source
    )
    assert 'component_key not in {"PACKAGING", "TOPLOADER"}' in source
    assert "where id=$1 and owner_id=$2" in source
    assert "Fulfilment cost component changed" in source
    assert "native_currency='GBP'" in source
    assert "accounting_unit_cost_minor_gbp=$6" in source
    assert '"PER_ORDER" if component_key == "PACKAGING" else "PER_ITEM"' in source
    assert "allocation_basis=$7" in source
    allocation_sql = FULFILMENT_ALLOCATION_MIGRATION.read_text()
    assert "allocation_basis in (\'PER_ORDER\', \'PER_ITEM\')" in allocation_sql
    assert "package_length_mm" in source
    assert "empty_package_weight_grams" in source


def test_shopify_sync_requires_shipping_profile_before_remote_create() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def publish_inventory_to_shopify(")
    end = source.index('@router.post("/test-sync/{inventory_id}")', start)
    sync = source[start:end]
    assert 'shipping_rows = context.get("shipping_profiles")' in sync
    assert "shipping_profiles=shipping_profiles" in sync
    assert 'shipping_spec=launch["shippingSpec"]' in sync
    assert 'expected_shipping_spec=launch["shippingSpec"]' in sync
    assert sync.index('if not launch["complete"]:') < sync.index("shopify.create_product(")


def test_shopify_shipping_profile_api_is_versioned_and_owner_scoped() -> None:
    source = PIPELINE.read_text()
    assert '@router.get("/shipping-profiles")' in source
    assert '@router.post("/shipping-profiles", status_code=201)' in source
    assert '@router.patch("/shipping-profiles/{profile_id}")' in source
    assert "where id=$1 and owner_id=$2" in source
    assert "current_version" in source
    assert "RAW_CARD" in source
    assert "GRADED_CARD" in source
    assert "_supported_shipping_profile_key" in source
    assert "SEALED_" in source
    assert "32-character canonical catalogue id" in source


def test_media_registry_is_rls_protected_rights_gated_and_audited() -> None:
    sql = MEDIA_REGISTRY_MIGRATION.read_text().casefold()
    assert "create table tcg.media_assets" in sql
    assert "enable row level security" in sql
    assert "force row level security" in sql
    assert "revoke all on table tcg.media_assets from anon, authenticated" in sql
    assert "create policy readable_assets" in sql
    assert "create policy own_asset_writes" in sql
    assert "grant select,insert,update" in sql
    assert "revoke delete" in sql
    assert "rights_status='verified'" in sql
    assert "approval_status='approved'" in sql
    assert "shopify_file_status='ready'" in sql
    assert "media_assets_audit" in sql
    assert "audit_media_asset_change" in sql
    assert "security definer" in sql
    assert "revoke all on function tcg.audit_media_asset_change() from public" in sql
    assert "'uploaded'" in sql


def test_shopify_sync_assigns_collections_media_and_verifies_remote_state() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def publish_inventory_to_shopify(")
    end = source.index('@router.post("/test-sync/{inventory_id}")', start)
    sync = source[start:end]
    assert "list_collections_by_title()" in sync
    assert "add_product_to_collection(" in sync
    assert "attach_file_to_product(" in sync
    assert "get_product_snapshot(" in sync
    assert "verify_remote_product(" in sync
    assert 'expected_status="DRAFT"' in sync
    assert 'expected_status="ACTIVE"' in sync
    assert "product_published_on_publication(" in sync
    assert "Product was forced back to DRAFT." in sync
    assert "mark_shopify_inventory_published(" in sync
    assert sync.index("verify_remote_product(") < sync.index("mark_shopify_inventory_published(")


def test_media_registry_has_explicit_human_approval_and_shopify_file_sync() -> None:
    source = PIPELINE.read_text()
    assert '@router.post("/media-assets/{asset_id}/approve")' in source
    assert "rights_status='VERIFIED'" in source
    assert "approval_status='APPROVED'" in source
    assert "approved_by_user_id" in source
    assert '@router.post("/media-assets/{asset_id}/sync")' in source
    assert "create_file_from_url(" in source
    assert "get_file(" in source
    assert "Media must be rights-verified and approved before Shopify sync" in source


def test_shopify_sync_uses_complete_product_plan_not_legacy_minimal_payload() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def publish_inventory_to_shopify(")
    end = source.index('@router.post("/test-sync/{inventory_id}")', start)
    sync = source[start:end]
    assert "build_shopify_product_plan" in source
    assert "product_create_input(plan, handle=handle)" in sync
    assert '"vendor": "Drop Rate"' not in sync
    assert '"single-item-test"' not in sync


def test_shopify_dashboard_surfaces_launch_completeness_and_preview() -> None:
    frontend = SHOPIFY_SETTINGS.read_text()
    assert "Preview Shopify page" in frontend
    assert "Launch completeness" in frontend
    assert "Launch ·" in frontend
    assert "approved media registry active — publishing remains fail-closed" in frontend
    assert "previewSelectedShopifyProduct" in frontend
    assert "/api/v1/shopify/product-preview/" in frontend
    assert "productPlan" in frontend
    assert "productCompleteness" in frontend
    assert "Shipping specifications" in frontend
    assert "/api/v1/shopify/shipping-profiles" in frontend
    assert "configureShopifyShippingProfile" in frontend
    assert "configureFulfilmentCosts" in frontend
    assert "shopifyFulfilmentSummary" in frontend
    assert "cost-components" in frontend
    assert "Package dimensions in millimetres" in frontend
    assert "Required profile:" in frontend


def test_shopify_dashboard_disables_sync_until_launch_ready() -> None:
    frontend = SHOPIFY_SETTINGS.read_text()
    start = frontend.index("function refreshShopifyTestButton()")
    end = frontend.index("async function previewSelectedShopifyProduct()", start)
    block = frontend[start:end]
    assert 'option?.dataset?.launchReady === "true"' in block
    assert "|| !launchReady" in block
    assert "previewButton.disabled = !select.value" in block


def test_shopify_product_preview_is_read_only_and_exposes_blockers() -> None:
    source = PIPELINE.read_text()
    start = source.index('@router.get("/product-preview/{inventory_id}")')
    end = source.index('@router.get("/test-sync")', start)
    preview = source[start:end]
    assert "productPlan" in preview
    assert "productCompleteness" in preview
    assert "operationalBlockers" in preview
    assert "launchReady" in preview
    assert "create_product(" not in preview
    assert "publish_product(" not in preview


def test_paid_order_allocation_is_exact_and_fail_closed() -> None:
    source = PIPELINE.read_text()
    selector = source[source.index("async def _select_order_units("):source.index("async def process_shopify_webhook(")]
    assert "where sil.shopify_variant_gid=$1" in selector
    assert "and sil.sync_state='PUBLISHED'" in source
    assert "order by sil.allocation_priority, sil.linked_at, sil.inventory_id" in source
    assert "for update of sil, i" in source
    assert "INSUFFICIENT_LINKED_STOCK" in source
    assert "INVENTORY_RESERVED_OTHER_ORDER" in source
    # Owner decision 29 Nov 2026 (plan 16 A2): a price mismatch is recorded at
    # the price paid and flagged, not refused (behaviour proven in the
    # real-Postgres order journey).
    assert "PRICE_DRIFT" not in selector
    assert "SHOPIFY_ORDER_PRICE_MISMATCH" in source
    assert "SKU_MISMATCH" in source
    assert "PRODUCT_MISMATCH" in source


def test_shopify_order_is_idempotent_at_order_and_line_allocation_layers() -> None:
    source = PIPELINE.read_text()
    sql = MIGRATION.read_text().casefold()
    assert "where source='shopify' and source_reference=$1" in source.casefold()
    assert "ORDER_ALREADY_RECORDED" in source
    assert "order_item_id uuid not null unique" in sql
    assert "unique(shopify_order_id, shopify_line_item_id, allocation_index)" in sql


def test_webhook_delivery_retry_is_payload_hash_safe() -> None:
    source = SHOPIFY.read_text()
    assert "event[\"payload_sha256\"] != payload_sha256" in source
    assert "Webhook ID was reused with a different payload" in source
    assert 'event["status"] in {"PROCESSED", "IGNORED"}' in source
    assert "process_shopify_webhook(" in source
    assert "status='FAILED'" in source


def test_sale_snapshots_cost_and_marks_exact_inventory_sold() -> None:
    source = PIPELINE.read_text()
    assert "cost_basis_minor" in source
    assert "link[\"acquisition_cost_minor\"]" in source
    assert "set status='SOLD'" in source
    assert "where id=$1 and owner_id=$2 and status=$3" in source
    assert "set sync_state='SOLD'" in source
    assert "shopify_order_item_links" in source


def test_sale_ledger_stays_pending_until_shopify_fees_are_known() -> None:
    source = PIPELINE.read_text()
    assert "'SALE_REVENUE'" in source
    assert "'SHIPPING_REVENUE'" in source
    assert "'PENDING'" in source
    assert "platform/payment fees are not yet settled" in source


def test_refund_invalidates_previous_shopify_fee_reconciliation() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def _process_refund(")
    refund = source[start:]
    assert "update tcg.order_item_reconciliations" in refund
    assert "fees_reconciled_at=null" in refund
    assert "fees_source=null" in refund


def test_refund_restock_never_returns_directly_to_approved() -> None:
    source = PIPELINE.read_text()
    assert "PARTIAL_RESTOCK_REFUND" in source
    assert "set status='INSPECTION'" in source
    assert "set sync_state='ARCHIVED'" in source
    assert "set_inventory_quantity(" in source
    assert "quantity=int(remaining_sellable_quantity or 0)" in source
    assert "pool_link.shopify_variant_gid=$1" in source
    assert "pool_item.sale_intent='FOR_SALE'" in source


def test_shopify_link_tables_have_uniqueness_and_forced_rls() -> None:
    sql = MIGRATION.read_text().casefold()
    assert "inventory_id uuid not null unique" in sql
    assert "unique(listing_key, allocation_priority)" in sql
    assert "unique(shopify_order_id, shopify_line_item_id, allocation_index)" in sql
    assert "enable row level security" in sql
    assert "force row level security" in sql
    assert "revoke all on table tcg.shopify_inventory_links from anon, authenticated" in sql
    assert "revoke all on table tcg.shopify_order_item_links from anon, authenticated" in sql
    assert "shopify_order_item_links_owner_idx" in sql


def test_shopify_pipeline_router_is_wired_separately_from_webhook_boundary() -> None:
    source = MAIN.read_text()
    assert "from .shopify_pipeline import router as shopify_pipeline_router" in source
    assert "app.include_router(shopify_pipeline_router, dependencies=[Depends(require_platform_admin_request)])" in source


def test_shopify_client_has_only_explicit_mutation_primitives() -> None:
    source = CLIENT.read_text()
    for method in (
        "create_product",
        "update_variant",
        "activate_inventory",
        "set_inventory_quantity",
        "set_product_status",
        "publish_product",
    ):
        assert f"async def {method}" in source
    assert "inventoryPolicy" in source
    assert '"DENY"' in source


def test_shopify_titles_always_show_structured_card_language() -> None:
    item = {
        "name": "Eiscue ex",
        "language": "Japanese",
        "catalogue_language": None,
        "card_number": "178",
        "variant": "Foil",
        "grading_company": None,
        "grade": None,
        "condition": "Near Mint",
    }
    assert _title(item) == "Eiscue ex 178 Foil – Japanese – Near Mint"


def test_shopify_title_does_not_duplicate_existing_language_tag() -> None:
    item = {
        "name": "Eiscue ex (JP)",
        "language": "Japanese",
        "catalogue_language": None,
        "card_number": "178",
        "variant": "",
        "grading_company": "PSA",
        "grade": "10",
        "condition": None,
    }
    assert _title(item) == "Eiscue ex 178 – Japanese – PSA 10"


def test_founder_media_upload_target_is_fail_closed_and_scope_gated() -> None:
    source = PIPELINE.read_text()
    client = CLIENT.read_text()
    assert 'class MediaUploadTargetRequest(BaseModel):' in source
    assert '@router.get("/media-assets/upload-capability")' in source
    assert '@router.post("/media-assets/upload-target")' in source
    assert '"write_files" not in scopes' in source
    assert '"Cache-Control"] = "no-store"' in source
    assert 'le=20 * 1024 * 1024' in source
    assert 'pattern=r"^image/(jpeg|png|webp)$"' in source
    assert 'async def access_scopes' in client
    assert 'currentAppInstallation' in client
    assert 'async def create_staged_image_upload' in client
    assert 'stagedUploadsCreate' in client
    assert '"resource": "IMAGE"' in client


def test_founder_media_intake_is_visible_and_requires_explicit_rights_confirmation() -> None:
    ui = MEDIA_CONDITION.read_text()
    helper = SHOPIFY_SETTINGS.read_text()
    assert 'id="shopify-media-file"' in ui
    assert 'id="shopify-media-rights"' in ui
    assert 'id="shopify-media-upload-button"' in ui
    assert 'I own or am authorised to use this photograph' in ui
    assert 'button.dataset.scopeReady !== "true"' in helper
    assert 'source_type: "FOUNDER_UPLOAD"' in helper
    assert 'rights_tier: "FIRST_PARTY_CAPTURE"' in helper
    assert 'Founder-owned original photograph; rights explicitly confirmed during upload' in helper
    assert 'new FormData()' in helper
    assert 'form.append("file", file)' in helper
    assert '/api/v1/shopify/media-assets/upload-target' in helper
    assert '/approve' in helper
    assert '/sync' in helper
    assert 'capture_context: captureContext || null' in helper



def _media_queue_card(**overrides):
    row = {
        "id": "00000000-0000-0000-0000-000000000001",
        "catalogue_id": "10000000-0000-0000-0000-000000000001",
        "inventory_code": "INV-RAW-1",
        "product_type": "CARD",
        "game": "Pokemon",
        "name": "Seel",
        "set_name": "Phantasmal Flames",
        "card_number": "021/094",
        "variant": "Normal",
        "language": "English",
        "catalogue_language": None,
        "grading_company": None,
        "grade": None,
        "identity_confirmed": True,
        "condition": "Near Mint",
        "condition_review_status": "NOT_REVIEWED",
        "store_price_minor": 499,
        "market_value_minor": 450,
        "recommended_retail_minor": 499,
    }
    row.update(overrides)
    return row


def test_media_intake_queue_only_contains_policy_required_physical_cards(monkeypatch) -> None:
    # The optional value rule: since the owner rule of 29 Nov 2026 a raw card lists
    # with the stock picture whatever it is worth (tests/test_stock_listing_image.py).
    monkeypatch.setenv("TCG_LISTING_STOCK_IMAGES_ONLY", "false")
    low_value = _media_queue_card()
    high_value = _media_queue_card(
        id="00000000-0000-0000-0000-000000000002",
        inventory_code="INV-HIGH-1",
        store_price_minor=5000,
    )
    graded = _media_queue_card(
        id="00000000-0000-0000-0000-000000000003",
        catalogue_id="10000000-0000-0000-0000-000000000002",
        inventory_code="INV-PSA-1",
        name="Charizard",
        card_number="4/102",
        grading_company="PSA",
        grade="10",
        condition=None,
    )

    result = _build_media_intake_queue(
        [low_value, high_value, graded],
        [],
        physical_photo_threshold_minor=5000,
    )

    assert result["queue_count"] == 2
    assert result["missing_side_count"] == 4
    assert result["physical_items_pending"] == 2
    assert result["raw_items_pending"] == 1
    assert result["graded_items_pending"] == 1
    assert all(item["required_scope"] == "INVENTORY_ITEM" for item in result["items"])
    assert all(item["physical_photos_required"] is True for item in result["items"])
    assert all(item["inventory_id"] != low_value["id"] for item in result["items"])

    high = next(item for item in result["items"] if item["inventory_id"] == high_value["id"])
    slab = next(item for item in result["items"] if item["inventory_id"] == graded["id"])
    assert high["missing_sides"] == ["FRONT", "BACK"]
    assert any("value at or above" in reason for reason in high["policy_reasons"])
    assert slab["capture_context_hint"] == "GRADED_SLAB"
    assert "graded card" in slab["policy_reasons"]


def test_comic_copy_is_in_founder_media_queue_until_approved_photo() -> None:
    comic = _media_queue_card(
        id="00000000-0000-0000-0000-000000000004",
        catalogue_id="10000000-0000-0000-0000-000000000004",
        inventory_code="INV-DEADPOOL-BATMAN-1",
        product_type="COMIC",
        game="Marvel Comics",
        name="Deadpool/Batman #1",
        card_number="1",
        variant="Printing 2",
        store_price_minor=500,
        condition="Near Mint",
    )
    queue = _build_media_intake_queue([comic], [], physical_photo_threshold_minor=5000)
    assert queue["queue_count"] == 1
    assert queue["comic_items_pending"] == 1
    assert queue["raw_items_pending"] == 0
    assert queue["items"][0]["missing_sides"] == ["FRONT"]
    assert "comic printing" in queue["items"][0]["policy_reasons"][0]

    # A generic publisher cover or wrong-copy photo cannot clear this gate.
    generic = [{"scope": "CANONICAL_PRODUCT", "catalogue_id": comic["catalogue_id"],
                "side": "FRONT", "approval_status": "APPROVED", "rights_status": "VERIFIED",
                "rights_tier": "STOREFRONT_ALLOWED", "source_status": "ACTIVE",
                "shopify_file_status": "READY"}]
    assert _build_media_intake_queue([comic], generic)["queue_count"] == 1
    own_photo = [{"scope": "INVENTORY_ITEM", "inventory_id": comic["id"],
                  "side": "FRONT", "capture_context": "RAW_UNSLEEVED",
                  "approval_status": "APPROVED", "rights_status": "VERIFIED",
                  "rights_tier": "FIRST_PARTY_CAPTURE", "source_status": "ACTIVE",
                  "shopify_file_status": "READY"}]
    assert _build_media_intake_queue([comic], own_photo)["queue_count"] == 0


def test_media_intake_queue_does_not_recapture_approved_processing_physical_media() -> None:
    raw = _media_queue_card(store_price_minor=5000)
    assets = [
        {
            "scope": "INVENTORY_ITEM",
            "catalogue_id": raw["catalogue_id"],
            "inventory_id": raw["id"],
            "side": side,
            "approval_status": "APPROVED",
            "rights_status": "VERIFIED",
            "rights_tier": "FIRST_PARTY_CAPTURE",
            "source_status": "ACTIVE",
            "shopify_file_status": "PROCESSING",
            "capture_context": "PENNY_SLEEVE",
        }
        for side in ("FRONT", "BACK")
    ]

    result = _build_media_intake_queue(
        [raw],
        assets,
        physical_photo_threshold_minor=5000,
    )

    assert result["queue_count"] == 0
    assert result["missing_side_count"] == 0


def test_canonical_media_never_satisfies_policy_required_physical_capture(monkeypatch) -> None:
    # The optional value rule: since the owner rule of 29 Nov 2026 a raw card lists
    # with the stock picture whatever it is worth (tests/test_stock_listing_image.py).
    monkeypatch.setenv("TCG_LISTING_STOCK_IMAGES_ONLY", "false")
    raw = _media_queue_card(store_price_minor=5000)
    canonical = [{
        "scope": "CANONICAL_CARD",
        "catalogue_id": raw["catalogue_id"],
        "inventory_id": None,
        "side": "FRONT",
        "approval_status": "APPROVED",
        "rights_status": "VERIFIED",
        "rights_tier": "STOREFRONT_ALLOWED",
        "source_status": "ACTIVE",
        "shopify_file_status": "READY",
    }]

    result = _build_media_intake_queue(
        [raw],
        canonical,
        physical_photo_threshold_minor=5000,
    )

    assert result["queue_count"] == 1
    assert result["items"][0]["inventory_id"] == raw["id"]
    assert result["items"][0]["missing_sides"] == ["FRONT", "BACK"]


def test_failed_first_party_media_reenters_capture_queue() -> None:
    graded = _media_queue_card(
        id="00000000-0000-0000-0000-000000000003",
        catalogue_id="10000000-0000-0000-0000-000000000002",
        inventory_code="INV-PSA-1",
        name="Charizard",
        card_number="4/102",
        grading_company="PSA",
        grade="10",
        condition=None,
    )
    assets = [
        {
            "scope": "INVENTORY_ITEM",
            "catalogue_id": graded["catalogue_id"],
            "inventory_id": graded["id"],
            "side": "FRONT",
            "approval_status": "APPROVED",
            "rights_status": "VERIFIED",
            "rights_tier": "FIRST_PARTY_CAPTURE",
            "source_status": "ACTIVE",
            "shopify_file_status": "READY",
            "capture_context": "GRADED_SLAB",
        },
        {
            "scope": "INVENTORY_ITEM",
            "catalogue_id": graded["catalogue_id"],
            "inventory_id": graded["id"],
            "side": "BACK",
            "approval_status": "APPROVED",
            "rights_status": "VERIFIED",
            "rights_tier": "FIRST_PARTY_CAPTURE",
            "source_status": "ACTIVE",
            "shopify_file_status": "FAILED",
            "capture_context": "GRADED_SLAB",
        },
    ]

    result = _build_media_intake_queue([graded], assets)

    assert result["queue_count"] == 1
    assert result["items"][0]["missing_sides"] == ["BACK"]
    assert result["items"][0]["ready_sides"] == ["FRONT"]

def test_sealed_wrong_capture_context_does_not_clear_queue() -> None:
    sealed = _media_queue_card(
        id="00000000-0000-0000-0000-000000000019",
        catalogue_id="10000000-0000-0000-0000-000000000019",
        inventory_code="INV-SEALED-19",
        product_type="COLLECTION",
        game="One Piece",
        name="Premium Card Collection -6 assort vol.1-",
        card_number=None,
        language=None,
        catalogue_language=None,
    )
    wrong = [{
        "scope": "INVENTORY_ITEM",
        "catalogue_id": None,
        "inventory_id": sealed["id"],
        "side": "FRONT",
        "approval_status": "APPROVED",
        "rights_status": "VERIFIED",
        "rights_tier": "FIRST_PARTY_CAPTURE",
        "source_status": "ACTIVE",
        "shopify_file_status": "READY",
        "capture_context": "RAW_UNSLEEVED",
    }]

    result = _build_media_intake_queue([sealed], wrong)
    assert result["queue_count"] == 1
    assert result["items"][0]["missing_sides"] == ["FRONT"]

    correct = [{**wrong[0], "capture_context": "SEALED_PRODUCT"}]
    ready = _build_media_intake_queue([sealed], correct)
    assert ready["queue_count"] == 0


def test_media_intake_endpoint_includes_sealed_collection_and_founder_comics() -> None:
    source = PIPELINE.read_text()
    start = source.index('@router.get("/media-assets/intake-queue")')
    end = source.index('@router.get("/media-assets")', start)
    block = source[start:end]

    assert "p.product_type in ('CARD','SEALED','COLLECTION','COMIC')" in block
    assert "p.product_type='CARD'" not in block


def test_founder_media_ui_uses_dedicated_physical_capture_queue() -> None:
    helper = SHOPIFY_SETTINGS.read_text()
    ui = MEDIA_CONDITION.read_text()
    source = PIPELINE.read_text()

    assert '@router.get("/media-assets/intake-queue")' in source
    assert 'id="shopify-media-candidate"' in ui
    assert 'apiRequest("/api/v1/shopify/media-assets/intake-queue")' in ui
    assert 'byId("shopify-media-candidate")?.selectedOptions?.[0]' in helper
    assert 'dataset.mediaScope' in helper
    assert 'dataset.inventoryId' in helper
    assert 'shared canonical raw-card image' not in helper
    assert 'id="shopify-media-context"' in ui
    assert "PENNY_SLEEVE" in ui
    assert "TOP_LOADER" in ui
    assert "GRADED_SLAB" in ui

def test_shopify_price_sync_is_bounded_price_only_and_fail_closed() -> None:
    source = PIPELINE.read_text()
    start = source.index('@router.post("/price-sync")')
    end = source.index("async def publish_inventory_to_shopify(", start)
    block = source[start:end]

    assert "limit < 1 or limit > 100" in block
    assert "sil.sync_state in ('DRAFT','PUBLISHED')" in block
    assert "i.status='APPROVED'" in block
    assert "i.store_price_minor <> sil.synced_price_minor" in block
    assert "client.update_variant_price(" in block
    assert "Phase 2: Shopify I/O with no DB transaction open." in block
    assert "for update of sil,i" in block
    assert '"RETRY_REQUIRED"' in block
    assert "set synced_price_minor=$1" in block
    assert "publish_product" not in block
    assert "set_inventory_quantity" not in block
    assert "activate_inventory" not in block


def test_batch_founder_media_is_rights_gated_sequential_and_never_publishes() -> None:
    helper = SHOPIFY_SETTINGS.read_text()
    ui = MEDIA_CONDITION.read_text()
    start = helper.index("async function uploadFounderMediaBatch()")
    end = helper.index("async function syncFounderMedia(", start)
    block = helper[start:end]

    assert 'id="shopify-media-batch-files"' in ui
    assert 'type="file" multiple' in ui
    assert 'id="shopify-media-batch-rights"' in ui
    assert 'id="shopify-media-batch-context"' in ui
    assert "These are founder-owned original photographs" in ui
    assert "parseBatchMediaFilename" in helper
    assert "validateBatchMediaFiles" in helper
    assert "Duplicate card side in this batch" in helper
    assert "Inventory ID is not present in the current media capture queue" in helper
    assert "button.dataset.scopeReady" in helper
    assert "for (let index = 0; index < validation.work.length; index += 1)" in block
    assert "await uploadFounderMediaWork({...item, captureContext: item.captureContext})" in block
    assert "Promise.all" not in block
    assert "publish" not in block.casefold()
    assert "test-sync" not in block


def test_batch_media_maps_exact_inventory_id_and_never_shared_canonical_copy() -> None:
    helper = SHOPIFY_SETTINGS.read_text()
    assert "option.dataset.inventoryCodes" in helper
    assert "item.inventory_codes || [item.inventory_code || \"\"]" in helper
    assert ".split(\",\")" in helper
    assert "codes.forEach((code) => mapping.set(code, option))" in helper
    assert 'scope: option.dataset.mediaScope || "INVENTORY_ITEM"' in helper


def test_media_create_fails_closed_on_duplicate_live_side() -> None:
    source = PIPELINE.read_text()
    assert "An active media asset already exists for this physical item side" in source
    assert "An active media asset already exists for this exact canonical card side" in source
    assert "approval_status <> 'REJECTED'" in source
    assert "shopify_file_status <> 'FAILED'" in source


def test_media_live_side_uniqueness_is_database_enforced() -> None:
    migration = (
        ROOT
        / "database"
        / "migrations"
        / "20260926002000_media_live_side_uniqueness.sql"
    ).read_text()
    assert "media_assets_canonical_live_side_uidx" in migration
    assert "media_assets_inventory_live_side_uidx" in migration
    assert "create unique index" in migration.casefold()
    assert "approval_status <> 'REJECTED'" in migration
    assert "shopify_file_status <> 'FAILED'" in migration


def test_media_sync_hard_blocks_non_storefront_rights_tiers() -> None:
    source = PIPELINE.read_text()
    start = source.index('@router.post("/media-assets/{asset_id}/sync")')
    end = source.index('@router.get("/product-preview/{inventory_id}")', start)
    block = source[start:end]

    assert "STOREFRONT_ALLOWED" in block
    assert "FIRST_PARTY_CAPTURE" in block
    assert "This media rights tier may never be sent to Shopify" in block
    assert "Inactive, dead or revoked media cannot be sent to Shopify" in block
    assert "MARKETPLACE_NATIVE_ONLY" not in block
    assert "INTERNAL_REFERENCE_ONLY" not in block


def test_media_source_status_and_revocation_are_optimistic_and_auditable() -> None:
    source = PIPELINE.read_text()
    assert '@router.post("/media-assets/{asset_id}/source-status")' in source
    assert '@router.post("/media-assets/{asset_id}/revoke")' in source
    assert "and version=$3" in source
    assert "source_status <> 'REVOKED'" in source
    assert "Revoked media cannot be reactivated" in source
    assert "revoked_by_user_id" in source
    assert "revocation_reason" in source


def test_media_rights_migration_tracks_exact_identity_and_source_health() -> None:
    migration = (
        ROOT
        / "database"
        / "migrations"
        / "20260927160758_media_rights_resolver.sql"
    ).read_text()
    lowered = migration.casefold()
    assert "rights_tier" in migration
    assert "storefront_allowed" in lowered
    assert "marketplace_native_only" in lowered
    assert "internal_reference_only" in lowered
    assert "first_party_capture" in lowered
    assert "media_language" in lowered
    assert "media_variant" in lowered
    assert "permission_evidence_url" in lowered
    assert "source_status" in lowered
    assert "source_checked_at" in lowered
    assert "revoked_at" in lowered
    assert "media_assets_storefront_resolver_idx" in lowered


def test_shopify_order_can_span_multiple_inventory_owners() -> None:
    source = PIPELINE.read_text()
    assert "async def _resolve_order_scopes(" in source
    assert "len(bootstrap) != 1" not in source
    assert "Shopify order does not resolve to exactly one Drop Rate owner scope" not in source
    selector = source[source.index("async def _select_order_units("):source.index("async def process_shopify_webhook(")]
    assert "where sil.shopify_variant_gid=$1" in selector
    assert '"owner_id": link["owner_id"]' in selector
    assert '"created_by_user_id": link["created_by_user_id"]' in selector


def test_multi_owner_sale_snapshots_owner_per_physical_allocation() -> None:
    source = PIPELINE.read_text()
    paid = source[source.index("async def _process_paid_order("):source.index("async def _process_cancelled_order(")]
    assert 'owner_id = unit["owner_id"]' in paid
    assert 'user_id = unit["created_by_user_id"]' in paid
    assert "order_item_id, order_id, link[\"inventory_id\"], owner_id" in paid
    assert "link[\"inventory_id\"], owner_id, expected_status" in paid
    assert "order_item_id, owner_id, user_id, order_reference" in paid


def test_multi_owner_pending_order_reserves_and_releases_exact_owner_inventory() -> None:
    source = PIPELINE.read_text()
    created = source[source.index("async def _process_created_order("):source.index("async def _process_paid_order(")]
    cancelled = source[source.index("async def _process_cancelled_order("):source.index("async def _process_refund(")]
    assert 'link["inventory_id"], unit["owner_id"]' in created
    assert "RESERVATION_OWNER_MISMATCH" not in cancelled
    assert 'owner_id = reservation["owner_id"]' in cancelled
    assert 'reservation["inventory_id"], owner_id' in cancelled


def test_multi_owner_refund_reverses_original_order_item_owner() -> None:
    source = PIPELINE.read_text()
    refund = source[source.index("async def _process_refund("):]
    assert 'allocation["owner_id"], allocation["order_id"], allocation["order_item_id"]' in refund
    assert 'allocation["inventory_id"], allocation["owner_id"]' in refund
    assert "group by oi.id,oi.owner_id" in refund
    assert 'row["owner_id"], order["id"], row["order_item_id"]' in refund


def test_shopify_multi_owner_processing_requires_admin_system_actor() -> None:
    source = PIPELINE.read_text()
    helper = source[source.index("async def _set_shopify_actor("):source.index("async def _resolve_order_scopes(")]
    assert "set_config('tcg.user_id',$1,true)" in helper
    assert "select tcg.is_platform_admin()" in helper
    assert "SHOPIFY_ACTOR_NOT_ADMIN" in helper


def test_repeated_refunds_walk_remaining_physical_allocations_without_owner_drift() -> None:
    source = PIPELINE.read_text()
    refund = source[source.index("async def _process_refund("):]
    assert "as refunded_minor" in refund
    assert 'int(allocation["refunded_minor"] or 0) < int(allocation["net_sale_minor"])' in refund
    assert "REFUND_EXCEEDS_ITEM_REVENUE" in refund
    assert "remaining_refundable_minor" in refund


def test_media_intake_queue_includes_sealed_front_packaging_photo() -> None:
    sealed = _media_queue_card(
        id="00000000-0000-0000-0000-000000000009",
        catalogue_id="10000000-0000-0000-0000-000000000009",
        inventory_code="INV-SEALED-1",
        product_type="COLLECTION",
        game="One Piece",
        name="Premium Card Collection -6 assort vol.1-",
        card_number=None,
        language=None,
        catalogue_language=None,
        store_price_minor=14_823,
        market_value_minor=14_823,
    )

    result = _build_media_intake_queue([sealed], [])

    assert result["queue_count"] == 1
    assert result["missing_side_count"] == 1
    assert result["sealed_items_pending"] == 1
    assert result["raw_items_pending"] == 0
    assert result["graded_items_pending"] == 0
    item = result["items"][0]
    assert item["is_sealed"] is True
    assert item["required_sides"] == ["FRONT"]
    assert item["missing_sides"] == ["FRONT"]
    assert item["capture_context_hint"] == "SEALED_PRODUCT"
    assert item["capture_context_options"] == ["SEALED_PRODUCT"]


def test_sealed_processing_front_photo_clears_media_capture_queue() -> None:
    sealed = _media_queue_card(
        id="00000000-0000-0000-0000-000000000009",
        catalogue_id="10000000-0000-0000-0000-000000000009",
        inventory_code="INV-SEALED-1",
        product_type="COLLECTION",
        game="One Piece",
        name="One Piece Tin Pack Set Vol. 2 -Portgas.D.Ace-",
        card_number=None,
        language=None,
        catalogue_language=None,
    )
    assets = [{
        "scope": "INVENTORY_ITEM",
        "catalogue_id": None,
        "inventory_id": sealed["id"],
        "side": "FRONT",
        "approval_status": "APPROVED",
        "rights_status": "VERIFIED",
        "rights_tier": "FIRST_PARTY_CAPTURE",
        "source_status": "ACTIVE",
        "shopify_file_status": "PROCESSING",
        "capture_context": "SEALED_PRODUCT",
    }]

    result = _build_media_intake_queue([sealed], assets)
    assert result["queue_count"] == 0
    assert result["missing_side_count"] == 0


def test_sealed_media_creation_is_capture_context_gated() -> None:
    source = PIPELINE.read_text()

    assert "SEALED_PRODUCT" in source
    assert 'product_type in {"SEALED", "COLLECTION"}' in source
    assert 'detail="Sealed products must be photographed as SEALED_PRODUCT"' in source
    assert 'detail="SEALED_PRODUCT capture context is only for sealed/collection inventory"' in source
    assert 'scope = "CANONICAL_CARD" if product_type == "CARD" else "CANONICAL_PRODUCT"' in source


def test_shopify_return_reconciles_aggregate_pooled_quantity() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def _process_refund(")
    refund = source[start:]
    assert "remaining_sellable_quantity = await connection.fetchval" in refund
    assert "pool_link.shopify_variant_gid=$1" in refund
    assert "pool_link.sync_state='PUBLISHED'" in refund
    assert "pool_link.reserved_order_reference is null" in refund
    assert "pool_link.reserved_line_reference is null" in refund
    assert "pool_item.status='APPROVED'" in refund
    assert "pool_item.sale_intent='FOR_SALE'" in refund
    assert "quantity=int(remaining_sellable_quantity or 0)" in refund
    assert "refund-restock-" in refund


def test_shopify_withdraw_preserves_remaining_pool_quantity() -> None:
    source = PIPELINE.read_text()
    start = source.index("async def withdraw_shopify_for_inventory(")
    end = source.index("def _minor(", start)
    withdraw = source[start:end]
    assert "tcg.shopify_personal_withdrawal_target" in withdraw
    assert "user_connection(pool, actor_user_id, request_id)" in withdraw
    assert "quantity=target_quantity" in withdraw
    assert 'target_status = target["status"]' in withdraw
    assert "quantity=0" not in withdraw


def test_legacy_price_sync_excludes_pooled_offer_variants() -> None:
    source = PIPELINE.read_text()
    start = source.index('@router.post("/price-sync")')
    end = source.index('@router.post("/test-sync/', start)
    price_sync = source[start:end]
    assert "sil.listing_key not like 'shopify-pool:%'" in price_sync
    assert "offer-level price sync" in price_sync
