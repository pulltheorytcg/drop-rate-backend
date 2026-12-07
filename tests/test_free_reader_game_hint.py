"""Game hint for the free reader (7 Dec 2026): the valid-number snap kept to the game the number text names.

Replay of 7 Dec (run 24248231): a One Piece scan snapped to 005/80, a Pokemon number. The scan request
carries no game, and the paid reader's game must never be used (the free answer stays independent), so the
hint comes from the number text itself: a read whose set prefix belongs to one game names that game, and
reads of other games are dropped. Behind TCG_FREE_READER_GAME_HINT (off), measured by RECALL_REPLAY.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
GAMES = {"#FRACTION": ["POKEMON_TCG"], "OP12": ["ONE_PIECE_CARD_GAME"], "BT18": ["DRAGON_BALL_SUPER_MASTERS"],
         "P": ["DRAGON_BALL_SUPER_MASTERS", "ONE_PIECE_CARD_GAME"],
         "ST01": ["DRAGON_BALL_SUPER_FUSION_WORLD", "ONE_PIECE_CARD_GAME"]}


def test_shapes_of_reads():
    assert fr.number_kind("OP12-118") == "OP12" and fr.number_kind("005/80") == "#FRACTION"
    assert fr.number_kind("P-040") == "P" and fr.number_kind("hello") is None


def test_one_game_prefix_names_the_game_and_drops_other_games():
    kept, hint = fr.same_game(["OP12-118", "005/80"], GAMES)
    assert hint == "ONE_PIECE_CARD_GAME" and kept == ["OP12-118"]
    kept, hint = fr.same_game(["OP12-118", "P-040"], GAMES)
    assert kept == ["OP12-118", "P-040"]                       # a shared shape of that game stays


def test_no_hint_when_nothing_or_two_games_are_named():
    assert fr.same_game(["005/80"], GAMES) == (["005/80"], None)          # a fraction alone hints nothing
    assert fr.same_game(["P-040", "ST01-001"], GAMES) == (["P-040", "ST01-001"], None)
    assert fr.same_game(["OP12-118", "BT18-018"], GAMES)[1] is None         # two games: keep all


def test_the_record_with_and_without_the_hint():
    candidates = {"OP12-118": {"Jewelry Bonney"}, "005/80": {"ジャノビー"}}
    args = dict(strip_text="OP12-118 | 005/80", name_text="Jewelry Bonney", prefixes={"OP12": [3]},
                candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
    plain = fr.shadow_record(**args)
    hinted = fr.shadow_record(**args, games=GAMES)
    assert plain["game_hint"] is None and plain["game_hint_removed"] == 0
    assert hinted["game_hint"] == "ONE_PIECE_CARD_GAME" and hinted["game_hint_removed"] == 1
    assert "005/80" not in hinted["reads"] and hinted["snapped_number"] == "OP12-118"


def test_off_by_default_and_only_the_number_text_decides():
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert '_boolean("TCG_FREE_READER_GAME_HINT", False)' in source and "free_reader_game_hint: bool = False" in source
    reader = (ROOT / "backend/app/free_number_reader.py").read_text(encoding="utf-8")
    assert 'getattr(settings, "free_reader_game_hint", False)' in reader
    assert fr.GAMES_SQL.strip().lower().startswith("select") and "paid" not in fr.GAMES_SQL


def test_the_replay_reports_the_hint_side_by_side():
    spec = importlib.util.spec_from_file_location("recall_replay", ROOT / "tools/picture_benchmark_readonly/recall_replay.py")
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)
    rid = next(r for r in (f"run-{i}" for i in range(50)) if replay.held_out(r))
    plain = {"snapped_number": "005/80", "would_accept": False}
    hinted = {"snapped_number": "OP12-118", "would_accept": True, "game_hint": "ONE_PIECE_CARD_GAME", "game_hint_removed": 1}
    row = replay.hint_row(plain, hinted, {"truth_number": "OP12-118"}, rid)
    out = replay.hint_summary([row])["held_out"]
    assert out["wrong_snaps_removed"] == 1 and out["right_numbers_gained"] == 1 and out["right_numbers_lost"] == 0
    assert out["wrong_accepts_hinted"] == 0
    source = (ROOT / "tools/picture_benchmark_readonly/recall_replay.py").read_text(encoding="utf-8")
    assert '"game_hint": hint_summary(hint_rows)' in source
