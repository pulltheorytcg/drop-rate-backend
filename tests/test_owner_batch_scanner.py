from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RECOGNITION = ROOT / "backend" / "app" / "recognition.py"
OWNER_API = ROOT / "backend" / "app" / "owner_portal_api.py"
MIGRATION = ROOT / "database" / "migrations" / "20260928201429_owner_batch_scanner.sql"


def test_search_correction_is_a_first_class_audited_feedback_outcome() -> None:
    api = RECOGNITION.read_text()
    sql = MIGRATION.read_text()

    assert '"CORRECTED_BY_SEARCH"' in api
    assert "'CORRECTED_BY_SEARCH'" in sql
    assert "Search correction must select a recognised catalogue card" in api
    assert "Search correction must select a recognised catalogue card" in sql
    assert "selected_catalogue_id is not null" in sql


def test_search_correction_does_not_need_to_be_an_ai_candidate() -> None:
    api = RECOGNITION.read_text()

    search_start = api.index('if payload.outcome == "CORRECTED_BY_SEARCH":\n                searchable_card')
    search_block = api[search_start : search_start + 1500]
    assert "tcg.catalogue_products" in search_block
    assert "tcg.recognition_candidates" not in search_block

    candidate_start = api.index('if payload.outcome == "CORRECTED_TO_CANDIDATE"')
    candidate_block = api[candidate_start : candidate_start + 1200]
    assert "tcg.recognition_candidates" in candidate_block


def test_candidate_reference_value_is_global_safe_projection_not_owner_inventory_lookup() -> None:
    api = RECOGNITION.read_text()
    sql = MIGRATION.read_text()

    run_payload = api[api.index("async def _run_payload") : api.index('@router.get("/status")')]
    assert "tcg.catalogue_reference_value_v2(" in run_payload and "tcg.reference_market_prices" in run_payload
    assert "where i.owner_id=$2" not in run_payload
    assert "REFERENCE_SNAPSHOT" in run_payload

    assert "security definer" in sql
    assert "set search_path=pg_catalog" in sql
    assert "grant execute on function tcg.recognition_catalogue_reference_value(uuid,text) to tcg_api" in sql
    assert "from public,anon,authenticated,service_role" in sql


def test_owner_catalogue_search_returns_only_safe_card_identity_and_approved_media() -> None:
    source = OWNER_API.read_text()
    start = source.index('@router.get("/catalogue-search")')
    end = source.index('@router.get("/inventory")', start)
    block = source[start:end]

    assert "Depends(require_owner_portal_request)" in block
    assert "p.product_type='CARD'" in block
    assert "p.card_number" in block
    assert "p.name" in block
    assert "p.set_name" in block
    assert "tcg.catalogue_reference_value_v2" in block
    assert "m.approval_status='APPROVED'" in block
    assert "m.rights_status='VERIFIED'" in block
    assert "m.rights_tier='STOREFRONT_ALLOWED'" in block
    assert "m.source_status='ACTIVE'" in block
    assert "m.revoked_at is null" in block

    for forbidden in (
        "acquisition_cost_minor",
        "storage_location_id",
        "purchase_lot_id",
        "notes",
        "created_by_user_id",
    ):
        assert forbidden not in block


def test_owner_intake_accepts_audited_search_correction_but_not_unconfirmed_catalogue_choice() -> None:
    source = OWNER_API.read_text()
    start = source.index('@router.post("/recognition-intake"')
    block = source[start:]

    assert '"CORRECTED_BY_SEARCH"' in block
    assert "Confirm or correct the recognition result before adding it to inventory" in block
    assert '"confirmation_source": feedback["outcome"]' in block
    assert 'feedback["selected_catalogue_id"] != payload.selected_catalogue_id' in block
    assert "verified_exact_sealed_identity" in block
    assert "$11,'DRAFT',$12,$13::jsonb,'PERSONAL_COLLECTION'" in block


def test_verified_learning_can_include_search_corrections_only_after_materialisation() -> None:
    sql = MIGRATION.read_text()

    assert "recognition_learning_examples_label_outcome_check" in sql
    assert "'CORRECTED_BY_SEARCH'" in sql
    assert "create or replace function tcg.recognition_learning_hint_rows" in sql
    assert "create or replace function tcg.recognition_learning_visual_rows" in sql
    assert "e.dataset_split='TRAIN'" in sql


def test_batch_correction_can_search_governed_reference_library() -> None:
    api = OWNER_API.read_text()
    start = api.index('@router.get("/catalogue-search")')
    end = api.index('@router.get("/inventory")', start)
    block = api[start:end]

    assert "include_reference: bool" in block
    assert "run_id: UUID | None" in block
    assert "tcg.reference_cards" in block
    assert "tcg.reference_sets" in block
    assert "s.release_date is null or s.release_date<=current_date" in block
    assert "r.owner_id" not in block  # alias is run, scoped explicitly by owner_id parameter
    assert "where id=$1 and owner_id=$2" in block
    assert '"requires_materialization"' in block


def test_reference_selection_is_human_gated_and_feedback_audited() -> None:
    api = RECOGNITION.read_text()
    start = api.index('@router.post("/runs/{run_id}/references/select")')
    end = api.index('@router.post("/runs/{run_id}/candidates/{candidate_id}/materialize")', start)
    block = api[start:end]

    assert "tcg.select_recognition_reference" in block
    assert 'where id=$1 and owner_id=$2' in block
    assert "TERMINAL_STATUSES" in block
    assert '"identity_status"' in block

    feedback_start = api.index('@router.post("/runs/{run_id}/feedback")')
    feedback_end = api.index('@router.post("/runs/{run_id}/references/select")', feedback_start)
    feedback = api[feedback_start:feedback_end]
    assert 'if payload.outcome == "CORRECTED_BY_SEARCH":' in feedback
    assert 'feedback_statuses.add("FAILED")' in feedback


def test_reference_correction_ui_materializes_before_feedback() -> None:
    source = (ROOT / "backend" / "app" / "static" / "owner-recognition.js").read_text()

    assert 'params.set("include_reference", "true")' in source
    assert 'params.set("run_id", correctionItem.runId)' in source
    assert "row.requires_materialization ? \"Add + choose\" : \"Choose\"" in source
    assert '/references/select' in source
    assert "Seller corrected batch scan using governed reference library" in source


def test_reference_search_reserves_space_and_backfills_catalogue_results() -> None:
    api = OWNER_API.read_text()
    start = api.index('@router.get("/catalogue-search")')
    end = api.index('@router.get("/inventory")', start)
    block = api[start:end]

    assert "reference_budget = min(max(5, limit // 2), limit)" in block
    assert "canonical_budget = max(0, limit - reference_budget)" in block
    assert "canonical_items[:canonical_budget]" in block
    assert "canonical_items[canonical_budget:]" in block


def test_exact_reference_number_outranks_detected_game_and_results_have_game_label() -> None:
    api = OWNER_API.read_text()
    start = api.index('@router.get("/catalogue-search")')
    end = api.index('@router.get("/inventory")', start)
    block = api[start:end]
    reference_query = block[block.index("from tcg.reference_cards c"):]

    exact_rank = reference_query.index("when $2<>'' and c.number_key=$2 then 0")
    system_rank = reference_query.index("case when c.system_code=$3")
    language_rank = reference_query.index("case when c.language=$4")
    assert exact_rank < system_rank < language_rank
    assert "reference_number_key = collector_key(query)" in block
    assert "($2<>'' and c.number_key=$2)" in reference_query
    assert "c.system_code=$3" in reference_query
    assert "with matching_cards as materialized" in block
    assert "from matching_cards c" in block
    assert "s.name ilike" not in reference_query
    assert 'GAME_BY_SYSTEM.get(item["system_code"], item["system_code"])' in block


def test_cross_game_exact_reference_correction_has_global_number_index() -> None:
    migration = (
        ROOT
        / "database"
        / "migrations"
        / "20261001145500_reference_cards_global_number_key_index.sql"
    ).read_text().lower()

    assert "create index if not exists reference_cards_number_key_global_idx" in migration
    assert "on tcg.reference_cards(number_key)" in migration
    assert "unique index" not in migration


def test_batch_camera_requires_present_stable_item_and_waits_for_removal() -> None:
    source = (ROOT / "backend" / "app" / "static" / "owner-recognition.js").read_text()

    assert "function ownerBatchFrameAnalysis(video)" in source
    assert "if (!analysis.present)" in source
    assert 'ownerBatchSetCameraState("Place a card or sealed product inside the guide")' in source
    assert "batch.awaitingRemoval = true" in source
    assert 'ownerBatchSetCameraState("Item scanned · remove it before showing the next one")' in source
    assert "batch.absenceFrames >= 3" in source


def test_batch_recognised_results_use_reference_thumbnail_when_available() -> None:
    source = (ROOT / "backend" / "app" / "static" / "owner-recognition.js").read_text()

    assert "function ownerBatchPopulateThumb(image, item)" in source
    assert "if (selected?.image_url)" in source
    assert "ownerScanLoadCandidateImage(image, item.runId, selected.id)" in source
    assert "ownerBatchPopulateThumb(image, item)" in source


def test_one_printing_is_shown_once_in_card_search() -> None:
    # 6 Dec 2026: "OP12-118" showed the same printing up to three times, each with the same picture:
    # a catalogue row made from a library printing (variant = printing id) and the library row itself,
    # and the same printing from two library providers.
    import sys
    sys.path.insert(0, str(ROOT / "backend"))
    from app.owner_portal_api import search_printing_key

    catalogue = search_printing_key("English", "OP12-118", "OP12-118_p1")
    assert catalogue == search_printing_key("english", "op12-118", "op12-118_P1")
    assert catalogue != search_printing_key("Japanese", "OP12-118", "OP12-118_p1")  # another language stays
    assert catalogue != search_printing_key("English", "OP12-118", "OP12-118_p2")  # another printing stays

    api = OWNER_API.read_text()
    block = api[api.index('@router.get("/catalogue-search")'):api.index('@router.get("/inventory")')]
    assert "printing in shown_printings" in block and "shown_printings.add(printing)" in block
    assert block.count("search_printing_key(") >= 3  # catalogue rows, library rows, catalogue backfill
