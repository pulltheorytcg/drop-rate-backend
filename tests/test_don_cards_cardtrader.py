"""One Piece DON!! cards from CardTrader into the card library (handover item 5, 6 Dec 2026)."""
from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

from app import don_cards_cardtrader as don
from app import reference_library
from app.access_control import require_platform_admin_request
from app.recognition_don_cards import only_don_rows

ROOT = Path(__file__).resolve().parents[1]


class FakeCardTrader:
    def __init__(self):
        self.calls = []

    async def list_games(self):
        return [{"id": 15, "name": "One Piece Card Game"}, {"id": 5, "name": "Pokemon"}]

    async def list_expansions(self):
        return [{"id": 3001, "game_id": 15, "name": "Egghead DON!! Pack", "released_at": "2025-03-01"},
                {"id": 3002, "game_id": 15, "name": "Romance Dawn"},
                {"id": 9000, "game_id": 5, "name": "Scarlet & Violet"}]

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(expansion_id)
        if expansion_id == 3001:
            return [
                {"id": 501, "expansion_id": 3001, "name": "DON!! Card", "version": "Egghead", "category_id": 1,
                 "image_url": "https://www.cardtrader.com/uploads/blueprints/image/501/don.jpg",
                 "fixed_properties": {"one_piece_language": "en"}},
                {"id": 502, "expansion_id": 3001, "name": "DON!! Card (Gold)", "category_id": 1,
                 "image_url": "https://www.cardtrader.com/uploads/blueprints/image/502/don.jpg",
                 "fixed_properties": {"one_piece_language": "jp"}},
                {"id": 503, "expansion_id": 3001, "name": "Monkey.D.Luffy", "category_id": 1},
            ]
        return [{"id": 601, "expansion_id": 3002, "name": "Roronoa Zoro", "category_id": 1}]


def test_only_don_blueprints_become_library_rows_with_rarity_don():
    expansion = {"id": 3001}
    row = don.don_row({"id": 501, "expansion_id": 3001, "name": "DON!!  Card", "version": "Egghead",
                       "fixed_properties": {"one_piece_language": "en"},
                       "image_url": "https://www.cardtrader.com/uploads/blueprints/image/501/don.jpg"}, expansion)
    assert row["name"] == "DON!! Card (Egghead)" and row["rarity"] == "DON!!" and row["language"] == "English"
    assert row["card_number"] == "" and row["finish"] == "Egghead" and row["image_url"].endswith("/501/don.jpg")
    assert row["evidence"]["card_type"] == "DON!!" and row["evidence"]["retrieval_only"] is True
    assert don.don_row({"id": 503, "name": "Monkey.D.Luffy"}, expansion) is None
    assert don.don_row({"id": "x", "name": "DON!! Card"}, expansion) is None
    assert don.don_row({"id": 7, "expansion_id": 999, "name": "DON!! Card"}, expansion) is None   # another set
    assert don.don_row({"id": 8, "name": "DON!! Card"}, expansion)["language"] == "Unknown"


def test_the_feed_reads_only_one_piece_expansions_and_groups_by_language():
    client = FakeCardTrader()
    original, don.PAUSE_S = don.PAUSE_S, 0
    try:
        groups = asyncio.run(don.collect(client))
    finally:
        don.PAUSE_S = original
    assert client.calls == [3001, 3002]                                  # never the Pokemon expansion
    assert [(record["set_id"], record["language"], len(rows)) for record, rows in groups] == [
        ("3001", "English", 1), ("3001", "Japanese", 1)]
    record = groups[0][0]
    assert record["provider"] == "CardTrader" and record["system_code"] == "ONE_PIECE_CARD_GAME"
    assert record["release_date"] == "2025-03-01" and record["name"] == "Egghead DON!! Pack"


def test_the_dry_run_counts_by_set_and_what_the_library_already_has():
    class Connection:
        async def fetch(self, sql, ids):
            assert "provider = 'CardTrader'" in sql and sorted(ids) == ["501", "502"]
            return [{"provider_id": "501"}]
    original, don.PAUSE_S = don.PAUSE_S, 0
    try:
        groups = asyncio.run(don.collect(FakeCardTrader()))
    finally:
        don.PAUSE_S = original
    counts = asyncio.run(don.report(Connection(), groups))
    assert (counts["don_cards"], counts["already_in_library"], counts["new"], counts["sets"]) == (2, 1, 1, 2)
    assert counts["by_language"] == {"English": 1, "Japanese": 1}
    english = counts["per_set"][0]
    assert english == {"set_id": "3001", "set": "Egghead DON!! Pack", "language": "English",
                       "release_date": "2025-03-01", "don_cards": 1, "already_in_library": 1, "new": 0,
                       "with_picture": 1, "examples": ["DON!! Card (Egghead)"]}


def test_founder_only_dry_run_by_default_and_apply_needs_the_confirmation():
    routes = {route.path: route for route in don.router.routes}
    report, apply = routes["/api/v1/founder/library/don-cards/report"], routes["/api/v1/founder/library/don-cards/apply"]
    assert report.methods == {"GET"} and apply.methods == {"POST"}
    for route in (report, apply):
        assert any(dep.call is require_platform_admin_request for dep in route.dependant.dependencies)
    assert "readonly_snapshot=True" in inspect.getsource(don.don_cards_report)
    assert don.DonApply.model_fields["confirm"].annotation.__args__ == ("ADD_DON_CARDS",)
    assert "save_reference_set" in inspect.getsource(don.don_cards_apply)
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(don_cards_cardtrader_router)" in main


def test_a_don_scan_now_reaches_the_library_rows_and_keeps_only_them():
    from app.recognition_vision import RecognitionObservation
    captured = {}

    class Connection:
        async def fetch(self, sql, *args):
            captured["sql"], captured["args"] = sql, args
            return []

    base = dict(game="One Piece", game_confidence=0.9, language="English", language_confidence=0.9,
                name_guess="DON!!", name_confidence=0.9, set_name_guess="", set_name_confidence=0,
                card_number="", card_number_confidence=0, cost=None, cost_confidence=0, power=None,
                power_confidence=0, colors=[], colors_confidence=0, attributes=[], attributes_confidence=0,
                traits=[], traits_confidence=0, effect_text="", effect_confidence=0, rarity_text="",
                rarity_confidence=0, card_type_text="DON!! Card", card_type_confidence=0.9,
                art_treatment_text="", art_treatment_confidence=0, finish_text="", finish_confidence=0,
                visible_markers=[], ocr_lines=[], image_quality="GOOD", counterfeit_concerns=[], notes=[])
    asyncio.run(reference_library.reference_candidates(Connection(), RecognitionObservation.model_validate(base)))
    assert "or ($9 and c.rarity='DON!!')" in captured["sql"] and captured["args"][-1] is True
    other = dict(base, name_guess="Nami", card_type_text="CHARACTER", card_number="OP01-016")
    asyncio.run(reference_library.reference_candidates(Connection(), RecognitionObservation.model_validate(other)))
    assert captured["args"][-1] is False
    rows = [{"name": "DON!! Card (Egghead)", "rarity": "DON!!"}, {"name": "Nami", "rarity": "C"}]
    assert only_don_rows(RecognitionObservation.model_validate(base), rows) == rows[:1]


def test_a_set_named_for_one_language_gives_its_don_cards_that_language():
    chinese = {"id": 4001, "name": "Chinese Exclusives"}
    assert don.don_row({"id": 9, "name": "DON!! Card"}, chinese)["language"] == "Chinese"
    assert don.set_language({"name": "Japanese Promos"}) == "Japanese"
    # Ordinary sets stay Unknown: the language is chosen per copy on CardTrader.
    assert don.set_language({"name": "Romance Dawn"}) == "Unknown"
    assert don.set_language({"name": "Chinese and Japanese Mix"}) == "Unknown"
    # A blueprint that names its own language keeps it.
    blueprint = {"id": 10, "name": "DON!! Card", "properties_hash": {"one_piece_language": "en"}}
    assert don.don_row(blueprint, chinese)["language"] == "English"
