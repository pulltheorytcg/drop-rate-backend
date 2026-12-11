"""The ONE pre-registered test scoring of R7c (Plan 25 D2, 11 Dec 2026): fixed point, never fitted; refused unless the
dev precondition holds in the same run; the test side reported in aggregate only; locked without the unlock."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))
import recipes  # noqa: E402
import vector_recipe as vr  # noqa: E402


def wilson(k, n):
    return None if not n else [0.0, 1.0]


def row(run, split, today, truth_number, top_number, top_score=0.9):
    cands = [{"number": top_number, "name": "N", "sim": 0.9, "vrank": 0, "source": "vector",
              "agreement": {"score": top_score, "number": 1.0, "name": 1.0, "set": 0.0}},
             {"number": "OP01-299", "name": "Other", "sim": 0.8, "vrank": 1, "source": "vector",
              "agreement": {"score": 0.1, "number": 0.0, "name": 0.0, "set": 0.0}}]
    return {"run": run, "split": split, "game": "ONE_PIECE_CARD_GAME", "truth_number": truth_number, "truth_name": "N",
            "outcomes": {"free_reader/fr1-today": today}, "_vector": {"cands": cands, "text": top_number}}


def right_card(r, c):
    return c.get("number") == r["truth_number"]


def card_of(o):
    return o == "CORRECT"


GOOD_DEV = {"added_ms": {"agreement_top60_plus_read_only": {"p95": 120.0}},
            "variants": {"R7_k60_rules": {"candidates_outside_top_scored": 0}}}


def run_it(rows, score_test, dev_report=GOOD_DEV):
    return vr.r7c_test_scoring(rows, recipes, right_card, lambda r: r["outcomes"]["free_reader/fr1-today"], card_of,
                               wilson, score_test, dev_report, 1)


def rows_set():
    dev = [row(f"d{i}", "dev_fold_0", "CORRECT" if i < 2 else "SILENT", f"OP01-{i:03d}", f"OP01-{i:03d}") for i in range(6)]
    test = [row(f"t{i}", "test", "CORRECT" if i < 3 else "SILENT", f"OP01-{i:03d}", f"OP01-{i:03d}") for i in range(10)]
    return dev + test


def test_locked_without_the_unlock_and_dev_precondition_always_reported():
    out = run_it(rows_set(), False)
    assert out["test"] == "locked" and out["precondition"]["held"] is True
    assert out["dev_at_point"]["R7c"]["right"] == 6 and out["preregistered"]["point"] == [60, 0.3, 0.05]


def test_refused_when_the_dev_precondition_fails_in_the_same_run():
    slow = {**GOOD_DEV, "added_ms": {"agreement_top60_plus_read_only": {"p95": 450.0}}}
    assert run_it(rows_set(), True, slow)["test"].startswith("REFUSED")
    rows = rows_set()
    rows[3] = row("d3", "dev_fold_0", "SILENT", "OP01-003", "OP01-777")      # a dev wrong at the point
    out = run_it(rows, True)
    assert out["precondition"]["r7c_dev_wrong_0"] is False and out["test"].startswith("REFUSED")


def test_scored_once_in_aggregate_with_todays_figure_and_the_pass_bar():
    out = run_it(rows_set(), True)
    t = out["test"]
    assert t["R7c"] == {"answered": 10, "right": 10, "wrong": 0, "right_ci95": [0.0, 1.0], "wrong_ci95": [0.0, 1.0]}
    assert t["today"]["right"] == 3 and t["passed"] is True and t["scoring_number"] == 2
    assert not any(str(k).startswith("t") for k in out["dev_answers_at_point"]), "no test scan is listed"
    assert "t0" not in str(t)


def test_the_point_is_a_constant_never_fitted():
    tree = ast.parse((TOOLS / "vector_recipe.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "r7c_test_scoring")
    called = {getattr(c.func, "attr", getattr(c.func, "id", None)) for c in ast.walk(fn) if isinstance(c, ast.Call)}
    assert not called & {"fit", "cross_validate"}


def test_r7c_refuses_any_scoring_but_its_preregistered_number():
    rows = rows_set()
    out = vr.r7c_test_scoring(rows, recipes, right_card, lambda r: r["outcomes"]["free_reader/fr1-today"], card_of,
                              wilson, True, GOOD_DEV, 2)
    assert str(out["test"]).startswith("REFUSED") and "number 3" in out["test"]
