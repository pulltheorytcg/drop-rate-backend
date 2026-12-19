"""Shortlist recall experiments (a) (Fable, 8 Dec 2026, second round): pure parts. Dev scans only in the bench."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))


def load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_recall_test", TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rc = load("recall")
sb = load("scan_bench")
rr = load("recall_replay")

LIB = {
    "a": {"system_code": "POKEMON_TCG", "provider_id": "sv1-1", "card_number": "1/198", "name": "Sprigatito", "image_url": "u/a"},
    "b": {"system_code": "ONE_PIECE_CARD_GAME", "provider_id": "OP06-119", "card_number": "OP06-119", "name": "Sanji", "image_url": "u/b"},
    "c": {"system_code": "ONE_PIECE_CARD_GAME", "provider_id": "OP06-119_p1", "card_number": "OP06-119", "name": "Sanji", "image_url": "u/c"},
    "d": {"system_code": "ONE_PIECE_CARD_GAME", "provider_id": "OP01-001", "card_number": "OP01-001", "name": "Zoro", "image_url": "u/d"},
    "e": {"system_code": "POKEMON_TCG", "provider_id": "sv1-2", "card_number": "2/198", "name": "Floragato", "image_url": "u/e"},
}
TRUTH = {"number": "OP06-119", "name": "Sanji", "ids": {"OP06-119_p1"}, "urls": set()}


def test_fragments_read_set_prefixes_totals_and_name_words():
    f = rc.fragments("OP06-119 SEC | 012/198 | Sanji the Cook", "Sanji")
    assert f["prefixes"] == {"OP06"} and f["totals"] == {"198"} and f["words"] == {"sanji"}
    assert rc.matches(LIB["b"], f) and rc.matches(LIB["a"], {"prefixes": set(), "totals": {"198"}, "words": set()})
    assert not rc.matches(LIB["d"], f)


def test_the_game_vote_and_whether_it_is_wrong():
    order = ["a", "e", "b", "c", "d"]
    assert rc.vote_game(order, LIB, k=2) == "POKEMON_TCG"
    built = rc.pools(order, LIB, [], {"prefixes": set(), "totals": set(), "words": set()}, "ONE_PIECE_CARD_GAME",
                     lambda ref: True)
    assert built["voted_game"] == "ONE_PIECE_CARD_GAME" and built["game_wrong"] is False    # 3 of the top 5 OP
    assert [r["provider_id"] for r in built["pools"]["game_truth"]] == ["OP06-119", "OP06-119_p1", "OP01-001"]
    assert built["pools"]["text_filter"] is None                      # nothing readable: no filter variant


def test_text_filter_and_boost_and_the_cheap_filter_for_larger_k():
    order = ["a", "e", "d", "b", "c"]
    frags = rc.fragments("OP06-119", "Sanji")
    built = rc.pools(order, LIB, [], frags, "ONE_PIECE_CARD_GAME", lambda ref: ref["name"] == "Sanji")
    assert [r["provider_id"] for r in built["pools"]["text_filter"]] == ["OP06-119", "OP06-119_p1"]
    assert [r["provider_id"] for r in built["pools"]["text_boost"]][:2] == ["OP06-119", "OP06-119_p1"]
    assert [r["provider_id"] for r in built["pools"]["k100"]] == ["OP06-119", "OP06-119_p1"]


def test_ranked_found_and_audit():
    sims = {"u/b": 0.9, "u/c": 0.5, "u/d": 0.7}
    top = rc.ranked([{**LIB[k], "number": LIB[k]["card_number"]} for k in "bcd"], lambda ref: sims.get(ref["image_url"]), top=2)
    assert [r["image_url"] for r in top] == ["u/b", "u/d"]
    assert rc.found(top, TRUTH, rr.same_number, sb.names_match) == (True, False)      # the card, not the parallel
    assert rc.audit(["a", "c"], LIB, TRUTH, {"base": (True, False)})["verdict"] == "vector_ranked_low"
    assert rc.audit(["a"], LIB, TRUTH, {})["verdict"] == "missing_from_gallery"
    assert rc.audit(["a", "c"], LIB, TRUTH, {"base": (True, True)})["verdict"] == "found_in_top20"
    assert rc.audit(["a"] * 70 + ["c"], LIB, TRUTH, {})["fingerprint_rank"] == 70
    assert rc.audit(["a"], LIB, {**TRUTH, "ids": set()}, {})["verdict"] == "truth_printing_unknown"


def test_report_by_game_and_for_parallels():
    def row(game, kind, card, printing, verdict):
        variants = {v: {"card": card, "printing": printing, "pool": 60} for v in rc.VARIANTS}
        return {"game": game, "card_kind": kind, "recall": {"variants": variants, "game_wrong": False,
                                                            "audit": {"verdict": verdict}}}
    out = rc.report([row("OP", "standard", True, True, "found_in_top20"), row("OP", "parallel / alt art", True, False, "vector_ranked_low"),
                     row("PK", "standard", False, False, "fingerprint_ranked_low"), {"game": "PK"}])
    assert out["scans"] == 3 and out["all"]["base"] == {"scans": 3, "card": 2, "printing": 1, "pool_p50": 60}
    assert out["by_game"]["OP"]["union"]["card"] == 2 and out["parallels"]["base"]["printing"] == 0
    assert out["audit_parallels"] == {"vector_ranked_low": 1} and out["game_vote"] == {"scans": 3, "wrong": 0}
