"""The scan bench (Plan 25 D2, 8 Dec 2026): truth tiers, outcome classes, scorecard and proposed splits."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/picture_benchmark_readonly"))
spec = importlib.util.spec_from_file_location("scan_bench", ROOT / "tools/picture_benchmark_readonly/scan_bench.py")
sb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb)
rr_spec = importlib.util.spec_from_file_location("recall_replay_sb", ROOT / "tools/picture_benchmark_readonly/recall_replay.py")
rr = importlib.util.module_from_spec(rr_spec)
rr_spec.loader.exec_module(rr)

TRUTH = {"truth_number": "OP06-119", "truth_name": "Sanji", "selected_catalogue_id": "cat-1",
         "truth_provider_ids": ["OP06-119_p1"], "truth_image_urls": ["https://x/p1.png"]}


def answer_row(**over):
    row = {"outcome": "CONFIRMED_TOP", "label_provenance": "OUR_MODEL_SUGGESTION", "selected_catalogue_id": "c",
           "truth_number": "OP01-001"}
    row.update(over)
    return row


def test_tier_a_follows_fables_rules():
    assert sb.tier_a_reason(answer_row(), {"created_at": "2026-12-06 10:00:00+00:00"}, True) is None
    assert sb.tier_a_reason(answer_row(), None, False) == "LABEL_POLICY"
    assert sb.tier_a_reason(answer_row(outcome="REJECTED_ALL"), None, True) == "NOT_SELLER_CONFIRMATION"
    assert sb.tier_a_reason(answer_row(), {"assist_provider": "cardsight"}, True) == "CARDSIGHT_ASSISTED"
    assert sb.tier_a_reason(answer_row(), {"created_at": "2026-12-08 13:07:53+00:00"}, True) == "RANK_BUG_WINDOW"
    assert sb.tier_a_reason(answer_row(), {"created_at": "2026-12-08 13:15:01+00:00"}, True) is None
    assert sb.tier_a_reason(answer_row(truth_number="bt18-043"), None, True) == "PRINTING_UNKNOWN"


def test_outcome_classes_at_card_and_printing_level():
    same = rr.same_number
    assert sb.classify(None, TRUTH, same) == "SILENT"
    assert sb.classify(sb.card_ref(number="OP06-118", name="Sanji"), TRUTH, same) == "WRONG"
    assert sb.classify(sb.card_ref(number="OP06-119", name="Zoro"), TRUTH, same) == "WRONG"
    assert sb.classify(sb.card_ref(number="OP06-119", name="Sanji", catalogue_id="cat-1"), TRUTH, same) == "CORRECT"
    assert sb.classify(sb.card_ref(number="OP06-119", name="Sanji", catalogue_id="cat-2"), TRUTH, same) == "RIGHT_CARD_WRONG_PRINTING"
    assert sb.classify(sb.card_ref(number="OP06-119", name="サンジ", provider_id="OP06-119_p1"), TRUTH, same) == "CORRECT"
    assert sb.classify(sb.card_ref(number="OP06-119", name="Sanji", printing_right=False, printing_known=True), TRUTH, same) \
        == "RIGHT_CARD_WRONG_PRINTING"
    assert sb.classify(sb.card_ref(number="OP06-119", name="Sanji"), TRUTH, same) == "RIGHT_CARD_PRINTING_OPEN"
    assert sb.names_match("Monkey.D.Luffy", "Monkey.D.Luffy (111) (Parallel)") is True and sb.names_match("A", "") is None


def rows():
    out = []
    for i, (free, paid, game) in enumerate([("CORRECT", "CORRECT", "OP"), ("SILENT", "RIGHT_CARD_WRONG_PRINTING", "OP"),
                                            ("WRONG", "CORRECT", "PKM"), ("RIGHT_CARD_PRINTING_OPEN", "WRONG", "PKM")]):
        out.append({"game": game, "language": "English", "photo_era": "current", "sharpness": float(i * 10),
                    "outcomes": {"free_reader/fr1-today": free, "paid_stored/v1": paid},
                    "ms": {"free_reader/fr1-today": 1000.0 + i, "paid_stored/v1": 3000.0}})
    return out


def test_scorecard_counts_both_levels_with_intervals_and_headline():
    card = sb.scorecard(rows(), ["free_reader/fr1-today", "paid_stored/v1"])
    free = card["all"]["free_reader/fr1-today"]
    assert free["card_right"] == 2 and free["printing_right"] == 1 and free["wrong"] == 1
    assert free["coverage"] == 0.75 and free["card_precision"] == round(2 / 3, 3) and free["card_right_ci95"][0] < 0.5
    assert card["all"]["paid_stored/v1"]["card_right"] == 3 and card["all"]["paid_stored/v1"]["printing_right"] == 2
    assert set(card["by_game"]) == {"OP", "PKM"} and set(card["by_sharpness"]) <= {"soft", "middle", "sharp", "unknown"}
    assert card["headline"]["right_card_first_no_paid_call"] == "2 of 4" and card["headline"]["wrong_under_limit"] is False
    assert sb.wilson(0, 0) is None and sb.wilson(10, 10)[1] == 1.0


def test_splits_keep_each_card_on_one_side_and_reach_the_test_minimum():
    scans = []
    for game, cards in (("OP", 30), ("PKM", 20), ("DBS", 10)):
        for c in range(cards):
            for copy in range(2):
                scans.append({"game": game, "selected_catalogue_id": f"{game}-{c}", "copy": copy})
    out = sb.propose_splits(scans, test_min=60, folds=5)
    assert out["frozen"] is False and out["test_scans"] >= 60 and out["dev_scans"] + out["test_scans"] == len(scans)
    sides = {}
    for s in scans:
        sides.setdefault(s["selected_catalogue_id"], set()).add(out["assignment"][sb.card_key(s)])
    assert all(len(v) == 1 for v in sides.values())
    assert all(out["by_game"][g].get("test", 0) > 0 for g in ("OP", "PKM", "DBS"))


def test_check_tables_split_combinations_availability_and_the_verified_tier():
    def row(outcome, combo, set_v, picture_v, verified):
        return {"outcomes": {"free_reader/fr1-today": outcome},
                "checks": {"free_reader/fr1-today": {"combination": combo, "verdicts": {"set": set_v, "picture": picture_v}},
                           "truth": {"combination": combo, "verified": verified}}}
    rows = [row("CORRECT", "5/5", "AGREE", "AGREE", True), row("RIGHT_CARD_WRONG_PRINTING", "4/5 (set unread)", "UNREAD", "AGREE", False),
            row("WRONG", "2/5 [number disagree]", "DISAGREE", "UNREAD", False)]
    out = sb.check_tables(rows, ["free_reader/fr1-today"])
    combos = out["by_combination"]["free_reader/fr1-today"]
    assert combos["5/5"] == {"CORRECT": 1} and combos["2/5 [number disagree]"] == {"WRONG": 1}
    avail = out["printing_by_availability"]["free_reader/fr1-today"]
    assert avail["set read, picture read"] == {"card_right": 1, "printing_correct": 1}
    assert avail["set unread, picture read"] == {"card_right": 1, "printing_correct": 0}
    assert out["five_check_verified_tier"]["scans"] == 1 and out["five_check_verified_tier"]["of_tier_a"] == 3


def test_details_split_into_feedback_timing_and_ranked_candidates():
    rows = [{"run_id": "r1", "feedback_at": "t", "assist_provider": None, "paid_ms": 9620.5, "rank": 2, "catalogue_id": None,
             "source_kind": "PROVIDER", "provider": "Punk Records", "provider_id": "p1", "hard_rejected": False,
             "number": "OP06-119", "name": "サンジ", "language": "Japanese", "image_url": None},
            {"run_id": "r1", "feedback_at": "t", "assist_provider": None, "paid_ms": 9620.5, "rank": 1, "catalogue_id": "c1",
             "source_kind": "CATALOGUE", "provider": None, "provider_id": None, "hard_rejected": False,
             "number": "OP06-119", "name": "Sanji", "language": "Japanese", "image_url": None},
            {"run_id": "r2", "feedback_at": None, "assist_provider": "cardsight", "paid_ms": None, "rank": None}]
    feedback, paid_ms, paid = sb.split_details(rows)
    assert [c["rank"] for c in paid["r1"]] == [1, 2] and paid["r1"][0]["catalogue_id"] == "c1" and "r2" not in paid
    assert feedback["r2"]["assist_provider"] == "cardsight" and paid_ms == {"r1": 9620.5, "r2": None}
    assert sb.DETAILS_SQL == "select * from tcg.benchmark_kept_scan_candidates($1::uuid[])"


def test_the_details_function_is_narrow_and_audited():
    sql = (ROOT / "database/migrations/20261208210000_benchmark_kept_scan_candidates.sql").read_text(encoding="utf-8").lower()
    assert "security definer" in sql and "set search_path to 'pg_catalog'" in sql and "tcg.is_platform_admin()" in sql
    assert "r.owner_id = any(p_owner_ids)" in sql and "cardinality(p_owner_ids) > 10" in sql and "k.deleted_at is null" in sql
    assert "benchmark_kept_scan_candidates_read" in sql and sql.count("insert into") == 1
    assert "update " not in sql and "delete from" not in sql and "object_key" not in sql and "owner_id," not in sql.split("returns table")[1].split("language plpgsql")[0]
    assert "revoke all on function tcg.benchmark_kept_scan_candidates(uuid[]) from public" in sql
