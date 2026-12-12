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
            "outcomes": {"free_reader/fr1-today": today}, "_vector": {"cands": cands, "text": top_number, "union_computed": True, "union": 0}}


def right_card(r, c):
    return c.get("number") == r["truth_number"]


def card_of(o):
    return o == "CORRECT"


GOOD_DEV = {"added_ms": {"agreement_top60_plus_read_only": {"p95": 120.0}},
            "variants": {"R7_k60_rules": {"candidates_outside_top_scored": 0, "R7c": {"points": [[60, 0.3, 0.05]] * 5}}}}


def today(r):
    return r["outcomes"]["free_reader/fr1-today"]


def dev_path_answers(rows):
    """The dev report's per-run R7c answers, as the dev path gives them (here: the same functions, on a copy)."""
    import copy
    dev = copy.deepcopy([r for r in rows if r["split"].startswith("dev")])
    _, per = vr.side_path(dev, recipes, right_card, today, card_of)
    return vr.as_report_form(per) if per is not None else {}


def run_it(rows, score_test, dev_report=None, answers=None):
    if dev_report is None:
        dev_report = {**GOOD_DEV, "variants": {"R7_k60_rules": {**GOOD_DEV["variants"]["R7_k60_rules"],
                                                                "R7c_per_run": answers or dev_path_answers(rows)}}}
    return vr.r7c_test_scoring(rows, recipes, right_card, today, card_of, wilson, score_test, dev_report, 1)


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
    assert t["R7c"] == {"answered": 10, "right": 10, "wrong": 0, "new_wrong_vs_today": 0, "right_ci95": [0.0, 1.0],
                        "wrong_ci95": [0.0, 1.0]}
    assert t["today"]["right"] == 3 and t["passed"] is True and t["scoring_number"] == 2
    assert not any(str(k).startswith("t") for k in out["dev_answers_at_point"]), "no test scan is listed"
    assert "t0" not in str(t)


def test_the_point_is_a_constant_never_fitted():
    tree = ast.parse((TOOLS / "vector_recipe.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "r7c_test_scoring")
    called = {getattr(c.func, "attr", getattr(c.func, "id", None)) for c in ast.walk(fn) if isinstance(c, ast.Call)}
    assert not called & {"fit", "cross_validate"}


def test_r7c_refuses_when_a_test_scan_has_no_vector_data():
    """11 Dec: the scoring-2 run had no vector data on any test scan, so R7c equalled today's reader. Never again."""
    rows = rows_set()
    for r in rows:
        if r["split"] == "test" and r["run"] == "t4":
            r.pop("_vector")
    out = run_it(rows, True)
    assert str(out["test"]).startswith("REFUSED: 1 of 10 test scans have no vector data")


def test_r7c_dev_self_check_needs_vector_data_on_every_dev_scan():
    rows = rows_set()
    rows[0].pop("_vector")
    out = run_it(rows, True)
    assert out["precondition"]["dev_every_scan_has_vector_data_and_union"] is False
    assert out["dev_facts"]["no_vector_data"] == 1
    assert str(out["test"]).startswith("REFUSED: the dev precondition")


def test_bench_runs_the_vector_first_stage_on_every_scan_not_only_dev():
    """The reader-nearest call and the union sit beside the dev flag, not under it (the scoring-2 run's cause)."""
    from pathlib import Path
    lines = (Path(__file__).resolve().parents[1] / "tools/picture_benchmark_readonly/scan_bench.py").read_text(
        encoding="utf-8").splitlines()
    flag = next(l for l in lines if l.strip().startswith("on_dev = "))
    call = next(l for l in lines if l.strip().startswith("status, near = await reader_post(") and "nearest" in "".join(
        lines[lines.index(l):lines.index(l) + 2]))
    store = next(l for l in lines if l.strip().startswith("vector_data[run_id] = "))
    indent = lambda l: len(l) - len(l.lstrip())  # noqa: E731
    assert indent(call) == indent(flag) and indent(store) == indent(flag) + 4


def test_refused_when_the_test_path_on_dev_differs_from_the_dev_path():
    rows = rows_set()
    answers = dev_path_answers(rows)
    answers["d3"] = ["SILENT", None]
    out = run_it(rows, True, answers=answers)
    assert out["precondition"]["test_path_on_dev_identical_to_dev_path"] is False
    assert out["precondition"]["test_path_vs_dev_path_differing_runs"] == ["d3"]
    assert out["precondition"]["dev_test_path_identical"] is False and out["precondition"]["dev_test_path_differences"] == 1
    assert str(out["test"]).startswith("REFUSED: the dev precondition")


def test_refused_when_the_dev_report_was_not_at_the_point_or_lacks_answers():
    rows = rows_set()
    other = {**GOOD_DEV, "variants": {"R7_k60_rules": {"candidates_outside_top_scored": 0,
                                                       "R7c": {"points": [[20, 0.3, 0.05]] * 5},
                                                       "R7c_per_run": dev_path_answers(rows)}}}
    assert str(run_it(rows, True, other)["test"]).startswith("REFUSED: the dev precondition")
    bare = {**GOOD_DEV}
    assert str(run_it(rows, True, bare)["test"]).startswith("REFUSED: the dev precondition")


def test_refused_when_a_union_was_not_computed():
    rows = rows_set()
    rows[-1]["_vector"]["union_computed"] = False
    out = run_it(rows, True)
    assert "1 no computed union" in out["test"] and out["test_facts"]["union_not_computed"] == 1
    assert "R7c" not in str(out["test"])


def test_scored_test_reports_counts_only():
    out = run_it(rows_set(), True)
    assert out["precondition"]["held"] is True and out["test"]["no_vector_data"] == 0
    assert out["precondition"]["dev_test_path_identical"] is True and out["precondition"]["dev_test_path_differences"] == 0
    assert set(out["test_facts"]) == {"scans", "no_vector_data", "union_not_computed", "union_nonempty"}
    assert "t1" not in str(out["test"]) and "t1" not in str(out["test_facts"])


def test_r7c_refuses_any_scoring_but_its_preregistered_number():
    rows = rows_set()
    out = vr.r7c_test_scoring(rows, recipes, right_card, lambda r: r["outcomes"]["free_reader/fr1-today"], card_of,
                              wilson, True, GOOD_DEV, 2)
    assert str(out["test"]).startswith("REFUSED") and "number 3" in out["test"]
