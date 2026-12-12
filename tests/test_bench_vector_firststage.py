"""Bench first-stage experiment (9 Dec 2026): the reader's nearest index per game is built and waited for; with no
reader configured the variant is reported unavailable and nothing is called."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"


def load():
    sys.path.insert(0, str(TOOLS))
    spec = importlib.util.spec_from_file_location("scan_bench_vector", TOOLS / "scan_bench.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Connection:
    async def fetch(self, sql, game):
        return [{"image_url": f"https://lib/{game}/{i}.png"} for i in range(3)]


def test_indexes_are_built_one_game_at_a_time_and_waited_for(monkeypatch):
    bench = load()
    calls = []
    import itertools
    # 12 Dec: the step first reads the states (an index READY for the same pictures is kept), then polls.
    states = itertools.chain(["BUILDING", "BUILDING", "READY"], itertools.repeat("READY"))

    async def fake_post(settings, path, body, timeout=60.0):
        calls.append((path, None if body is None else body.get("name"), None if body is None else len(body["urls"])))
        if body is not None:
            return 202, {"accepted": len(body["urls"])}
        return 200, {"indexes": {"ONE_PIECE_CARD_GAME": {"state": next(states), "rows": 3, "missing": 0},
                                 "POKEMON_TCG": {"state": "READY", "rows": 3, "missing": 0}}}

    async def no_sleep(_):
        return None
    monkeypatch.setattr(bench, "reader_post", fake_post)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    urls = asyncio.run(bench.gallery_urls(Connection(), ["ONE_PIECE_CARD_GAME", "POKEMON_TCG"]))
    out = asyncio.run(bench.build_reader_indexes(types.SimpleNamespace(), urls))
    assert out["ONE_PIECE_CARD_GAME"]["state"] == "READY" and out["ONE_PIECE_CARD_GAME"]["urls_sent"] == 3
    posts = [c for c in calls if c[1] is not None]
    assert posts[0] == ("/v1/features/index", "ONE_PIECE_CARD_GAME", 3)
    assert ("/v1/features/index", "POKEMON_TCG", 3) in calls


def test_no_reader_configured_means_unavailable_not_an_error():
    bench = load()
    status, body = asyncio.run(bench.reader_post(types.SimpleNamespace(), "/v1/features/nearest", {"k": 20}))
    assert status == 0 and body == {"error": "READER_NOT_CONFIGURED"}
    import recall
    assert {"vector_k20", "vector_k60", "vector_k200"} <= set(recall.VARIANTS) and recall.VECTOR_KS == (20, 60, 200)
    assert bench.GALLERY_URLS_SQL.lstrip().lower().startswith("select ") and ";" not in bench.GALLERY_URLS_SQL


# 11 Dec crash: run() held a read-only transaction open while the reader built its index (minutes); the database ends a
# transaction idle for 10 s (idle_in_transaction_session_timeout), so the next read failed with "connection has been
# released back to the pool". Nothing slow may be awaited inside a database connection block in run().
SLOW = {"build_reader_indexes", "reader_post", "sleep", "_fetch_pictures", "read_kept_photo_bytes", "read_in_process",
        "read_image_scored", "embed", "straighten", "measure"}


def _called_name(node):
    func = node.func
    return func.attr if isinstance(func, __import__("ast").Attribute) else getattr(func, "id", None)


def test_run_never_waits_on_the_reader_or_a_sleep_inside_a_database_transaction():
    import ast
    tree = ast.parse((TOOLS / "scan_bench.py").read_text(encoding="utf-8"))
    run = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "run")
    offenders = []
    for block in ast.walk(run):
        if not isinstance(block, ast.AsyncWith):
            continue
        if not any(isinstance(item.context_expr, ast.Call) and _called_name(item.context_expr) == "user_connection"
                   for item in block.items):
            continue
        for node in ast.walk(ast.Module(body=block.body, type_ignores=[])):
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and _called_name(node.value) in SLOW:
                offenders.append((node.lineno, _called_name(node.value)))
    assert not offenders, f"slow awaits inside a database transaction: {offenders}"


def test_build_reader_indexes_takes_no_database_connection():
    import inspect
    bench = load()
    assert list(inspect.signature(bench.build_reader_indexes).parameters)[:2] == ["settings", "urls_by_game"]
