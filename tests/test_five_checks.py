"""The owner's five checks (Plan 25 D2 addendum, 8 Dec 2026): pure parts."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("five_checks", ROOT / "tools/picture_benchmark_readonly/five_checks.py")
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)
rr_spec = importlib.util.spec_from_file_location("recall_replay_fc", ROOT / "tools/picture_benchmark_readonly/recall_replay.py")
rr = importlib.util.module_from_spec(rr_spec)
rr_spec.loader.exec_module(rr)


def test_number_and_name():
    assert fc.check_number(["BT18-043"], "BT18-043", rr.same_number)["verdict"] == fc.AGREE
    assert fc.check_number(["BT18-044"], "BT18-043", rr.same_number)["verdict"] == fc.DISAGREE
    assert fc.check_number([], "BT18-043", rr.same_number)["verdict"] == fc.UNREAD
    assert fc.check_name("MijorinNorthGalaxyWarrior | BT18-043UC", "Mijorin, North Galaxy Warrior", fr.name_agrees)["verdict"] == fc.AGREE
    # Not found is not a disagreement: only another card's name for the same number is.
    assert fc.check_name("Son Goku | BATTLE", "Mijorin, North Galaxy Warrior", fr.name_agrees)["verdict"] == fc.UNREAD
    rival = fc.check_name("Son Goku | BATTLE", "Mijorin, North Galaxy Warrior", fr.name_agrees, ["Son Goku"])
    assert rival["verdict"] == fc.DISAGREE and "Son Goku" in rival["evidence"]
    # A longer name that contains the printing's own name is not a rival (versions of one card).
    assert fc.check_name("Kaido | P-040", "Kaido", fr.name_agrees, ["Kaido (Event Pack Vol. 9)"])["verdict"] == fc.AGREE
    assert fc.check_name("Sanji | OP06-119", "サンジ", fr.name_agrees)["verdict"] == fc.UNREAD          # another script


def test_type_reads_kind_and_rarity_per_game():
    found = fc.check_type("CHARACTER | Sanji", "OP06-119 SR", "ONE_PIECE_CARD_GAME", "OP06-119", "SR", "Character")
    assert found["verdict"] == fc.AGREE
    assert fc.check_type("BATTLE", "BT18-043UC", "DRAGON_BALL_SUPER_MASTERS", "BT18-043", "SR", "BATTLE")["verdict"] == fc.DISAGREE
    # Rules text ("your Characters") is not the kind word; a library rarity name is normalised.
    assert fc.check_type("K.O. up to 1 of your opponent's Characters", "OP06-119 | SR", "ONE_PIECE_CARD_GAME", "OP06-119",
                         "Super Rare", "Event")["verdict"] == fc.AGREE
    assert fc.rarity_code("Super Rare") == "SR" and fc.rarity_code("uc") == "UC"
    assert fc.read_rarity("BT18-043UC | Auto", "BT18-043", fc.GAMES["DRAGON_BALL_SUPER_MASTERS"]["rarities"]) == "UC"
    assert fc.check_type("Trainer", "123/197", "POKEMON_TCG", "123/197", None, None)["verdict"] == fc.UNREAD


def test_set_by_prefix_total_and_code():
    op = "ONE_PIECE_CARD_GAME"
    assert fc.check_set(op, ["OP06-007"], "OP06-007", "OP06-007", "OP06", None)["verdict"] == fc.AGREE
    reprint = fc.check_set(op, ["OP06-007"], "OP06-007", "OP06-007", None, "PREMIUM BOOSTER vol.2 [PRB-02]")
    assert reprint["verdict"] == fc.UNREAD and "PRB02" in reprint["evidence"]
    assert fc.check_set(op, [], "", "OP06-007", "OP06", None)["verdict"] == fc.UNREAD
    pkm = "POKEMON_TCG"
    assert fc.check_set(pkm, ["211/197"], "211/197", "211/197", "sv3", None)["verdict"] == fc.AGREE
    assert fc.check_set(pkm, ["211/198"], "211/198", "211/197", "sv9", None)["verdict"] == fc.DISAGREE
    assert fc.set_code(None, "BOOSTER PACK -ROYAL BLOOD- [OP-10]") == "OP10"


def test_picture_check_needs_a_clear_lead_over_every_other_printing():
    scores = {"a": {"whole": 0.8, "art": 0.9}, "b": {"whole": 0.7, "art": 0.7}}
    assert fc.check_picture("a", scores)["verdict"] == fc.AGREE
    assert fc.check_picture("b", scores)["verdict"] == fc.DISAGREE
    close = {"a": {"whole": 0.8, "art": 0.80}, "b": {"whole": 0.8, "art": 0.78}}
    assert fc.check_picture("a", close)["verdict"] == fc.UNREAD
    assert fc.check_picture("x", scores)["verdict"] == fc.UNREAD
    assert fc.check_picture("a", {"a": {"whole": 0.7, "art": 0.7}})["verdict"] == fc.AGREE


def test_combination_and_verified_tier():
    agree = {"verdict": fc.AGREE, "evidence": ""}
    all_five = {n: dict(agree) for n in fc.CHECKS}
    all_five["picture"]["lead"] = 0.2
    assert fc.combination(all_five) == "5/5" and fc.five_check_verified(all_five)
    some = {**all_five, "set": {"verdict": fc.UNREAD, "evidence": ""}, "type": {"verdict": fc.DISAGREE, "evidence": ""}}
    assert fc.combination(some) == "3/5 (set unread) [type disagree]" and not fc.five_check_verified(some)


def test_names_are_compared_in_the_cards_own_language():
    assert fc.name_language_gap("Sanji", "Japanese") and fc.name_language_gap("サンジ", "English")
    assert not fc.name_language_gap("サンジ", "Japanese") and not fc.name_language_gap("Sanji", "English")
    gap = fc.check_name("Sanji | OP06-119", "Sanji", fr.name_agrees, language="Japanese")
    assert gap["verdict"] == fc.UNREAD and "catalogue gap" in gap["evidence"]
    latin_read = fc.check_name("Sanji | OP06-119", "サンジ", fr.name_agrees, language="Japanese")
    assert latin_read["verdict"] == fc.UNREAD and "no Japanese text" in latin_read["evidence"]
    assert fc.check_name("サンジ | OP06-119", "サンジ", fr.name_agrees, language="Japanese")["verdict"] == fc.AGREE
