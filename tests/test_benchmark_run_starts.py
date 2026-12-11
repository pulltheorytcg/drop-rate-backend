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


# --- A run must also END (8 Dec 2026): recall run (a) crashed after ~12 minutes of work at `await pool.close()`,
# because the recall code had reused the name `pool` for a list of candidates, shadowing the database pool.

class _FakePool:
    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class _FakeConnection:
    def __init__(self, rows_for) -> None:
        self.rows_for = rows_for

    async def fetch(self, sql, *args):
        return self.rows_for(sql)

    async def fetchrow(self, sql, *args):
        rows = self.rows_for(sql)
        return rows[0] if rows else None

    async def fetchval(self, sql, *args):
        return None


def test_scan_bench_run_reaches_and_passes_its_teardown(monkeypatch):
    """A tiny fake dataset (one kept scan whose photo is unavailable): run() enters its scan loop, ends, closes the
    database pool exactly once and returns its report. Nothing here touches a database, a store or a reader."""
    import contextlib
    import types

    actor = "00000000-0000-4000-8000-0000000be0c1"
    owner = "00000000-0000-4000-8000-0000000be0c2"
    run_id = "00000000-0000-4000-8000-0000000be0c3"
    monkeypatch.setenv("TCG_BENCHMARK_ACTOR_USER_ID", actor)
    scan_bench = load("scan_bench")
    import app.access_control as access_control
    import app.db as db
    import app.free_number_reader as fr
    import app.recognition_benchmark_api as benchmark_api
    import app.recognition_free_path_benchmark as free_path
    import app.settings as settings_module
    import picture_benchmark_readonly as bench
    import recall_replay as rr

    pool = _FakePool()

    def rows_for(sql):
        if sql == bench.READ_SQL["own_owners"]:
            return [{"owner_id": owner}]
        if sql == bench.READ_SQL["photos"]:
            return [{"run_id": run_id, "kept_at": "2026-12-08T10:00:00Z", "object_key": "scans/e2e.jpg",
                     "sha256": "0" * 64, "size_bytes": 100}]
        if sql == rr.ANSWERS_SQL:
            return [{"run_id": run_id, "truth_system": "ONE_PIECE_CARD_GAME", "truth_number": "OP01-001",
                     "truth_name": "Roronoa Zoro", "truth_language": "English", "outcome": "CONFIRMED_TOP",
                     "label_provenance": "OUR_MODEL_SUGGESTION",
                     "selected_catalogue_id": "00000000-0000-4000-8000-0000000be0c4", "truth_provider_ids": []}]
        return []

    async def create_pool(*args, **kwargs):
        return pool

    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield _FakeConnection(rows_for)

    async def no_check(connection):
        return {"access_role": "PLATFORM_ADMIN"}

    async def no_prefixes(connection):
        return {}

    async def unavailable(*args, **kwargs):
        raise benchmark_api.PhotoUnavailable("PHOTO_GONE")

    monkeypatch.setattr(db, "create_pool", create_pool)
    monkeypatch.setattr(db, "user_connection", user_connection)
    monkeypatch.setattr(access_control, "require_platform_admin", no_check)
    monkeypatch.setattr(free_path, "allowed_owner_ids", lambda own, settings: own)
    monkeypatch.setattr(fr, "_prefixes", no_prefixes)
    monkeypatch.setattr(benchmark_api, "read_kept_photo_bytes", unavailable)
    monkeypatch.setattr(settings_module, "get_settings", lambda: types.SimpleNamespace())
    monkeypatch.setattr(rr, "_reader_service", lambda: types.SimpleNamespace(THREADS=1))
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=lambda **kwargs: object()))

    report = asyncio.run(scan_bench.run())
    assert pool.closed == 1, "the database pool is closed once, at the end"
    assert report["mode"] == "SCAN_BENCH" and "recall_dev" in report and "seconds" in report
    # The one scan is tier-A truth and reached the scan loop (its photo was unavailable), so the loop ran too.
    assert {k: report["truth"][k] for k in ("tier_a_scans", "excluded", "photo_failures")} == \
        {"tier_a_scans": 0, "excluded": {}, "photo_failures": {"PHOTO_GONE": 1}}


def _pool_rebound(function: ast.AST) -> list[str]:
    """A name bound to `await create_pool(...)` and assigned again in the same function: its close() at the end then
    closes something else (the 8 Dec crash)."""
    pools = {t.id for node in ast.walk(function) if isinstance(node, ast.Assign) and isinstance(node.value, ast.Await)
             and isinstance(node.value.value, ast.Call) and getattr(node.value.value.func, "id", "") == "create_pool"
             for t in node.targets if isinstance(t, ast.Name)}
    problems = []
    for node in ast.walk(function):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.For)) else []
        for target in targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name) and name.id in pools and not (
                        isinstance(node, ast.Assign) and isinstance(node.value, ast.Await)
                        and getattr(getattr(node.value.value, "func", None), "id", "") == "create_pool"):
                    problems.append(f"{name.id} reassigned on line {node.lineno}")
    return problems


@pytest.mark.parametrize("path", sorted(TOOLS.glob("*.py")), ids=lambda p: p.name)
def test_no_benchmark_function_reuses_its_database_pool_name(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    problems = [f"{node.name}: {p}" for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for p in _pool_rebound(node)]
    assert problems == []


def test_the_pool_check_catches_the_recall_crash():
    source = ("async def run():\n    pool = await create_pool(s)\n    for name in names:\n"
              "        pool = base + extra\n    await pool.close()\n")
    assert _pool_rebound(ast.parse(source).body[0]) == ["pool reassigned on line 4"]
