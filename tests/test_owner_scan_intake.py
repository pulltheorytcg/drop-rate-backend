from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "backend" / "app" / "owner_portal_api.py"


def _scan_intake_source() -> str:
    source = SOURCE.read_text()
    start = source.index('@router.post("/recognition-intake"')
    return source[start:]


def test_owner_scan_intake_is_restricted_to_owner_portal() -> None:
    source = _scan_intake_source()

    assert "Depends(require_owner_portal_request)" in source
    assert 'owner_id = UUID(str(access["owner_id"]))' in source
    assert "payload.owner_id" not in source


def test_owner_scan_intake_requires_human_confirmed_or_searched_identity() -> None:
    source = _scan_intake_source()

    assert "tcg.recognition_runs" in source
    assert "tcg.recognition_candidates" in source
    assert "r.owner_id=$2" in source
    assert 'rejected_candidate_blocks_intake(run["candidate_id"], run["hard_rejected"], feedback["outcome"])' in source
    # The rejection check runs after the latest feedback is read and before insert.
    assert source.index("from tcg.recognition_feedback") < source.index("rejected_candidate_blocks_intake(run")
    assert source.index("rejected_candidate_blocks_intake(run") < source.index("insert into tcg.inventory_items(")
    assert "tcg.recognition_feedback" in source
    assert '"CONFIRMED_TOP"' in source
    assert '"CORRECTED_TO_CANDIDATE"' in source
    assert '"CORRECTED_BY_SEARCH"' in source
    assert "Confirm or correct the recognition result before adding it to inventory" in source
    assert 'feedback["selected_catalogue_id"] != payload.selected_catalogue_id' in source


def test_ruled_out_candidate_can_be_added_only_when_the_seller_found_it_by_search() -> None:
    import os
    import sys

    sys.path.insert(0, str(ROOT / "backend"))
    os.environ.setdefault("TCG_DATABASE_URL", "postgresql://test/test")
    from app.owner_portal_api import rejected_candidate_blocks_intake as blocks

    # 2 Dec 2026: Poltchageist was ruled out by the engine, then found by name.
    assert blocks("cand", True, "CORRECTED_BY_SEARCH") is False
    # Picking a ruled-out row as one of the engine's own answers stays refused.
    assert blocks("cand", True, "CONFIRMED_TOP") is True
    assert blocks("cand", True, "CORRECTED_TO_CANDIDATE") is True
    assert blocks("cand", True, None) is True
    # Not ruled out, or not one of the scan's candidates at all: never blocked here.
    assert blocks("cand", False, "CONFIRMED_TOP") is False
    assert blocks(None, None, "CORRECTED_BY_SEARCH") is False


def test_owner_scan_intake_only_confirms_verified_exact_sealed_identity() -> None:
    source = _scan_intake_source()

    assert 'run["decision"] == "EXACT_CANDIDATE"' in source
    assert 'feedback["outcome"] == "CONFIRMED_TOP"' in source
    assert "pr.collectible_type='SEALED'" in source
    assert "pr.identity_status='VERIFIED'" in source
    assert "sd.identity_status='VERIFIED'" in source
    assert "verified_exact_sealed_identity" in source
    assert '"SELLER_CONFIRMED_PENDING_DROP_RATE_VERIFICATION"' in SOURCE.read_text()
    assert "'APPROVED'" not in source.split("insert into tcg.inventory_items(", 1)[1].split("returning *", 1)[0]
    assert "identity_confirmed,status" in source


def test_owner_scan_intake_has_no_founder_only_intake_fields() -> None:
    source = _scan_intake_source()

    for forbidden in (
        "acquisition_cost_minor",
        "acquisition_date",
        "storage_location_id",
        "purchase_lot_id",
        "imported_price_override_minor",
        "notes,",
        "store_price_minor,identity_confirmed",
    ):
        assert forbidden not in source


def test_owner_scan_intake_is_idempotent_and_payload_bound() -> None:
    source = _scan_intake_source()

    assert 'Header(alias="Idempotency-Key"' in source
    assert "payload_hash = _owner_scan_payload_hash(payload)" in source
    assert "i.intake_request_key=$2" in source
    assert 'source_record.get("payload_hash") != payload_hash' in source
    assert "on conflict (intake_request_key) do nothing" in source


def test_owner_scan_intake_keeps_pricing_separate_from_collection_save() -> None:
    source = SOURCE.read_text()

    assert "from .pricing import _recalculate_one" in source
    assert "valuation = await _recalculate_one(connection, owner_id, inventory_id)" not in _scan_intake_source()
    assert '"recommended_retail_minor"' in source
    assert '"store_value_minor"' in source


def test_owner_inventory_exposes_recommended_retail_without_internal_cost() -> None:
    source = SOURCE.read_text()
    route_start = source.index('@router.get("/inventory")')
    route = source[route_start:]
    start = route.index("rows = await connection.fetch(")
    end = route.index("return jsonable_encoder(", start)
    query = route[start:end]

    assert "i.recommended_retail_minor" in query
    assert "acquisition_cost_minor" not in query
    assert "storage_location_id" not in query
