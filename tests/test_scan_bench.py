"""Scan bench labelling page (Plan 25 D2, 8 Dec 2026): founders only, blind, append-only, separate.

Unit checks of app/scan_bench.py and the page script. The database rules run against PostgreSQL
in tests/recognition_bench_labels_postgres.py.
"""
from __future__ import annotations

import re
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import scan_bench as bench
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
PAGE = APP / "static" / "founder-scan-bench.js"
MIGRATION = ROOT / "database" / "migrations" / "20261208150000_recognition_bench_labels.sql"


def row(number, name="Luffy", set_name="Set", provider="Punk Records", provider_id=None, **extra):
    return {"candidate_id": uuid4(), "catalogue_id": None, "provider": provider,
            "provider_id": provider_id or f"{number}-{uuid4().hex[:4]}", "game": "One Piece", "name": name,
            "card_number": number, "set_name": set_name, "rarity": "SR", "version": None, "language": "EN",
            "image_url": "https://example.test/x.png", **extra}


def test_candidates_are_grouped_by_card_in_a_neutral_order_never_by_rank():
    rows = [row("OP01-120", rank=1), row("OP01-024", set_name="B", rank=2), row("OP01-024", set_name="A", rank=3),
            row("OP01-003", name="Zoro", rank=4)]
    groups = bench.neutral_groups(rows)
    assert [g["card_number"] for g in groups] == ["OP01-003", "OP01-024", "OP01-120"]
    assert [p["set_name"] for p in groups[1]["printings"]] == ["A", "B"]
    printing_keys = {key for g in groups for p in g["printings"] for key in p}
    assert printing_keys == {"candidate_id", "pkey", "set_code", "set_name", "rarity", "version", "finish", "language",
                             "provider", "provider_id", "image_url"}


def test_duplicates_are_shown_once_and_only_https_pictures_pass():
    dup = row("OP01-024", provider_id="same")
    groups = bench.neutral_groups([dup, {**dup, "candidate_id": uuid4()}, row("OP01-025", image_url="http://x/y.png"),
                                   row("OP01-026", image_url="javascript:alert(1)")])
    assert len(groups[0]["printings"]) == 1
    assert [p["image_url"] for g in groups[1:] for p in g["printings"]] == [None, None]


def test_candidate_list_is_capped():
    groups = bench.neutral_groups([row(f"OP01-{i:03d}") for i in range(60)])
    assert sum(len(g["printings"]) for g in groups) == bench.MAX_CANDIDATES


READS = ROOT / "database" / "migrations" / "20261209040000_scan_bench_admin_reads.sql"


def _function(name: str) -> str:
    sql = READS.read_text(encoding="utf-8")
    start = sql.index(f"create function tcg.{name}(")
    return sql[start:sql.index("$$;", start)].lower()


def test_the_sql_never_reads_an_answer_rank_score_or_cardsight_output():
    candidates = _function("scan_bench_candidates")
    for forbidden in ("c.rank", "score", "signals", "rejection", "hard_rejected", "ai_observation",
                      "identity_score", "retrieval_score", "visual_similarity"):
        assert forbidden not in candidates, forbidden
    assert "!~* 'cardsight|psa'" in candidates
    queue = _function("scan_bench_queue")
    # feedback only decides the group: its answer columns are never read
    for forbidden in ("selected_catalogue_id", "engine_top", "label_provenance", "notes", "ai_observation"):
        assert forbidden not in queue, forbidden
    for sql in (bench.QUEUE_SQL, bench.CANDIDATES_SQL, bench.INSERT_SQL, bench.EXTRA_SQL, bench.PHOTO_SQL):
        assert not re.search(r"\b(update|delete)\b", sql.lower())
        assert "insert into tcg.recognition_feedback" not in sql.lower()


def test_every_bench_read_goes_through_the_audited_admin_functions():
    assert "tcg.scan_bench_queue(" in bench.QUEUE_SQL and "tcg.scan_bench_candidates(" in bench.CANDIDATES_SQL
    assert "tcg.scan_bench_photo(" in bench.PHOTO_SQL and "tcg.scan_bench_recheck_rows(" in bench.RECHECK_AGREEMENT_SQL
    assert "tcg.scan_bench_queue_add(" in bench.EXTRA_SQL
    sql = READS.read_text(encoding="utf-8").lower()
    for name in ("scan_bench_queue", "scan_bench_photo", "scan_bench_candidates", "scan_bench_recheck_rows",
                 "scan_bench_queue_add"):
        body = _function(name)
        assert "security definer" in body and "set search_path to 'pg_catalog'" in body
        assert "perform tcg.scan_bench_check(p_owner_ids)" in body          # platform admin, bounded owners
        assert "perform tcg.scan_bench_audit(" in body                      # one audit event per call
        assert "o.owner_type = 'founder' or p.owner_id = any(" in body      # founders + listed owners, never all
        assert f"grant execute on function tcg.{name}(" in sql
    assert "if not tcg.is_platform_admin() then" in _function("scan_bench_check")
    assert "> 20" in _function("scan_bench_check")
    assert "revoke all on function tcg.scan_bench_audit(text, uuid[], integer) from public, anon, authenticated, tcg_api" in sql


def test_queue_order_and_groups():
    sql = _function("scan_bench_queue")
    assert "array['unlabelled','rank_bug_8dec','printing_unknown','founder_added'," in sql
    # every never-labelled scan comes first, even one made in the 8 dec window
    assert sql.index("then 'unlabelled'") < sql.index("then 'rank_bug_8dec'")
    assert "timestamptz '2026-12-08 13:00+00'" in sql and "timestamptz '2026-12-08 13:20+00'" in sql
    assert "tcg.recognition_bench_suspects" in sql and "assist_provider is not null" in sql
    # the recheck sample is fixed: scans before 9 dec, by a hash of the id, 20 of them
    assert "md5(s.run_id::text)" in sql and "limit 20" in sql
    assert "group_counts" in bench.QUEUE_SQL
    assert bench.QUEUE_REASONS == ("UNLABELLED", "RANK_BUG_8DEC", "PRINTING_UNKNOWN", "FOUNDER_ADDED",
                                   "CARDSIGHT_ASSISTED", "SELLER_RECHECK")


def test_the_owner_list_is_the_existing_allow_list(monkeypatch):
    from uuid import UUID
    from app import recognition_scan_photos
    monkeypatch.setattr(recognition_scan_photos, "exempt_owner_ids", lambda settings=None: [UUID(int=n) for n in range(30)])
    assert len(bench.bench_owner_ids()) == 20


def test_printings_are_ordered_by_set_code_never_by_score():
    rows = [row("OP01-024", set_code="ST01", rank=1), row("OP01-024", set_code="OP01", rank=2),
            row("OP01-024", set_code="EB01", rank=3)]
    assert [p["set_code"] for p in bench.neutral_groups(rows)[0]["printings"]] == ["EB01", "OP01", "ST01"]


def test_recheck_agreement_counts_card_and_printing_level():
    a, b = uuid4(), uuid4()
    rows = [{"run_id": 1, "level": "PRINTING", "label_number": "OP01-024", "seller_number": "OP01-024",
             "label_catalogue_id": a, "seller_catalogue_id": a},
            {"run_id": 2, "level": "PRINTING", "label_number": "OP01-024", "seller_number": "OP01-024",
             "label_catalogue_id": a, "seller_catalogue_id": b},
            {"run_id": 3, "level": "CARD", "label_number": "OP01-025", "seller_number": "OP01-024",
             "label_catalogue_id": None, "seller_catalogue_id": b},
            {"run_id": 4, "level": "CANT_TELL", "label_number": "", "seller_number": "OP01-024",
             "label_catalogue_id": None, "seller_catalogue_id": b}]
    report = bench.agreement(rows)
    assert (report["card_compared"], report["card_agree"], report["printing_compared"], report["printing_agree"],
            report["founder_cant_tell"]) == (3, 2, 2, 1, 1)
    assert report["card_agreement_rate"] == 0.667 and report["printing_agreement_rate"] == 0.5
    assert bench.agreement([])["card_agreement_rate"] is None


def test_the_bench_is_off_unless_switched_on(monkeypatch):
    import asyncio
    from fastapi import HTTPException
    monkeypatch.delenv("TCG_SCAN_BENCH_ENABLED", raising=False)
    assert bench.bench_enabled() is False
    with pytest.raises(HTTPException) as refused:
        asyncio.run(bench._require_enabled())
    assert refused.value.status_code == 404
    monkeypatch.setenv("TCG_SCAN_BENCH_ENABLED", "true")
    assert bench.bench_enabled() is True
    assert asyncio.run(bench._require_enabled()) is None


@pytest.mark.parametrize("payload, ok", [
    ({"level": "PRINTING", "candidate_id": str(uuid4()), "picked_from": "CANDIDATES"}, True),
    ({"level": "CARD", "candidate_id": str(uuid4()), "picked_from": "CANDIDATES"}, True),
    ({"level": "PRINTING", "catalogue_id": str(uuid4()), "picked_from": "SEARCH"}, True),
    ({"level": "NOT_IN_CATALOGUE"}, True),
    ({"level": "CANT_TELL"}, True),
    ({"level": "PRINTING"}, False),                                                        # names nothing
    ({"level": "PRINTING", "candidate_id": str(uuid4())}, False),                          # no picked_from
    ({"level": "PRINTING", "candidate_id": str(uuid4()), "picked_from": "SEARCH"}, False),
    ({"level": "PRINTING", "catalogue_id": str(uuid4()), "picked_from": "CANDIDATES"}, False),
    ({"level": "PRINTING", "candidate_id": str(uuid4()), "catalogue_id": str(uuid4()), "picked_from": "SEARCH"}, False),
    ({"level": "CANT_TELL", "candidate_id": str(uuid4())}, False),
    ({"level": "NOT_IN_CATALOGUE", "picked_from": "SEARCH"}, False),
    ({"level": "PRINTING", "candidate_id": str(uuid4()), "picked_from": "CANDIDATES", "card_name": "x"}, False),
    ({"level": "PRINTING", "candidate_id": str(uuid4()), "picked_from": "CANDIDATES", "labelled_by": "x"}, False),
])
def test_label_shapes(payload, ok):
    body = {"run_id": str(uuid4()), "queue_reason": "UNLABELLED", "seconds_on_screen": 4.5, **payload}
    if ok:
        bench.BenchLabel(**body)
    else:
        with pytest.raises(ValidationError):
            bench.BenchLabel(**body)


def test_every_route_is_founder_only_and_never_cached():
    deps = [dep.dependency for dep in bench.router.dependencies]
    assert deps == [bench._require_enabled, require_platform_admin_request]   # switched off: 404 before anything
    paths = {route.path for route in bench.router.routes}
    assert paths == {"/api/v1/founder/scan-bench/queue", "/api/v1/founder/scan-bench/photo/{run_id}",
                     "/api/v1/founder/scan-bench/label", "/api/v1/founder/scan-bench/queue-extra",
                     "/api/v1/founder/scan-bench/withdraw", "/api/v1/founder/scan-bench/recheck-agreement", "/api/v1/founder/scan-bench/label-review",
                     "/api/v1/founder/scan-bench/label-review/results", "/api/v1/founder/scan-bench/printing-report",
                     "/api/v1/founder/scan-bench/candidate-image/{run_id}/{candidate_id}"}
    assert "no-store" in bench.NO_STORE["Cache-Control"]
    text = (APP / "scan_bench.py").read_text(encoding="utf-8")
    assert text.count("await require_platform_admin(connection)") == 11
    assert "signed_media_url" not in text and "presign" not in text   # the photo is streamed, never linked
    main = (APP / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(scan_bench_router)" in main


def test_migration_is_additive_append_only_and_separate_from_seller_feedback():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert not re.search(r"\bdrop\s+(table|function|column|policy|trigger|constraint|view)\b", body)
    assert "recognition_feedback" not in body
    assert "revoke update, delete, truncate on tcg.recognition_bench_labels from tcg_api" in body
    assert "revoke update, delete, truncate on tcg.recognition_bench_queue_extra from tcg_api" in body
    assert "new.labelled_by := tcg.current_user_id()" in body and "new.labelled_at := pg_catalog.now()" in body
    assert "for select to tcg_api using (tcg.is_platform_admin())" in body
    assert "level in ('printing', 'card', 'not_in_catalogue', 'cant_tell')" in body
    assert "insert into tcg.audit_events" in body


WITHDRAWN = ROOT / "database" / "migrations" / "20261209080000_scan_bench_withdrawn.sql"


def test_withdrawing_is_an_appended_row_and_the_current_view_ignores_it():
    sql = WITHDRAWN.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert not re.search(r"\bdrop\s+(table|function|column|policy|trigger|view)\b", body)
    assert "update tcg.recognition_bench_labels" not in body and "delete from" not in body
    assert "'withdrawn'" in body and "level <> 'withdrawn' or supersedes_label_id is not null" in body
    assert "where l.level <> 'withdrawn'" in body and "security_invoker = true" in body
    # the endpoint only ever appends a WITHDRAWN row that supersedes the caller's own current label
    assert "values ($1, 'WITHDRAWN', $2, $3, tcg.current_user_id())" in bench.WITHDRAW_SQL
    assert "labelled_by = tcg.current_user_id()" in bench.MY_CURRENT_SQL
    assert "recognition_bench_label_current" in bench.MY_CURRENT_SQL
    with pytest.raises(ValueError):
        bench.BenchWithdraw(run_id=uuid4(), level="CARD")   # names nothing else
    assert bench.BenchWithdraw(run_id=uuid4()).label_id is None


def test_back_and_undo_withdraw_on_the_server_and_a_picture_never_labels():
    js = PAGE.read_text(encoding="utf-8")
    assert "API}/withdraw" in js and "Withdraw my label" in js
    # step A: the picture opens the compare view; choosing is a separate button
    assert 'button("dr-bench-card-pic"' in js and 'button("dr-bench-card-choose"' in js
    assert 'button("dr-bench-card-row"' not in js
    assert "Train the scanner" in js and "dr-bench-more-entry" in js   # direct entry in More, founders only


def test_the_page_is_blind_never_auto_fills_and_streams_the_photo():
    js = PAGE.read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", js, flags=re.S)   # comments may say what is never shown
    for reason in ("RANK_BUG_8DEC", "CARDSIGHT_ASSISTED"):          # queue group codes, not answers
        code = code.replace(reason, "")
    for forbidden in ("rank", "score", "outcome", "selected_catalogue", "cardsight", "ai_observation", "innerHTML",
                      ".checked = true", "autofocus"):
        assert forbidden not in code.lower(), forbidden
    assert "/api/v1/founder/scan-bench/label" not in js or "API}/label" in js
    assert "Authorization: `Bearer ${auth}`" in js and "createObjectURL" in js and 'cache: "no-store"' in js
    for answer in ('level: "PRINTING"', 'level: "CARD"', 'level: "NOT_IN_CATALOGUE"', 'level: "CANT_TELL"'):
        assert answer in js
    assert "/api/v1/catalogue/search" in js       # a card not listed can be found
    assert "rather than guess" in js and "Right card, not sure which version" in js
    for words in ("Which card is it?", "Which version?", "None of these", "Can't tell from this photo",
                  "Not in our catalogue", "This one", "Undo", "Saved"):
        assert words in js, words
    # "9 to settle · 0 new" in plain words (Sunny, 11 Dec) with a progress bar
    assert "to settle · ${fresh} new" in js and '"All done"' in js and 'node("progress"' in js
    assert "Help train the scanner: we show you a photo you scanned, you tap the card it really is." in js
    assert 'node("details", "dr-bench-advanced")' in js           # the scan id box sits behind "Advanced"
    # the page's CSP (style-src 'self') blocks injected styles: never a <style> element or style attribute
    for forbidden in ('"style"', ".style.", "setattribute(\"style\"", "csstext", "insertrule"):
        assert forbidden not in code.lower(), forbidden
    assert "founder-scan-bench.css" in (APP / "static" / "owner.html").read_text(encoding="utf-8")
    assert "supersedes_label_id" in js            # Back replaces the last label, never edits it
    owner = (APP / "static" / "owner.html").read_text(encoding="utf-8")
    assert '/assets/founder-scan-bench.js?v=' in owner


# --- Printing labels on the bench (on read, never stored; TCG_PRINTING_LABELS_ENABLED) ---------------

def test_label_routes_are_off_unless_labels_are_switched_on():
    for route in bench.router.routes:
        deps = [d.dependency for d in route.dependencies]
        if "label-review" in route.path or "printing-report" in route.path:
            assert bench._require_labels in deps, route.path


def test_tiles_carry_the_label_only_when_one_was_worked_out():
    with_label = row("OP01-024", printing_label="Parallel (alt art)", label_class="PICTURE",
                     label_evidence=["suffix _p1"])
    groups = bench.neutral_groups([with_label, row("OP01-025")])
    assert groups[0]["printings"][0]["printing_label"] == "Parallel (alt art)"
    assert "printing_label" not in groups[1]["printings"][0]


@pytest.mark.asyncio
async def test_attaching_labels_never_breaks_the_tiles():
    class Broken:
        async def fetch(self, *args):
            raise RuntimeError("db busy")
    candidates = [row("OP01-024", label_provider="Punk Records", label_system="OP", label_language="English",
                      label_provider_id="OP01-024")]
    await bench._attach_labels(Broken(), candidates)
    assert "printing_label" not in candidates[0]


def test_review_summary_error_rate_per_class():
    rows = [{"sample_class": "TEXT", "verdict": "RIGHT", "n": 9}, {"sample_class": "TEXT", "verdict": "WRONG", "n": 1},
            {"sample_class": "SAME_ART", "verdict": "CANT_TELL", "n": 2}]
    out = bench.review_summary(rows)
    assert out["TEXT"]["error_rate"] == 0.1 and out["SAME_ART"]["error_rate"] is None
    assert out["ALL"] == {"RIGHT": 9, "WRONG": 1, "CANT_TELL": 2, "error_rate": 0.1}


def test_review_sample_is_fixed_balanced_and_read_only():
    sql = bench.REVIEW_SAMPLE_SQL.lower()
    assert "md5(" in sql and "partition by system_code" in sql
    assert "n <= 10" in sql and "then 8 else 7" in sql          # 20 text + 15 picture + 15 glance = 50
    for sql_text in (bench.REVIEW_SAMPLE_SQL, bench.REVIEW_GROUP_SQL, bench.REVIEW_RESULTS_SQL,
                     bench.PRINTING_REPORT_SQL):
        assert not re.search(r"\b(insert|update|delete)\b", sql_text.lower())


def test_review_labels_are_recomputed_on_the_server():
    model_fields = set(bench.LabelReview.model_fields)
    assert "labels_shown" not in model_fields and "reviewed_by" not in model_fields


def test_base_number_strips_set_prefix_and_variant_suffix():
    assert bench._base_number("OP06-007_p1") == "OP06-007"
    assert bench._base_number("583905:FB01-101_p3") == "FB01-101"


def test_label_review_migration_is_append_only_and_founders_only():
    sql = (ROOT / "database" / "migrations" / "20261208230000_printing_label_reviews.sql").read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert not re.search(r"\bdrop\s+(table|function|column|policy|trigger)\b", body)
    assert "revoke update, delete, truncate on tcg.printing_label_reviews from tcg_api" in body
    assert "new.reviewed_by := tcg.current_user_id()" in body
    assert "for insert to tcg_api with check (tcg.is_platform_admin())" in body
    assert "insert into tcg.audit_events" in body
