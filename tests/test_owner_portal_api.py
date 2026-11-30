from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "backend" / "app" / "owner_portal_api.py"
MAIN = ROOT / "backend" / "app" / "main.py"


def test_owner_safe_router_is_registered_separately() -> None:
    main = MAIN.read_text()

    assert "from .owner_portal_api import router as owner_portal_api_router" in main
    assert "app.include_router(owner_portal_api_router)" in main


def test_owner_safe_routes_require_owner_portal_role() -> None:
    source = SOURCE.read_text()

    assert 'router = APIRouter(prefix="/api/v1/owner"' in source
    assert source.count("Depends(require_owner_portal_request)") >= 2
    assert '@router.get("/overview")' in source
    assert '@router.get("/inventory")' in source


def test_owner_inventory_is_defence_in_depth_scoped_to_authenticated_owner() -> None:
    source = SOURCE.read_text()

    assert 'owner_id = access["owner_id"]' in source
    assert 'filters = ["i.owner_id=$1"]' in source
    assert "where owner_id=$1" in source


def test_owner_inventory_response_is_an_explicit_safe_allowlist() -> None:
    source = SOURCE.read_text()
    route_start = source.index('@router.get("/inventory")')
    route = source[route_start:]
    start = route.index("rows = await connection.fetch(")
    end = route.index("return jsonable_encoder(", start)
    query = route[start:end]

    allowed = (
        "i.inventory_code",
        "p.product_type",
        "p.game",
        "p.name",
        "p.set_name",
        "p.card_number",
        "p.variant",
        "p.rarity",
        "i.language",
        "p.language",
        "i.condition",
        "i.grading_company",
        "i.grade",
        "i.status",
        "i.market_value_minor",
        "i.store_price_minor",
        "i.recommended_retail_minor",
        "i.pricing_updated_at",
        "i.created_at",
        "i.updated_at",
        "i.id",
        "i.catalogue_id",
        "i.version",
        "i.sale_intent",
    )
    for field in allowed:
        assert field in query

    assert "as image_url" in query
    assert "case when {PUBLISHED_SQL} then 'PUBLISHED' end as shopify_state" in query
    assert "m.scope='INVENTORY_ITEM'" in query
    assert "m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')" in query
    assert "m.approval_status='APPROVED'" in query
    assert "m.rights_status='VERIFIED'" in query
    assert "m.rights_tier='STOREFRONT_ALLOWED'" in query
    assert "m.source_status='ACTIVE'" in query
    assert "m.revoked_at is null" in query

    forbidden = (
        "acquisition_cost_minor",
        "acquisition_date",
        "storage_location_id",
        "storage_location_code",
        "storage_location_label",
        "purchase_lot_id",
        "purchase_lot_code",
        "i.notes",
        "shopify_product_id",
        "ebay_listing_id",
        "ebay_offer_id",
        "last_error_code",
        "identity_confirmed",
    )
    assert "(nullif(btrim(i.certificate_number),'') is not null) as has_certificate" in query
    assert query.count("certificate_number") == 1, "Only a presence flag, never the certificate value"
    for field in forbidden:
        assert field not in query


def test_owner_overview_contains_no_company_wide_finance_or_admin_data() -> None:
    source = SOURCE.read_text()
    start = source.index('@router.get("/overview")')
    end = source.index('@router.get("/insights")', start)
    overview = source[start:end]

    assert "where owner_id=$1" in overview
    assert "total_inventory_count" in overview
    assert "active_market_value_minor" in overview
    assert "active_store_price_minor" in overview
    assert "active_store_value_minor" in overview

    for forbidden in (
        "financial_ledger_entries",
        "platform_fee",
        "payment_fee",
        "commission_bps",
        "stripe_account_id",
        "shopify",
        "ebay",
        "storage_location",
        "audit_events",
    ):
        assert forbidden not in overview.lower()


def test_invalid_owner_inventory_status_fails_closed() -> None:
    source = SOURCE.read_text()

    assert "if status_value not in VISIBLE_STATUSES" in source
    assert 'filters.append("false")' in source


def test_owner_inventory_and_channels_bind_pagination_parameters() -> None:
    source = SOURCE.read_text()

    inventory_start = source.index('@router.get("/inventory")')
    inventory_end = source.index('@router.post("/recognition-intake"', inventory_start)
    channels_start = source.index('@router.get("/channels")')
    channels_end = source.index('@router.get("/catalogue-search")', channels_start)
    inventory = source[inventory_start:inventory_end]
    channels = source[channels_start:channels_end]

    assert "page_params = [*params, limit, offset]" in channels
    assert 'limit ${len(page_params)-1} offset ${len(page_params)}' in channels
    assert 'page_params = params if group_copies or value_page is not None else [*params, limit, offset]' in inventory
    assert 'limit ${len(params)+1} offset ${len(params)+2}' in inventory
    assert 'inventory_group_page(' in inventory
    assert 'inventory_value_page(' in inventory
    assert 'where += f" and i.id=any(${len(params)}::uuid[])"' in inventory



def test_owner_inventory_can_render_governed_sealed_product_media() -> None:
    source = SOURCE.read_text()
    route_start = source.index('@router.get("/inventory")')
    route = source[route_start:]
    start = route.index("rows = await connection.fetch(")
    end = route.index("return jsonable_encoder(", start)
    query = route[start:end]

    assert "m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')" in query
    assert "m.approval_status='APPROVED'" in query
    assert "m.rights_status='VERIFIED'" in query
    assert "m.rights_tier='STOREFRONT_ALLOWED'" in query


def test_owner_inventory_prefers_governed_first_party_inventory_media() -> None:
    source = SOURCE.read_text()
    route_start = source.index('@router.get("/inventory")')
    route = source[route_start:]
    start = route.index("rows = await connection.fetch(")
    end = route.index("return jsonable_encoder(", start)
    query = route[start:end]

    assert "(m.scope='INVENTORY_ITEM' and m.rights_tier='FIRST_PARTY_CAPTURE')" in query
    assert "m.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')" in query
    assert "and m.rights_tier='STOREFRONT_ALLOWED'" in query
    assert "(m.inventory_id=i.id) desc" in query


def test_overview_stock_type_breakdown_is_owner_scoped_and_honest_about_sealed_stock() -> None:
    source = SOURCE.read_text()
    block = source[source.index('@router.get("/overview")'):source.index('@router.get("/insights")')]
    assert "total_inventory_count" in block
    assert "total_card_count" in block and "total_sealed_count" in block
    assert "p.product_type='CARD'" in block
    assert "p.product_type in ('SEALED','COLLECTION')" in block
    assert "join tcg.catalogue_products p on p.id=i.catalogue_id" in block
    assert "where owner_id=$1" in block
    assert "shared_owner_portfolio(connection, owner_id, user.user_id)" in block
    assert "summary.update(recommended_totals(shared))" in block
    assert "active_market_value_minor=refs" in block
    # Never infer missing prices from another owner, acquisition costs or asking prices.
    for forbidden in ("acquisition_cost_minor", "owner_id in", "price_override", "truncate", "delete from"):
        assert forbidden not in block.lower()
