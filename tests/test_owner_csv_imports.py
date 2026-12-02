"""Seller Hub collections import: reuse founder adapter with strict owner isolation."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import imports, owner_imports
from app.import_review import remaining_issues_after_catalogue_selection


def request():
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
        state=SimpleNamespace(request_id="seller-csv-tests"),
    )


def test_owner_api_is_allowlisted_and_founder_apis_remain_admin_only():
    from pathlib import Path
    from fastapi.routing import APIRoute
    prefix = "/api/v1/owner/imports"
    paths = {
        (route.path, tuple(sorted(route.methods))): route
        for route in owner_imports.router.routes if isinstance(route, APIRoute)
    }
    expected = {
        (prefix + "/upload", ("POST",)),
        (prefix + "/preview", ("POST",)),
        (prefix, ("GET",)),
        (prefix + "/{batch_id}", ("GET",)),
        (prefix + "/{batch_id}/commit", ("POST",)),
        (prefix + "/{batch_id}/cancel", ("POST",)),
        (prefix + "/{batch_id}/candidates/{candidate_id}/resolve", ("POST",)),
        (prefix + "/{batch_id}/candidates/{candidate_id}/skip", ("POST",)),
        (prefix + "/{batch_id}/candidates/{candidate_id}/new-copy", ("POST",)),
        (prefix + "/catalogue-search", ("GET",)),
    }
    assert set(paths) == expected
    assert all(route.dependencies for route in paths.values())
    assert all(any(dependency.dependency.__name__ == "require_owner_portal_request"
                   for dependency in route.dependencies) for route in paths.values())
    main = (Path(__file__).resolve().parents[1] / "backend/app/main.py").read_text()
    assert "app.include_router(owner_csv_imports_router)" in main
    assert "app.include_router(imports_router, dependencies=[Depends(require_platform_admin_request)])" in main
    assert "app.include_router(import_enrichment_router, dependencies=[Depends(require_platform_admin_request)])" in main
    assert "app.include_router(import_review_router, dependencies=[Depends(require_platform_admin_request)])" in main
    owner_api = (Path(__file__).resolve().parents[1] / "backend/app/owner_imports.py").read_text()
    assert "from .import_enrichment import" not in owner_api
    assert "import_enrichment_router" not in owner_api
    assert "require_owner_portal_request" in owner_api


@pytest.mark.parametrize("name", ["portfolio.csv", "portfolio.CSV", "set.tsv"])
def test_supported_csv_tsv_extensions(name):
    data = imports.ImportPreviewRequest(filename=name, content="Card,Set\nName,OP01")
    assert data.filename == name


@pytest.mark.parametrize("name", ["bad.xlsx", "bad.json", "bad.pdf", "bad.txt"])
def test_unsupported_formats_are_not_misrepresented_as_working(name):
    with pytest.raises(ValidationError):
        imports.ImportPreviewRequest(filename=name, content="Name,Set\nSome,OP01")


def test_mapping_unknown_or_blank_database_field_is_rejected():
    for mapping in ({"owner_id": "Email"}, {"name": ""}, {"shopify_product_id": "42"}):
        with pytest.raises(ValidationError):
            imports.ImportPreviewRequest(
                filename="other.csv", content="x\ny", column_mapping=mapping,
            )


def test_friendly_holodex_and_generic_column_mapping_is_explicit():
    r = imports.ImportPreviewRequest(
        filename="holodex.csv", content="Character,Expansion\nLuffy,OP01",
        column_mapping={"name": "Character", "set_name": "Expansion"},
        adapter="HOLODEX",
    )
    assert r.column_mapping["name"] == "Character"


def test_manual_catalogue_choice_clears_only_identity_review_issues():
    result = remaining_issues_after_catalogue_selection([
        "catalogue_not_found", "catalogue_admin_review_required",
        "unrecognised_card_condition",
    ])
    assert result == ["unrecognised_card_condition"]


@pytest.fixture
def fake_preview_db(monkeypatch):
    owner_id = uuid4()
    role = {"value": "OWNER"}
    calls = {"batch": [], "candidates": []}
    catalogue_id = uuid4()

    class Connection:
        async def fetchrow(self, statement, *args):
            assert "where owner_id = $1 and source_sha256 = $2" in statement
            assert args[0] == owner_id
            return None

        async def execute(self, statement, *args):
            if "insert into tcg.import_batches" in statement:
                assert args[1] == owner_id
                calls["batch"].append(args)
            elif "insert into tcg.import_candidates" in statement:
                assert args[1] == owner_id
                calls["candidates"].append(args)
            else:
                raise AssertionError(statement)
            return "INSERT 0 1"

        @asynccontextmanager
        async def transaction(self):
            yield

    @asynccontextmanager
    async def fake_connection(pool, user_id, request_id):
        yield Connection()

    async def fake_owner(connection):
        return {"id": owner_id, "role": role["value"], "owner_type": "CONSIGNOR"}

    async def fake_match(connection, normalized):
        if normalized.get("name") == "Known Card":
            return catalogue_id, []
        return None, ["catalogue_not_found"]

    async def fake_previous(connection, owner):
        assert owner == owner_id
        return None, {}

    monkeypatch.setattr(imports, "user_connection", fake_connection)
    monkeypatch.setattr(imports, "_owner", fake_owner)
    monkeypatch.setattr(imports, "_catalogue_match", fake_match)
    monkeypatch.setattr(imports, "_collectr_previous_snapshot", fake_previous)
    return SimpleNamespace(owner_id=owner_id, role=role, calls=calls, catalogue_id=catalogue_id)


def test_collectr_seller_unknown_canonical_goes_to_review_not_public_catalogue(fake_preview_db):
    csv_text = (
        "Portfolio Name,Product Name,Game,Set,Number,Variance,Quantity,Average Cost Paid,Language\n"
        "Mine,Unlisted Card,One Piece,OP01,001,Foil,3,1.25,English\n"
    )
    payload = imports.ImportPreviewRequest(
        filename="collectr-export.csv", content=csv_text, adapter="COLLECTR",
    )
    response = asyncio.run(imports.preview_import(
        payload, request(), SimpleNamespace(user_id=uuid4())
    ))
    assert response["adapter"] == "COLLECTR"
    assert response["physical_units"] == 3
    assert response["ready_units"] == 0
    assert response["review_rows"] == 1
    candidate = response["candidates"][0]
    assert candidate["status"] == "REVIEW"
    assert "catalogue_admin_review_required" in candidate["issues"]
    assert "catalogue_not_found" in candidate["issues"]
    assert not candidate["normalized_record"].get("collectr_create_catalogue")
    assert len(fake_preview_db.calls["batch"]) == 1
    assert len(fake_preview_db.calls["candidates"]) == 1


def test_founder_collectr_canonical_provision_flow_unchanged(fake_preview_db):
    fake_preview_db.role["value"] = "PLATFORM_ADMIN"
    payload = imports.ImportPreviewRequest(
        filename="collectr-export.csv",
        content="Portfolio Name,Product Name,Game,Set,Number,Variance,Quantity,Average Cost Paid,Language\n"
                "Mine,Unlisted Card,One Piece,OP01,001,Foil,3,1.25,English",
        adapter="COLLECTR",
    )
    result = asyncio.run(imports.preview_import(
        payload, request(), SimpleNamespace(user_id=uuid4()),
    ))
    assert result["ready_units"] == 3
    assert result["review_rows"] == 0
    assert result["candidates"][0]["normalized_record"]["collectr_create_catalogue"] is True


def test_other_tsv_with_explicit_column_mapping_uses_existing_catalogue(fake_preview_db):
    payload = imports.ImportPreviewRequest(
        filename="custom.tsv",
        content="Character\tExpansion\tCollector\tCopies\n"
                "Known Card\tOP01\t001\t2",
        adapter="GENERIC_CSV",
        default_game="One Piece",
        default_language="English",
        column_mapping={
            "name": "Character", "set_name": "Expansion",
            "card_number": "Collector", "quantity": "Copies",
        },
    )
    result = asyncio.run(imports.preview_import(
        payload, request(), SimpleNamespace(user_id=uuid4()),
    ))
    assert result["adapter"] == "GENERIC_CSV"
    assert result["ready_units"] == 2
    assert result["review_rows"] == 0
    assert result["detected_columns"]["name"] == "Character"
    assert result["detected_columns"]["quantity"] == "Copies"


def test_unsupported_file_header_mapping_never_commits(fake_preview_db):
    payload = imports.ImportPreviewRequest(
        filename="custom.csv",
        content="Character,Expansion\nKnown Card,OP01",
        adapter="GENERIC_CSV",
        column_mapping={"name": "Not in source"},
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(imports.preview_import(payload, request(), SimpleNamespace(user_id=uuid4())))
    assert exc.value.status_code == 422
    assert fake_preview_db.calls["batch"] == []
    assert fake_preview_db.calls["candidates"] == []


def test_seller_cannot_create_unreviewed_shared_canonical_during_commit(monkeypatch):
    owner_id=uuid4()
    batch_id=uuid4()
    values={"writes":[]}

    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchrow(self, sql, *args):
            if "select * from tcg.import_batches" in sql:
                assert args[1] == owner_id
                return {"id":batch_id,"version":1,"status":"PREVIEW","adapter":"COLLECTR"}
            if "select normalized_record" in sql:
                return {"normalized_record":{"collectr_baseline_batch_id":None}}
            raise AssertionError(sql)

        async def fetchval(self, sql, *args):
            if "pg_advisory_xact_lock" in sql:
                assert args == (owner_id,)
                return owner_id
            if "from tcg.import_batches" in sql:
                return None
            raise AssertionError(sql)

        async def fetch(self, sql, *args):
            if "from tcg.import_candidates" in sql and "status = 'READY'" in sql:
                return [{"id":uuid4(),"normalized_record":{"collectr_create_catalogue":True}}]
            raise AssertionError(sql)

        async def execute(self, sql, *args):
            values["writes"].append((sql, args))

    @asynccontextmanager
    async def fake_connection(pool, user_id, request_id):
        yield Connection()

    async def fake_owner(conn):
        return {"id":owner_id,"role":"OWNER"}

    monkeypatch.setattr(imports,"user_connection",fake_connection)
    monkeypatch.setattr(imports,"_owner",fake_owner)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(imports.commit_import_batch(
            batch_id, imports.ImportCommitRequest(version=1),
            request(), SimpleNamespace(user_id=uuid4()),
        ))
    assert exc.value.status_code == 409
    assert not values["writes"]


def test_collectr_skipped_new_row_never_becomes_baseline_inventory(monkeypatch):
    owner=uuid4()
    batch=uuid4()
    def normalized(name, *, qty, previous):
        return {
            "game":"One Piece","name":name,"set_name":"OP01","card_number":"001",
            "product_type":"CARD","rarity":"R","language":"English","variant":"",
            "snapshot_quantity":qty,"quantity":qty,"previous_quantity":previous,
        }

    class Connection:
        async def fetchrow(self, sql, *args):
            assert args == (owner,)
            return {"id":batch}
        async def fetch(self, sql, *args):
            assert args == (batch, owner)
            return [
                {"raw_record":{},"normalized_record":normalized("New skipped",qty=4,previous=0),
                 "catalogue_id":None,"status":"SKIPPED"},
                {"raw_record":{},"normalized_record":normalized("Previously owned",qty=3,previous=3),
                 "catalogue_id":uuid4(),"status":"SKIPPED"},
                {"raw_record":{},"normalized_record":normalized("Newly imported",qty=2,previous=0),
                 "catalogue_id":uuid4(),"status":"COMMITTED"},
            ]

    baseline_id, snapshots = asyncio.run(imports._collectr_previous_snapshot(Connection(), owner))
    assert baseline_id == batch
    by_name = {record["normalized_record"]["name"]:record["quantity"] for record in snapshots.values()}
    assert by_name == {"Previously owned":3,"Newly imported":2}


# --- 2 Dec 2026: re-export identity (every row below is made up) -----------
COLLECTR_HEADER = ["Portfolio Name", "Category", "Set", "Product Name", "Card Number", "Rarity",
                   "Variance", "Grade", "Card Condition", "Average Cost Paid", "Quantity",
                   "Market Price (As of 2026-11-29)", "Price Override", "Watchlist", "Date Added",
                   "Notes", "Language"]


def collectr_raw(name, number, rarity, *, grade="Ungraded", condition="Near Mint", quantity=1,
                 variance="Holofoil", set_name="Imaginary Peaks", language="English"):
    return dict(zip(COLLECTR_HEADER, ["Main", "Pokemon", set_name, name, number, rarity, variance,
                                      grade, condition, "0", str(quantity), "1.00", "0", "false",
                                      "2026-01-05", "", language]))


SLAB_HELD_RAW = collectr_raw("Paper Dragon", "201/180", "Special Illustration Rare")
SEALED_HELD_RAW = collectr_raw("Imaginary Peaks Elite Trainer Box", "", "", condition="", variance="Normal")
PLAIN_HELD_RAW = collectr_raw("Cardboard Mouse", "025/180", "Common", variance="Normal")


def _csv(rows):
    import csv as _csv_module, io
    out = io.StringIO()
    writer = _csv_module.DictWriter(out, fieldnames=COLLECTR_HEADER)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return out.getvalue()


def _stored_candidate(raw, *, overwrite=None, status="COMMITTED", catalogue_id=None, pre_october=True):
    """A committed baseline row as an older import left it."""
    normalized, _ = imports._normalized_row(raw, imports._field_map(list(raw)), None, adapter="COLLECTR")
    quantity = int(raw["Quantity"])
    normalized.update(snapshot_quantity=quantity, previous_quantity=0, delta_quantity=quantity)
    if pre_october:
        normalized.pop("_collectr_source_identity", None)  # field added later
        normalized["product_type"] = "CARD"  # the older parser never said SEALED
    normalized.update(overwrite or {})
    return {"raw_record": raw, "normalized_record": normalized,
            "catalogue_id": catalogue_id or uuid4(), "status": status}


def _preview(baseline_rows, export_rows, monkeypatch, *, known_catalogue=True):
    owner = {"id": uuid4(), "role": "OWNER"}
    baseline_batch = uuid4()

    class Connection:
        async def fetchrow(self, sql, *args):
            assert "status = 'COMMITTED'" in sql and args == (owner["id"],)
            return {"id": baseline_batch}

        async def fetch(self, sql, *args):
            assert args == (baseline_batch, owner["id"])
            return baseline_rows

    async def fake_match(connection, normalized):
        return (uuid4(), []) if known_catalogue else (None, ["catalogue_not_found"])

    monkeypatch.setattr(imports, "_catalogue_match", fake_match)
    payload = imports.ImportPreviewRequest(filename="collectr.csv", content=_csv(export_rows), adapter="COLLECTR")
    source = imports._parse_preview_source(payload)
    return asyncio.run(imports._build_preview(Connection(), owner, payload, source))


def _new_units(preview):
    return sum(max(0, int(c["normalized_record"].get("delta_quantity", 0)))
               for c in preview["candidates"] if c["status"] in {"READY", "REVIEW"})


def test_slab_held_ungraded_and_exported_graded_is_zero_new_units(monkeypatch):
    # An earlier export recorded the card as ungraded; it was graded later.
    baseline = [_stored_candidate(SLAB_HELD_RAW), _stored_candidate(PLAIN_HELD_RAW)]
    export = [dict(SLAB_HELD_RAW, Grade="PSA 10.0 GEM - MT", **{"Card Condition": ""}), PLAIN_HELD_RAW]
    preview = _preview(baseline, export, monkeypatch)
    assert _new_units(preview) == 0 and preview["ready_units"] == 0 and preview["review_rows"] == 0
    slab = next(c for c in preview["candidates"] if c["normalized_record"]["name"] == "Paper Dragon")
    assert slab["status"] == "SKIPPED" and slab["quantity"] == 1
    assert slab["normalized_record"]["delta_quantity"] == 0
    assert slab["normalized_record"]["collectr_details_changed"] == [{
        "units": 1, "held_as": {"grading_company": None, "grade": None, "condition": "Near Mint"},
        "now": {"grading_company": "PSA", "grade": "10"},
    }]
    # Not reported as missing from the snapshot either.
    assert not any("collectr_identity_missing_from_snapshot" in c["issues"] for c in preview["candidates"])
    assert any("probably the same card, now graded" in warning and "Treat as a new copy" in warning
               for warning in preview["warnings"])


def test_slab_whose_stored_record_the_catalogue_rewrote_is_zero_new_units(monkeypatch):
    graded = dict(SLAB_HELD_RAW, Grade="PSA 10.0 GEM - MT")
    baseline = [_stored_candidate(graded, overwrite={"name": "Paper Dragon ex", "rarity": "SIR",
                                                      "variant": "Normal", "grading_company": None, "grade": None})]
    preview = _preview(baseline, [graded], monkeypatch)
    assert _new_units(preview) == 0 and preview["candidates"][0]["status"] == "SKIPPED"
    assert len(preview["candidates"]) == 1


def test_sealed_set_already_held_is_zero_new_units(monkeypatch):
    # First import: read as a CARD (no number), confirmed by hand, record rewritten.
    baseline = [_stored_candidate(SEALED_HELD_RAW, overwrite={"name": "Elite Trainer Box: Imaginary Peaks"})]
    preview = _preview(baseline, [SEALED_HELD_RAW], monkeypatch)
    [row] = preview["candidates"]
    assert row["normalized_record"]["product_type"] == "SEALED"
    assert _new_units(preview) == 0 and row["status"] == "SKIPPED" and row["issues"] == []


def test_genuinely_new_slab_is_one_new_unit(monkeypatch):
    # Held ungraded copy is still in the export, so the slab is a second item.
    baseline = [_stored_candidate(SLAB_HELD_RAW)]
    export = [SLAB_HELD_RAW, dict(SLAB_HELD_RAW, Grade="PSA 9.0 MINT", **{"Card Condition": ""})]
    preview = _preview(baseline, export, monkeypatch)
    assert _new_units(preview) == 1 and preview["ready_units"] == 1
    slab = next(c for c in preview["candidates"] if c["normalized_record"].get("grade") == "9")
    assert slab["status"] == "READY" and slab["quantity"] == 1
    assert "collectr_details_changed" not in slab["normalized_record"]


def test_new_slab_of_a_different_finish_is_not_paired_with_a_held_card(monkeypatch):
    baseline = [_stored_candidate(SLAB_HELD_RAW)]
    export = [dict(SLAB_HELD_RAW, Variance="Reverse Holofoil", Grade="PSA 10.0 GEM - MT")]
    preview = _preview(baseline, export, monkeypatch)
    assert _new_units(preview) == 1
    assert any("collectr_identity_missing_from_snapshot" in c["issues"] for c in preview["candidates"])


def test_quantity_one_to_two_is_one_new_unit(monkeypatch):
    baseline = [_stored_candidate(PLAIN_HELD_RAW)]
    preview = _preview(baseline, [dict(PLAIN_HELD_RAW, Quantity="2")], monkeypatch)
    [row] = preview["candidates"]
    assert _new_units(preview) == 1 and row["quantity"] == 1 and row["status"] == "READY"


def test_two_of_three_held_raw_copies_graded_keeps_the_rest_unchanged(monkeypatch):
    baseline = [_stored_candidate(dict(PLAIN_HELD_RAW, Quantity="3"))]
    export = [dict(PLAIN_HELD_RAW, Quantity="1"),
              dict(PLAIN_HELD_RAW, Quantity="3", Grade="CGC 9.5 MINT+", **{"Card Condition": ""})]
    preview = _preview(baseline, export, monkeypatch)
    raw_row = next(c for c in preview["candidates"] if not c["normalized_record"].get("grade"))
    slab = next(c for c in preview["candidates"] if c["normalized_record"].get("grade"))
    assert raw_row["status"] == "SKIPPED" and raw_row["normalized_record"]["delta_quantity"] == 0
    assert slab["normalized_record"]["collectr_details_changed"][0]["units"] == 2
    assert slab["status"] == "READY" and slab["quantity"] == 1  # the third slab is new
    assert _new_units(preview) == 1


def test_new_sealed_product_is_never_auto_created_in_the_catalogue(monkeypatch):
    owner = {"id": uuid4(), "role": "PLATFORM_ADMIN"}

    class Connection:
        async def fetchrow(self, sql, *args):
            return None

        async def fetch(self, sql, *args):
            return []

    async def fake_match(connection, normalized):
        return None, ["catalogue_not_found"]

    monkeypatch.setattr(imports, "_catalogue_match", fake_match)
    payload = imports.ImportPreviewRequest(filename="c.csv", content=_csv([SEALED_HELD_RAW]), adapter="COLLECTR")
    preview = asyncio.run(imports._build_preview(Connection(), owner, payload, imports._parse_preview_source(payload)))
    [row] = preview["candidates"]
    assert row["status"] == "REVIEW" and "catalogue_not_found" in row["issues"]
    assert not row["normalized_record"].get("collectr_create_catalogue")


def test_legacy_baseline_reads_every_batch_and_keeps_flagged_rows():
    owner = uuid4()
    seen = {}

    class Connection:
        async def fetchrow(self, sql, *args):
            return None  # no committed Collectr batch yet

        async def fetch(self, sql, *args):
            seen["sql"] = sql
            return [{"source_record": SEALED_HELD_RAW, "catalogue_id": uuid4()},
                    {"source_record": SLAB_HELD_RAW, "catalogue_id": uuid4()}]

    baseline_id, snapshot = asyncio.run(imports._collectr_previous_snapshot(Connection(), owner))
    assert baseline_id is None and len(snapshot) == 2
    sql = " ".join(seen["sql"].split())
    assert "distinct on (i.import_batch_id, i.source_row)" in sql
    assert "b.status = 'COMMITTED'" in sql and "b.adapter in ('COLLECTR', 'LEGACY')" in sql


def test_cancel_refuses_any_draft_that_moved_on():
    from app.owner_auto_imports import _cancel_blockers
    ids = [uuid4() for _ in range(6)]
    drafts = [
        {"id": ids[0], "inventory_code": "INV-A", "status": "DRAFT", "sale_intent": "PERSONAL_COLLECTION"},
        {"id": ids[1], "inventory_code": "INV-B", "status": "WITHDRAWN", "sale_intent": "PERSONAL_COLLECTION"},
        {"id": ids[2], "inventory_code": "INV-C", "status": "INSPECTION", "sale_intent": "PERSONAL_COLLECTION"},
        {"id": ids[3], "inventory_code": "INV-D", "status": "APPROVED", "sale_intent": "FOR_SALE"},
        {"id": ids[4], "inventory_code": "INV-E", "status": "DRAFT", "sale_intent": "FOR_SALE"},
        {"id": ids[5], "inventory_code": "INV-F", "status": "SOLD", "sale_intent": "FOR_SALE"},
    ]
    assert [b["inventory_code"] for b in _cancel_blockers(drafts)] == ["INV-C", "INV-D", "INV-E", "INV-F"]
    assert _cancel_blockers(drafts[:2]) == []


def test_cancel_uses_the_withdraw_button_path_and_never_deletes():
    from pathlib import Path
    source = (Path(__file__).parents[1] / "backend" / "app" / "owner_auto_imports.py").read_text()
    body = source[source.index("async def cancel_import"):]
    assert "withdraw_copy(" in body
    assert "delete" not in body.lower().replace("deleted", "")
    assert "status='CANCELLED'" in body and "status='PREVIEW'" in body


# --- Probable match: sold a raw copy and bought a slab looks the same -------
def _row(preview, **match):
    return [c for c in preview["candidates"]
            if all(c["normalized_record"].get(k) == v for k, v in match.items())]


def test_sold_raw_bought_slab_is_labelled_probable_match_with_the_alternative(monkeypatch):
    # The numbers cannot tell "slab recorded as ungraded earlier" from "sold the
    # raw copy, bought a slab": the default keeps the match, labelled as such.
    baseline = [_stored_candidate(SLAB_HELD_RAW)]
    preview = _preview(baseline, [dict(SLAB_HELD_RAW, Grade="PSA 10.0 GEM - MT", **{"Card Condition": ""})], monkeypatch)
    [slab] = preview["candidates"]
    assert slab["status"] == "SKIPPED" and slab["normalized_record"]["collectr_details_changed"][0]["units"] == 1
    assert "collectr_details_choice" not in slab["normalized_record"]
    [warning] = [w for w in preview["warnings"] if "probably the same card" in w]
    assert "sold an ungraded copy and bought a slab" in warning and "Treat as a new copy" in warning
    ui = (Path(__file__).parents[1] / "backend/app/static/owner-imports.js").read_text(encoding="utf-8")
    assert '"Probably the same card, now graded"' in ui and '"Treat as a new copy"' in ui
    assert "/new-copy" in ui


def _grade(raw):
    return raw["Grade"].split()[1].split(".")[0]


def test_psa_9_and_psa_10_from_one_raw_drop_are_paired_in_file_order(monkeypatch):
    baseline = [_stored_candidate(SLAB_HELD_RAW)]
    psa9 = dict(SLAB_HELD_RAW, Grade="PSA 9.0 MINT", **{"Card Condition": ""})
    psa10 = dict(SLAB_HELD_RAW, Grade="PSA 10.0 GEM - MT", **{"Card Condition": ""})
    for first, second in ((psa9, psa10), (psa10, psa9)):
        preview = _preview(baseline, [first, second], monkeypatch)
        [matched] = _row(preview, grade=_grade(first))
        [other] = _row(preview, grade=_grade(second))
        # The earlier row takes the one freed unit; the other is a new copy.
        assert matched["status"] == "SKIPPED"
        assert matched["normalized_record"]["collectr_details_changed"][0]["units"] == 1
        assert other["status"] == "READY" and other["quantity"] == 1
        assert "collectr_details_changed" not in other["normalized_record"]
        assert _new_units(preview) == 1 and len(preview["candidates"]) == 2
        # Same input, same answer.
        again = _preview(baseline, [first, second], monkeypatch)
        assert [(c["status"], c["quantity"]) for c in again["candidates"]] == \
               [(c["status"], c["quantity"]) for c in preview["candidates"]]
    # Two raw copies gone: both slabs are the same cards, now graded.
    preview = _preview([_stored_candidate(dict(SLAB_HELD_RAW, Quantity="2"))], [psa9, psa10], monkeypatch)
    assert _new_units(preview) == 0
    assert all(c["normalized_record"]["collectr_details_changed"][0]["units"] == 1 for c in preview["candidates"])


def test_language_is_never_paired_in_a_full_preview(monkeypatch):
    english_raw = SLAB_HELD_RAW
    japanese_raw = dict(SLAB_HELD_RAW, Language="Japanese")
    baseline = [_stored_candidate(english_raw), _stored_candidate(japanese_raw), _stored_candidate(PLAIN_HELD_RAW)]
    japanese_slab = dict(english_raw, Language="Japanese", Grade="PSA 10.0 GEM - MT", **{"Card Condition": ""})
    preview = _preview(baseline, [PLAIN_HELD_RAW, japanese_raw, japanese_slab], monkeypatch)
    [slab] = _row(preview, grade="10")
    assert slab["normalized_record"]["language"] == "Japanese"
    # The Japanese raw copy is still there, the English one is gone: no pairing.
    assert slab["status"] == "READY" and slab["quantity"] == 1
    assert "collectr_details_changed" not in slab["normalized_record"]
    [missing] = [c for c in preview["candidates"] if "collectr_identity_missing_from_snapshot" in c["issues"]]
    assert missing["normalized_record"]["language"] == "English" and missing["quantity"] == 1
    assert _new_units(preview) == 1
    # The English slab of the English raw copy is paired.
    english_slab = dict(english_raw, Grade="PSA 10.0 GEM - MT", **{"Card Condition": ""})
    preview = _preview(baseline, [PLAIN_HELD_RAW, japanese_raw, english_slab], monkeypatch)
    [slab] = _row(preview, grade="10")
    assert slab["normalized_record"]["language"] == "English" and slab["status"] == "SKIPPED"
    assert slab["normalized_record"]["collectr_details_changed"][0]["units"] == 1
    assert _new_units(preview) == 0
    assert not any("collectr_identity_missing_from_snapshot" in c["issues"] for c in preview["candidates"])


class _NewCopyConnection:
    def __init__(self, row, batch, latest=None):
        self.row, self.batch, self.latest, self.executed = row, batch, latest, []

    async def fetchrow(self, sql, *args):
        if "from tcg.import_candidates" in sql:
            return self.row
        if "update tcg.import_batches" in sql:
            self.batch = {**self.batch, "version": self.batch["version"] + 1}
            return self.batch
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        assert "status='COMMITTED'" in sql
        return self.latest

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), args))


def _probable_match_row(status, *, delta=0, previous=1, quantity=1):
    return {"id": uuid4(), "source_row": 3, "status": status, "quantity": quantity, "catalogue_id": uuid4(),
            "issues": [], "raw_record": {},
            "normalized_record": {"name": "Paper Dragon", "grading_company": "PSA", "grade": "10",
                                  "previous_quantity": previous, "snapshot_quantity": 1, "delta_quantity": delta,
                                  "collectr_details_changed": [{"units": 1, "held_as": {"condition": "Near Mint"},
                                                                "now": {"grading_company": "PSA", "grade": "10"}}]}}


def _run_new_copy(monkeypatch, connection, *, version=4):
    from app import owner_auto_imports as api
    created = []

    @asynccontextmanager
    async def fake_connection(*args):
        yield connection

    async def fake_owner(conn):
        return {"id": uuid4()}

    async def fake_batch(conn, owner, batch_id, version=None, **kwargs):
        return connection.batch

    async def no_snapshot_change(*args):
        return None

    async def fake_create(conn, *, candidates, owner_id, batch_id, adapter):
        created.extend(candidates)
        return sum(c["quantity"] for c in candidates)

    async def fake_result(conn, batch, owner, **kwargs):
        return {"batch": batch, **kwargs}

    monkeypatch.setattr(api, "user_connection", fake_connection)
    monkeypatch.setattr(api, "current_owner", fake_owner)
    monkeypatch.setattr(api, "_batch", fake_batch)
    monkeypatch.setattr(api, "_require_current_snapshot", no_snapshot_change)
    monkeypatch.setattr(api, "create_draft_copies", fake_create)
    monkeypatch.setattr(api, "_result", fake_result)
    user = SimpleNamespace(user_id=uuid4())
    result = asyncio.run(api.treat_as_new_copy(connection.batch["id"], connection.row["id"],
                                               api.TreatAsNewCopyRequest(version=version), request(), user))
    return result, created


def test_choosing_new_copy_on_a_probable_match_adds_one_new_unit(monkeypatch):
    import json as _json
    batch = {"id": uuid4(), "version": 4, "status": "PREVIEW", "adapter": "COLLECTR", "automatic_intake": False}
    connection = _NewCopyConnection(_probable_match_row("SKIPPED"), batch)
    result, created = _run_new_copy(monkeypatch, connection)
    [(sql, args)] = connection.executed
    assert sql.startswith("update tcg.import_candidates set normalized_record")
    normalized = _json.loads(args[0])
    assert args[1] == 1 and args[2] == "READY"  # one new copy, added like any ready row
    assert normalized["previous_quantity"] == 0 and normalized["delta_quantity"] == 1
    assert normalized["collectr_details_choice"]["choice"] == "NEW_COPY"
    assert normalized["collectr_details_choice"]["held_not_in_export"] == [{"condition": "Near Mint"}]
    assert result["batch"]["version"] == 5 and created == []


def test_new_copy_on_an_already_added_row_adds_only_the_paired_units(monkeypatch):
    # Row had 2 slabs: 1 paired with a held raw copy, 1 already added as new.
    import json as _json
    batch = {"id": uuid4(), "version": 4, "status": "COMMITTED", "adapter": "COLLECTR", "automatic_intake": True}
    row = _probable_match_row("COMMITTED", delta=1, previous=1, quantity=1)
    connection = _NewCopyConnection(row, batch, latest=batch["id"])
    result, created = _run_new_copy(monkeypatch, connection)
    [extra] = created
    assert extra["quantity"] == 1 and extra["normalized_record"]["previous_quantity"] == 0
    assert result["created"] == 1
    [(sql, args)] = connection.executed
    assert _json.loads(args[0])["delta_quantity"] == 2 and args[1] == 2


def test_new_copy_is_refused_once_a_later_import_is_based_on_this_one(monkeypatch):
    batch = {"id": uuid4(), "version": 4, "status": "COMMITTED", "adapter": "COLLECTR", "automatic_intake": True}
    connection = _NewCopyConnection(_probable_match_row("SKIPPED"), batch, latest=uuid4())
    with pytest.raises(HTTPException) as refused:
        _run_new_copy(monkeypatch, connection)
    assert refused.value.status_code == 409 and connection.executed == []


def test_new_copy_twice_is_a_replay_and_stale_or_plain_rows_are_refused(monkeypatch):
    batch = {"id": uuid4(), "version": 4, "status": "PREVIEW", "adapter": "COLLECTR", "automatic_intake": False}
    chosen = _probable_match_row("COMMITTED", delta=1, previous=0)
    chosen["normalized_record"]["collectr_details_choice"] = {"choice": "NEW_COPY", "units": 1}
    connection = _NewCopyConnection(chosen, batch)
    result, created = _run_new_copy(monkeypatch, connection)
    assert result["replayed"] and connection.executed == [] and created == []
    plain = _probable_match_row("SKIPPED")
    plain["normalized_record"].pop("collectr_details_changed")
    for row, version in ((plain, 4), (_probable_match_row("SKIPPED"), 3)):
        connection = _NewCopyConnection(row, batch)
        with pytest.raises(HTTPException) as refused:
            _run_new_copy(monkeypatch, connection, version=version)
        assert refused.value.status_code == 409 and connection.executed == []


# --- Cancel: the batch is closed under the import lock before any withdrawal
class _CancelWorld:
    """One owner's batch and drafts; records the order of what happens."""

    def __init__(self, status, drafts):
        self.batch = {"id": uuid4(), "status": status, "version": 7}
        self.drafts = drafts
        self.events = []
        self.fail_withdraw = set()


def _cancel_draft(code, status="DRAFT", intent="PERSONAL_COLLECTION"):
    return {"id": uuid4(), "inventory_code": code, "status": status, "sale_intent": intent, "version": 1}


def _run_cancel(monkeypatch, world, *, trigger=True):
    from app import owner_auto_imports as api, owner_inventory

    class Connection:
        async def fetchval(self, sql, *args):
            assert "import_batches_status_audit" in sql
            return trigger

        async def fetchrow(self, sql, *args):
            assert "set status='CANCELLED'" in sql and "status='PREVIEW'" in sql
            if world.batch["status"] != "PREVIEW" or world.batch["version"] != args[2]:
                return None
            world.batch = {**world.batch, "status": "CANCELLED", "version": world.batch["version"] + 1}
            world.events.append("batch CANCELLED")
            return world.batch

    @asynccontextmanager
    async def fake_connection(*args):
        world.events.append("lock")  # _batch takes the owner's import lock
        yield Connection()
        world.events.append("commit")

    async def fake_owner(conn):
        return {"id": "owner"}

    async def fake_batch(conn, owner, batch_id, version=None, *, allow_cancelled=False):
        assert allow_cancelled
        return world.batch

    async def fake_drafts(conn, batch_id, owner_id):
        return [dict(d) for d in world.drafts]

    async def fake_withdraw(inventory_id, payload, request, user, access):
        draft = next(d for d in world.drafts if d["id"] == inventory_id)
        if draft["inventory_code"] in world.fail_withdraw:
            raise HTTPException(409, "This copy changed during withdrawal. Refresh its details.")
        assert world.batch["status"] == "CANCELLED", "Withdrew a draft while the import could still change"
        world.events.append(f"withdraw {draft['inventory_code']}")
        draft["status"] = "WITHDRAWN"
        return {"replayed": False}

    monkeypatch.setattr(api, "user_connection", fake_connection)
    monkeypatch.setattr(api, "current_owner", fake_owner)
    monkeypatch.setattr(api, "_batch", fake_batch)
    monkeypatch.setattr(api, "_batch_drafts", fake_drafts)
    monkeypatch.setattr(owner_inventory, "withdraw_copy", fake_withdraw)
    return asyncio.run(api.cancel_import(world.batch["id"], request(), SimpleNamespace(user_id=uuid4())))


def test_cancel_closes_the_import_under_the_lock_before_withdrawing(monkeypatch):
    world = _CancelWorld("PREVIEW", [_cancel_draft("INV-A"), _cancel_draft("INV-B")])
    result = _run_cancel(monkeypatch, world)
    assert world.events[:3] == ["lock", "batch CANCELLED", "commit"]
    assert world.events[3:5] == ["withdraw INV-A", "withdraw INV-B"]
    assert result["status"] == "CANCELLED" and not result["replayed"]
    assert result["drafts_withdrawn"] == 2 and result["drafts_withdrawn_now"] == 2
    assert result["still_open_copies"] == []


def test_cancel_refuses_an_import_finished_before_the_lock_and_withdraws_nothing(monkeypatch):
    # A confirm or skip took the lock first and finished the import.
    world = _CancelWorld("COMMITTED", [_cancel_draft("INV-A")])
    with pytest.raises(HTTPException) as refused:
        _run_cancel(monkeypatch, world)
    assert refused.value.status_code == 409
    assert not any(e.startswith("withdraw") or e == "batch CANCELLED" for e in world.events)
    assert world.drafts[0]["status"] == "DRAFT"


def test_confirm_or_skip_after_cancel_is_refused_by_the_locked_batch_read():
    from app import owner_auto_imports as api
    batch = {"id": uuid4(), "status": "CANCELLED", "version": 8}

    class Connection:
        async def fetchval(self, sql, *args):
            assert "pg_advisory_xact_lock" in sql

        async def fetchrow(self, sql, *args):
            assert "for update" in sql
            return batch

    with pytest.raises(HTTPException) as refused:
        asyncio.run(api._batch(Connection(), {"id": uuid4()}, batch["id"], 8))
    assert refused.value.status_code == 409 and "cancelled" in str(refused.value.detail)
    assert asyncio.run(api._batch(Connection(), {"id": uuid4()}, batch["id"], allow_cancelled=True)) == batch


def test_cancel_again_finishes_drafts_left_open(monkeypatch):
    # First cancel closed the batch, then one withdrawal failed.
    world = _CancelWorld("PREVIEW", [_cancel_draft("INV-A"), _cancel_draft("INV-B")])
    world.fail_withdraw = {"INV-B"}
    first = _run_cancel(monkeypatch, world)
    assert first["status"] == "CANCELLED" and first["drafts_withdrawn"] == 1
    assert [c["inventory_code"] for c in first["still_open_copies"]] == ["INV-B"]
    assert "cancel again" in first["message"]
    world.fail_withdraw = set()
    world.events.clear()
    again = _run_cancel(monkeypatch, world)
    assert again["replayed"] and again["drafts_withdrawn_now"] == 1 and again["still_open_copies"] == []
    assert "batch CANCELLED" not in world.events and world.events.count("withdraw INV-B") == 1
    assert all(d["status"] == "WITHDRAWN" for d in world.drafts)


def test_cancel_again_never_withdraws_a_copy_that_moved_on(monkeypatch):
    world = _CancelWorld("CANCELLED", [_cancel_draft("INV-A", status="WITHDRAWN"),
                                       _cancel_draft("INV-B", status="APPROVED", intent="FOR_SALE")])
    result = _run_cancel(monkeypatch, world)
    assert result["replayed"] and result["drafts_withdrawn_now"] == 0
    assert [c["inventory_code"] for c in result["still_open_copies"]] == ["INV-B"]
    assert not any(e.startswith("withdraw") for e in world.events)


def test_cancel_without_the_audit_trigger_changes_nothing(monkeypatch):
    world = _CancelWorld("PREVIEW", [_cancel_draft("INV-A")])
    with pytest.raises(HTTPException) as refused:
        _run_cancel(monkeypatch, world, trigger=False)
    assert refused.value.status_code == 503 and world.batch["status"] == "PREVIEW"
    assert not any(e.startswith("withdraw") for e in world.events)
