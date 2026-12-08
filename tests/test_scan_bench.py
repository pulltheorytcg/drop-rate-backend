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
    assert printing_keys == {"candidate_id", "set_name", "rarity", "version", "language", "provider", "image_url"}


def test_duplicates_are_shown_once_and_only_https_pictures_pass():
    dup = row("OP01-024", provider_id="same")
    groups = bench.neutral_groups([dup, {**dup, "candidate_id": uuid4()}, row("OP01-025", image_url="http://x/y.png"),
                                   row("OP01-026", image_url="javascript:alert(1)")])
    assert len(groups[0]["printings"]) == 1
    assert [p["image_url"] for g in groups[1:] for p in g["printings"]] == [None, None]


def test_candidate_list_is_capped():
    groups = bench.neutral_groups([row(f"OP01-{i:03d}") for i in range(60)])
    assert sum(len(g["printings"]) for g in groups) == bench.MAX_CANDIDATES


def test_the_sql_never_reads_an_answer_rank_score_or_cardsight_output():
    candidates = bench.CANDIDATES_SQL.lower()
    for forbidden in ("rank", "score", "signals", "rejection", "hard_rejected", "ai_observation",
                      "identity_score", "retrieval_score", "visual_similarity"):
        assert forbidden not in candidates.replace("rank1", ""), forbidden
    assert "!~* 'cardsight|psa'" in candidates
    queue = bench.QUEUE_SQL.lower()
    # feedback only decides the group: its answer columns are never read
    for forbidden in ("selected_catalogue_id", "engine_top", "label_provenance", "notes", "ai_observation"):
        assert forbidden not in queue, forbidden
    for sql in (bench.QUEUE_SQL, bench.CANDIDATES_SQL, bench.INSERT_SQL, bench.EXTRA_SQL):
        assert not re.search(r"\b(update|delete)\b", sql.lower())
        assert "insert into tcg.recognition_feedback" not in sql.lower()


def test_queue_order_is_unlabelled_then_rank_bug_then_added_then_cardsight():
    sql = bench.QUEUE_SQL
    assert sql.index("'UNLABELLED','RANK_BUG_8DEC','FOUNDER_ADDED','CARDSIGHT_ASSISTED'") > 0
    assert "date '2026-12-08'" in sql and "assist_provider is not null" in sql
    assert bench.QUEUE_REASONS == ("UNLABELLED", "RANK_BUG_8DEC", "FOUNDER_ADDED", "CARDSIGHT_ASSISTED")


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
    assert any(dep.dependency is require_platform_admin_request for dep in bench.router.dependencies)
    paths = {route.path for route in bench.router.routes}
    assert paths == {"/api/v1/founder/scan-bench/queue", "/api/v1/founder/scan-bench/photo/{run_id}",
                     "/api/v1/founder/scan-bench/label", "/api/v1/founder/scan-bench/queue-extra"}
    assert "no-store" in bench.NO_STORE["Cache-Control"]
    text = (APP / "scan_bench.py").read_text(encoding="utf-8")
    assert text.count("await require_platform_admin(connection)") == 4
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


def test_the_page_is_blind_never_auto_fills_and_streams_the_photo():
    js = PAGE.read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", js, flags=re.S)   # comments may say what is never shown
    for forbidden in ("rank", "score", "outcome", "selected_catalogue", "cardsight", "ai_observation", "innerHTML",
                      ".checked = true", "autofocus"):
        assert forbidden not in code.lower(), forbidden
    assert "/api/v1/founder/scan-bench/label" not in js or "API}/label" in js
    assert "Authorization: `Bearer ${auth}`" in js and "createObjectURL" in js and 'cache: "no-store"' in js
    for answer in ('level: "PRINTING"', 'level: "CARD"', 'level: "NOT_IN_CATALOGUE"', 'level: "CANT_TELL"'):
        assert answer in js
    assert "/api/v1/catalogue/search" in js       # a card not listed can be found
    assert "supersedes_label_id" in js            # Back replaces the last label, never edits it
    owner = (APP / "static" / "owner.html").read_text(encoding="utf-8")
    assert '/assets/founder-scan-bench.js?v=' in owner
