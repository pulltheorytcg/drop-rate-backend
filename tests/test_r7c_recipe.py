"""R7c live part 2 (12 Dec 2026): the recipe in the backend makes exactly the decisions the scored bench code made.

The golden decisions (tests/fixtures/r7c_golden.json) were made by the bench's own files at the scored commit
c1c8389 (recipes.py, vector_recipe.py, registration v2), through the bench's test path with agreement scored only on
the reader's top 60 (vector_recipe.side_path(top_scored_only=True)), on the deterministic inputs of
tests/r7c_replay_cases.py. backend/app/r7c.py must give the same decision on every case, and every verbatim
definition must still be byte for byte the scored one. The bench imports these names from app.r7c (its own replay
test lives with the bench), so the two copies cannot drift."""
from __future__ import annotations

import ast
import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest

from app import r7c
from tests import r7c_replay_cases as rc

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests/fixtures/r7c_golden.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def cases():
    return rc.cases()


def live(case, score=None):
    """What the live path does with one scan's inputs: candidates with top-60 agreement, then today first."""
    cands = r7c.candidates(case["nearest"], case["url_rows"], case["text_cands"], case["text_sims"].get,
                           score or r7c.live_agreement(case["text"]), lambda c: 1, case["union_rows"])
    return r7c.answer(case["today"], cands, case["text"]), cands


def form(out):
    return "today" if out["by"] == "today" else rc.decision_form(out["card"])


def test_the_inputs_are_the_ones_the_golden_decisions_were_made_on(cases):
    assert GOLDEN["source_commit"] == r7c.SOURCE_COMMIT == "c1c8389" and GOLDEN["registration"] == r7c.REGISTRATION
    assert len(cases) == GOLDEN["cases"] == rc.CASES
    assert rc.digest(cases) == GOLDEN["inputs_sha256"], "the replay inputs changed: regenerate the golden from c1c8389"


def test_every_decision_matches_the_scored_bench_code(cases):
    differ = [c["run"] for c in cases if form(live(c)[0]) != GOLDEN["top_scored_only"][c["run"]]]
    assert differ == []


def test_the_cases_cover_every_branch(cases):
    kinds = Counter()
    for c in cases:
        out, _ = live(c)
        kinds[out["by"] or ("veto_" + out["veto"] if out["veto"] else "silent")] += 1
        if out["by"] == "r7c":
            kinds["source_" + out["card"]["source"]] += 1
            if "stray digits" in str((out["card"].get("why") or {}).get("number")):
                kinds["tail"] += 1
            if (out["card"].get("vrank") or 0) >= 60:
                kinds["below_top60"] += 1
    for kind in ("today", "r7c", "silent", "veto_contradiction", "veto_no_number", "source_vector", "source_text",
                 "source_union", "tail"):
        assert kinds[kind] > 0, (kind, dict(kinds))


def test_scoring_only_the_top_60_is_part_of_the_decision(cases):
    """Full scoring (every vector candidate) changes some of these decisions: the live rule must not be lost."""
    assert GOLDEN["full_scoring_differs"], "the cases must show the top-60 rule mattering"
    full = {}
    for c in cases:
        memo = {}
        out, _ = live(c, lambda cand, c=c, memo=memo: r7c.agreement(c["text"], cand, memo))
        full[c["run"]] = form(out)
    kept = [run for run in GOLDEN["full_scoring_differs"] if full[run] == GOLDEN["top_scored_only"][run]]
    assert kept == GOLDEN["full_scoring_differs"], "with every candidate scored, r7c_list still applies the top-60 rule"


def test_the_registration_is_the_one_scored():
    assert r7c.POINT == (200, 0.3, 0.05) and r7c.RULES == frozenset({1, 2, 4, 6})
    assert r7c.LIST == "vector_k200_u_t" and r7c.LIST_K == 200 and r7c.TOP_SCORED == 60
    assert r7c.WEIGHTS == {"number": 0.5, "name": 0.35, "set": 0.15}


def _segments(path: Path) -> dict[str, str]:
    source = path.read_text(encoding="utf-8")
    out = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Assign):
            target = node.targets[0]
            name = target.id if isinstance(target, ast.Name) else ",".join(e.id for e in target.elts)
        else:
            continue
        out[name] = ast.get_source_segment(source, node)
    return out


def test_every_verbatim_definition_is_byte_for_byte_the_scored_one():
    mine = _segments(ROOT / "backend/app/r7c.py")
    changed = [name for name, digest in GOLDEN["verbatim_sha256"].items()
               if hashlib.sha256(mine.get(name, "").encode("utf-8")).hexdigest()[:16] != digest]
    assert changed == []


def test_today_first_and_never_raises_on_empty_inputs():
    assert r7c.answer({"number": "OP06-007", "name": "Kyros"}, [], "") == {
        "by": "today", "card": {"number": "OP06-007", "name": "Kyros"}, "veto": None}
    assert r7c.answer(None, [], "") == {"by": None, "card": None, "veto": None}
    assert r7c.decide([], "OP06-007") == (None, None)


def test_the_module_is_pure():
    source = (ROOT / "backend/app/r7c.py").read_text(encoding="utf-8")
    for banned in ("import httpx", "asyncpg", "user_connection", "import time", "datetime", "os.environ", "getenv"):
        assert banned not in source, banned
