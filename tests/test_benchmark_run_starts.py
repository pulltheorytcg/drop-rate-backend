"""Benchmark modes must start (8 Dec 2026): SCAN_BENCH crashed 20 s into the job with UnboundLocalError because
run() used `ceiling` in its read check before the local `import ceiling` further down. These tests fail CI on that
class of fault instead of the benchmark job."""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "picture_benchmark_readonly"


def load(name: str):
    sys.path.insert(0, str(TOOLS))
    spec = importlib.util.spec_from_file_location(f"{name}_start_check", TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scan_bench_run_gets_past_its_imports_and_read_check(monkeypatch):
    """Without the actor variable, run() must reach its own "set the actor" stop: every import and the read-only
    check before it run first."""
    monkeypatch.delenv("TCG_BENCHMARK_ACTOR_USER_ID", raising=False)
    scan_bench = load("scan_bench")
    with pytest.raises(SystemExit, match="TCG_BENCHMARK_ACTOR_USER_ID"):
        asyncio.run(scan_bench.run())


def _used_before_local_import(function: ast.AST) -> list[str]:
    """Names a function imports locally but uses on an earlier line (Python then treats the name as a local
    that is not yet assigned: UnboundLocalError at run time)."""
    imported: dict[str, int] = {}
    for node in ast.walk(function):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = (alias.asname or alias.name).split(".")[0]
                imported[name] = min(imported.get(name, node.lineno), node.lineno)
    problems = []
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in imported:
            if node.lineno < imported[node.id]:
                problems.append(f"{node.id} used on line {node.lineno}, imported on line {imported[node.id]}")
    return problems


@pytest.mark.parametrize("path", sorted(TOOLS.glob("*.py")), ids=lambda p: p.name)
def test_no_benchmark_function_uses_a_name_before_its_local_import(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    problems = [f"{node.name}: {p}" for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for p in _used_before_local_import(node)]
    assert problems == []


def test_the_check_catches_the_scan_bench_fault():
    source = "async def run():\n    x = ceiling.GALLERY_SQL\n    import ceiling\n"
    assert _used_before_local_import(ast.parse(source).body[0]) == ["ceiling used on line 2, imported on line 3"]
