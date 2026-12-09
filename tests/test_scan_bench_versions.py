"""Scan bench: a card's other versions are offered and can be labelled (owner, 9 Dec 2026, "some of the right cards
don't even show up": the exact printing was among the scan's own candidates on 125 of 162 confirmed scans, its card
number on 151)."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import scan_bench as bench

ROOT = Path(__file__).resolve().parents[1]


def cand(number, provider_id, catalogue_id=None, system="ONE_PIECE_CARD_GAME"):
    return {"candidate_id": uuid4(), "catalogue_id": catalogue_id, "provider": "Punk Records", "provider_id": provider_id,
            "label_provider": "Punk Records", "label_provider_id": provider_id, "label_system": system,
            "game": "One Piece", "name": "Luffy", "card_number": number, "set_name": "Romance Dawn", "rarity": "L",
            "version": None, "language": "English", "image_url": "https://example.test/a.png"}


def test_other_versions_are_added_after_the_candidates_without_duplicates_and_only_of_the_scans_game():
    candidates = [cand("OP01-024", "OP01-024", catalogue_id="11111111-1111-4111-8111-111111111111")]
    cards = bench.neutral_groups(candidates)
    versions = {"OP01-024": [
        {"source_kind": "CATALOGUE", "catalogue_id": "11111111-1111-4111-8111-111111111111", "system_code": "ONE_PIECE_CARD_GAME"},
        {"source_kind": "CATALOGUE", "catalogue_id": "22222222-2222-4222-8222-222222222222", "system_code": "ONE_PIECE_CARD_GAME",
         "set_name": "Promotion card", "language": "English", "reference_image_path": "/api/v1/catalogue-browser/reference-image?x=1",
         "printing_label": "Promo"},
        {"source_kind": "REFERENCE", "provider": "Punk Records", "provider_id": "OP01-024", "system_code": "ONE_PIECE_CARD_GAME"},
        {"source_kind": "REFERENCE", "provider": "Punk Records", "provider_id": "OP01-024_p1", "system_code": "ONE_PIECE_CARD_GAME",
         "language": "English", "set_name": "Romance Dawn"},
        {"source_kind": "REFERENCE", "provider": "TCGdex", "provider_id": "xy-24", "system_code": "POKEMON_TCG"}]}
    out = bench.add_versions(cards, versions, candidates)
    printings = out[0]["printings"]
    assert printings[0]["candidate_id"] is not None, "the scan's own candidates come first"
    extra = printings[1:]
    assert [p["pkey"] for p in extra] == ["catalogue:22222222-2222-4222-8222-222222222222",
                                          "reference:Punk Records|ONE_PIECE_CARD_GAME|English|OP01-024_p1"]
    assert all(p["candidate_id"] is None and p["from_versions"] for p in extra)
    assert not any("xy-24" in p["pkey"] for p in extra), "another game's printing is never offered"
    ref = next(p for p in extra if p["pkey"].startswith("reference:"))
    assert ref["reference"] == {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                                "provider_id": "OP01-024_p1"}


def test_a_version_pick_names_a_catalogue_card_or_a_library_printing():
    run = uuid4()
    ref = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English", "provider_id": "OP01-024_p1"}
    ok = bench.BenchLabel(run_id=run, level="PRINTING", reference=ref, picked_from="VERSIONS", queue_reason="UNLABELLED")
    assert ok.reference.provider_id == "OP01-024_p1"
    bench.BenchLabel(run_id=run, level="CARD", catalogue_id=uuid4(), picked_from="VERSIONS", queue_reason="UNLABELLED")
    with pytest.raises(ValidationError):
        bench.BenchLabel(run_id=run, level="PRINTING", candidate_id=uuid4(), picked_from="VERSIONS", queue_reason="UNLABELLED")
    with pytest.raises(ValidationError):
        bench.BenchLabel(run_id=run, level="PRINTING", reference=ref, catalogue_id=uuid4(), picked_from="VERSIONS",
                         queue_reason="UNLABELLED")
    with pytest.raises(ValidationError):
        bench.BenchLabel(run_id=run, level="PRINTING", reference=ref, picked_from="SEARCH", queue_reason="UNLABELLED")
    with pytest.raises(ValidationError):
        bench.BenchLabel(run_id=run, level="CANT_TELL", reference=ref, queue_reason="UNLABELLED")


def test_the_migration_widens_only_the_two_checks():
    sql = (ROOT / "database/migrations/20261209070000_bench_versions_pick.sql").read_text(encoding="utf-8")
    body = sql.split("begin;")[1]
    assert "check (picked_from in ('CANDIDATES', 'SEARCH', 'VERSIONS'))" in body
    assert "or (provider is not null and provider_id is not null)" in body
    assert body.count("drop constraint") == 2 and "drop table" not in body and "grant" not in body.lower()
