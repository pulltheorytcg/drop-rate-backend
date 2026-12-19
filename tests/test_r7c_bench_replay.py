"""R7c live part 2 (12 Dec 2026), bench side: the bench's own test path and the live path give the same decisions.

The bench now imports its decision code from backend/app/r7c.py (one copy). What is still the bench's own is the way
it composes that code: variant_lists, side_path(top_scored_only=True) and r7c_fixed at registration v2. This test
replays the generated cases of tests/r7c_replay_cases.py through that composition and must give the golden decisions
(made by the scored files at c1c8389) and the live path's (r7c.answer). With R7C_REPLAY_DUMP set to a file the bench
wrote (BENCH_R7C_DUMP, dev scans only), the founders' own dev scans are replayed the same way, locally."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from app import r7c
from tests import r7c_replay_cases as rc

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))
import recipes  # noqa: E402
GOLDEN = json.loads((ROOT / "tests/fixtures/r7c_golden.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def vr_v2():
    """vector_recipe with registration v2 (it chooses at import from BENCH_R7C_REGISTRATION), a private copy."""
    old = os.environ.get("BENCH_R7C_REGISTRATION")
    os.environ["BENCH_R7C_REGISTRATION"] = "v2"
    try:
        spec = importlib.util.spec_from_file_location("vector_recipe_r7c_v2", TOOLS / "vector_recipe.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if old is None:
            os.environ.pop("BENCH_R7C_REGISTRATION", None)
        else:
            os.environ["BENCH_R7C_REGISTRATION"] = old
    assert module.R7C_POINT == r7c.POINT and module.R7C_RULES == r7c.RULES and module.R7C_LIST == r7c.LIST
    return module


def bench_decisions(vr, cases):
    rows = []
    for c in cases:
        memo = {}
        cands = vr.candidates(c["nearest"], c["url_rows"], c["text_cands"], c["text_sims"].get,
                              lambda cand, memo=memo, c=c: recipes.agreement(c["text"], cand, memo),
                              lambda cand: 1, c["union_rows"])
        rows.append({"run": c["run"], "today": c["today"],
                     "_vector": {"cands": cands, "text": c["text"], "union_computed": True, "union": len(c["union_rows"])}})
    facts, per = vr.side_path(rows, recipes, lambda r, ch: True, lambda r: "CORRECT" if r["today"] else "SILENT",
                              lambda o: o == "CORRECT", top_scored_only=True)
    assert per is not None, facts
    return {run: rc.decision_form(v[1]) for run, v in per.items()}


def live_decisions(cases):
    out = {}
    for c in cases:
        cands = r7c.candidates(c["nearest"], c["url_rows"], c["text_cands"], c["text_sims"].get,
                               r7c.live_agreement(c["text"]), lambda cand: 1, c["union_rows"])
        a = r7c.answer(c["today"], cands, c["text"])
        out[c["run"]] = "today" if a["by"] == "today" else rc.decision_form(a["card"])
    return out


def test_the_bench_uses_the_one_shared_copy(vr_v2):
    for name in ("agreement", "number_agreement", "name_agreement", "set_agreement", "r2_decide", "number_key", "card_key"):
        assert getattr(recipes, name) is getattr(r7c, name), name
    for name in ("candidates", "shortlist", "rescored", "rule_veto", "tail_score", "contradicted", "vote_game"):
        assert getattr(vr_v2, name) is getattr(r7c, name), name


def test_the_bench_path_gives_the_golden_decisions_and_the_live_path_agrees(vr_v2):
    cases = rc.cases()
    assert rc.digest(cases) == GOLDEN["inputs_sha256"]
    bench = bench_decisions(vr_v2, cases)
    assert bench == GOLDEN["top_scored_only"]
    assert live_decisions(cases) == bench


@pytest.mark.skipif(not os.getenv("R7C_REPLAY_DUMP"), reason="R7C_REPLAY_DUMP (a BENCH_R7C_DUMP file) not given")
def test_the_founders_dev_scans_replay_identically(vr_v2):
    scans = json.loads(Path(os.environ["R7C_REPLAY_DUMP"]).read_text(encoding="utf-8"))["scans"]
    assert scans, "the dump holds no dev scans"
    differ = sorted(run for run, d in bench_decisions(vr_v2, scans).items() if live_decisions(scans)[run] != d)
    assert differ == []
