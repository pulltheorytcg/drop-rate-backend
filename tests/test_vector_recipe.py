"""Recipe "vector shortlist" (11 Dec 2026): the reader's nearest shortlist into R2's decision; scan references are
RAISE-ONLY (lift a candidate already on the shortlist, never add one). Dev only."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))
import recipes  # noqa: E402
import scan_refs  # noqa: E402
import vector_recipe as vr  # noqa: E402


def agree_with(text):
    return lambda c: recipes.agreement(text, c)


URL_ROWS = {f"u{i}": {"card_number": f"OP01-{i:03d}", "name": f"Name{i}", "provider_id": f"p{i}", "image_url": f"u{i}"}
            for i in range(300)}


def test_candidates_keep_the_readers_order_add_text_ones_and_score_agreement():
    nearest = [{"url": "u5", "sim": 0.9}, {"url": "u7", "sim": 0.8}, {"url": "missing", "sim": 0.7}]
    text = [{"number": "OP01-009", "name": "Name9", "image_url": "u9"}, {"number": "OP01-005", "name": "Name5", "image_url": "u5"}]
    cands = vr.candidates(nearest, URL_ROWS, text, lambda url: 0.85, agree_with("OP01-009 Name9"))
    assert [c["image_url"] for c in cands] == ["u5", "u9", "u7"]
    assert [c["source"] for c in cands] == ["vector", "text", "vector"]
    assert cands[1]["agreement"]["score"] > cands[0]["agreement"]["score"]


def test_shortlist_depth_keeps_text_candidates():
    cands = [{"source": "vector", "vrank": i, "sim": 1 - i / 1000} for i in range(200)] + [{"source": "text", "vrank": None, "sim": 0.1}]
    assert len(vr.shortlist(cands, 60)) == 61 and len(vr.shortlist(cands, 200)) == 201


def test_raise_only_lifts_a_candidate_on_the_list_and_never_adds_one():
    def unit(*v):
        a = np.array(v, dtype=float)
        return a / np.linalg.norm(a)
    cands = [{"number": "OP01-001", "name": "A", "sim": 0.5, "source": "vector", "vrank": 0},
             {"number": "OP01-002", "name": "B", "sim": 0.4, "source": "vector", "vrank": 1}]
    refs = [{"number": "OP01-002", "name": "B", "vec": unit(1, 0)},      # B's scan: very like the photo
            {"number": "OP01-099", "name": "Z", "vec": unit(1, 0.01)}]   # a card not on the list: never added
    out = vr.raised(cands, unit(1, 0), refs, recipes.card_key, scan_refs._sim)
    assert [c["name"] for c in out] == ["B", "A"] and out[0]["raised"] and len(out) == 2


def test_report_cross_validates_each_variant_today_first_and_counts_worse_than_today():
    rows = []
    for i in range(10):
        right = f"OP01-{i:03d}"
        cands = [{"number": right, "name": f"Name{i}", "provider_id": f"p{i}", "image_url": f"u{i}", "sim": 0.9,
                  "vrank": 0, "source": "vector", "agreement": {"score": 0.9, "number": 1.0, "name": 0.6, "set": 0.0}},
                 {"number": "OP01-299", "name": "Other", "provider_id": "px", "image_url": "ux", "sim": 0.8,
                  "vrank": 1, "source": "vector", "agreement": {"score": 0.1, "number": 0.0, "name": 0.3, "set": 0.0}}]
        rows.append({"run": f"r{i}", "split": f"dev_fold_{i % 2}", "game": "ONE_PIECE_CARD_GAME",
                     "truth_number": right, "truth_name": f"Name{i}", "card": right,
                     "outcomes": {"free_reader/fr1-today": "RIGHT_CARD" if i < 3 else "SILENT"},
                     "_vector": {"ms": 150.0, "cands": cands}})

    def right_card(row, chosen):
        return chosen.get("number") == row["truth_number"]
    out = vr.report(rows, recipes, right_card, lambda r: r["outcomes"]["free_reader/fr1-today"],
                    lambda o: o.startswith("RIGHT"), lambda r: None, scan_refs, lambda r: r["card"])
    v = out["variants"]["R7_k60"]
    assert out["today"]["right"] == 3
    assert v["R7"]["total_held_out"]["right"] == 10 and v["R7"]["total_held_out"]["wrong"] == 0
    assert all(p is None or p[2] > 0 for p in v["R7"]["points"]), "R7 requires a margin over a different number"
    assert v["R7u"]["total_held_out"]["right"] == 10 and v["ceiling_card_in_shortlist"] == 10
    assert v["R7u_worse_than_today"] == {"new_wrong": 0, "lost_right": 0}
    assert v["R7c"]["total_held_out"]["right"] == 10 and v["R7c"]["R7_answers_where_today_answers_differently"] == []
    assert v["R7c"]["worse_than_today"] == {"new_wrong": 0, "lost_right": 0} and v["candidates_outside_top_scored"] == 0
    assert v["R7_by_game"]["ONE_PIECE_CARD_GAME"]["right"] == 10 and v["wrongs"]["R7"] == []
    g = out["variants"]["R7_k60_rules"]
    assert g["R7"]["total_held_out"]["wrong"] == 0 and g["vetoes_at_fitted_points"] is not None
    assert sum(v["R7_confirmed_by"]["ONE_PIECE_CARD_GAME"].values()) == 10
    assert set(out["variants"]) == set(vr.variants()) and out["added_ms"]["shortlist_reader_round_trip"]["p50"] == 150.0
    assert all("_vlists" not in r for r in rows)


def test_per_game_check_number_games_need_the_number_name_games_may_use_the_name():
    pokemon = {"system": "POKEMON_TCG", "agreement": {"number": 0.0, "name": 1.0}}
    one_piece = {"system": "ONE_PIECE_CARD_GAME", "agreement": {"number": 0.0, "name": 0.9}}
    assert not vr.per_game_ok(pokemon, None, 0.8, 0.9)
    assert vr.per_game_ok({**pokemon, "agreement": {"number": 0.8, "name": 0.0}}, None, 0.8, 0.9)
    assert vr.per_game_ok(one_piece, None, 0.8, 0.9) and not vr.per_game_ok(one_piece, None, 0.8, 1.0)
    assert not vr.per_game_ok({"agreement": {"number": 0.0, "name": 1.0}}, "DRAGON_BALL_SUPER_MASTERS", 0.6, 0.8)


def test_agreement_memo_gives_the_same_answers():
    text = "Charizard ex | 006/165 | MEW | Stage 2 Evolves from Charmeleon"
    memo = {}
    for cand in ({"number": "006/165", "name": "Charizard ex", "set_id": "MEW"}, {"number": "006/165", "name": "Charizard ex", "set_id": "sv3pt5"},
                 {"number": "199/165", "name": "Charizard ex", "set_id": "MEW"}, {"number": "004/165", "name": "Charmander", "set_id": "MEW"}):
        assert recipes.agreement(text, cand, memo) == recipes.agreement(text, cand)


def test_rule1_a_clean_full_number_vetoes_a_different_card():
    text = "7230 | 136/187豪 | 020#X305X-0 | 8d136/187健建"
    assert vr.contradicted(text, {"number": "020/187"}) and not vr.contradicted(text, {"number": "136/187"})
    assert not vr.contradicted("020#X305X-0 garbage", {"number": "020/187"}), "no clean full number: no veto"
    assert vr.contradicted("OP06-007 | Shanks", {"number": "OP06-012"})
    assert not vr.contradicted("OP06-0072 | Shanks", {"number": "OP06-012"}), "OP06-0072 is not a clean number"
    assert not vr.contradicted("136/187", {"number": "OP06-012"}), "a fraction never vetoes a prefixed number"


def test_rule2_a_read_with_stray_digits_after_the_full_number():
    text = "Shanks | OP06-0072"
    assert vr.tail_score(text, "OP06-007") == vr.TAIL_SCORE and vr.tail_score(text, "OP06-012") == 0.0
    cands = [{"number": "OP06-012", "name": "X", "agreement": {"score": 0.4, "number": 0.8, "name": 0.0, "set": 0.0}},
             {"number": "OP06-007", "name": "Shanks", "agreement": {"score": 0.475, "number": 0.25, "name": 1.0, "set": 0.0}}]
    out = vr.rescored(cands, text, recipes.WEIGHTS)
    assert out[1]["agreement"]["number"] == vr.TAIL_SCORE and out[1]["agreement"]["score"] > out[0]["agreement"]["score"]


def test_rule3_name_only_needs_a_unique_name_or_every_same_name_card_on_the_list():
    bonney = {"number": "OP08-105", "name": "Jewelry Bonney", "sim": 0.65, "name_numbers": 5,
              "agreement": {"number": 0.0, "name": 1.0}}
    assert not vr.name_only_ok(bonney, [bonney], 0.05)
    assert vr.name_only_ok({**bonney, "name_numbers": 1}, [bonney], 0.05)
    two = [{**bonney, "name_numbers": 2}, {"number": "OP12-118", "name": "Jewelry Bonney (118)", "sim": 0.5}]
    assert vr.name_only_ok(two[0], two, 0.05) and not vr.name_only_ok(two[0], two, 0.2)
    assert vr.base_name("Jewelry Bonney (118)") == vr.base_name("Jewelry Bonney")
    row = {"_vector": {"text": "JewelryBonney | Blocker"}}
    assert vr.rule_veto(row, bonney, [bonney], 0.05) == "name_only"


def test_rule4_union_candidates_join_only_with_the_rule_on():
    cands = vr.candidates([{"url": "u1", "sim": 0.9}], URL_ROWS, [], lambda url: 0.3, agree_with("OP01-005"),
                          union_rows=[{"number": "OP01-005", "name": "Name5", "image_url": "u5", "system_code": "ONE_PIECE_CARD_GAME"}])
    assert [c["source"] for c in cands] == ["vector", "union"]
    assert len(vr.shortlist(cands, 60)) == 1 and len(vr.shortlist(cands, 60, union=True)) == 2
    assert vr.lookup_forms("OP06-7") == "OP06-007" and vr.lookup_forms("136/187") == "136/187"
    known = {"jewelrybonney", "shanks"}
    assert vr.clean_name_lines("6000 | JewelryBonney | Blocker | Shanks | Shanks the Red", known.__contains__) == ["jewelrybonney", "shanks"]


def test_ablation_variants_switch_one_rule_off_each():
    assert vr.rules_of("R7_k60") == set() and vr.rules_of("R7_k60_rules") == {1, 2, 3, 4}
    assert vr.rules_of("R7_k200_rules_no3") == {1, 2, 4}
    assert vr._list_name("R7_k60_rules") == "vector_k60_u_t" and vr._list_name("R7_k60_rules_no4") == "vector_k60_t"
    assert vr._list_name("R7_k200_rules_no2") == "vector_k200_u" and vr._list_name("R7_k60") == "vector_k60"
