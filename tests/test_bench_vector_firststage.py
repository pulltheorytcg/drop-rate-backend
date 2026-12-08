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
    states = iter(["BUILDING", "READY", "READY"])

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
    out = asyncio.run(bench.build_reader_indexes(types.SimpleNamespace(), Connection(), ["ONE_PIECE_CARD_GAME", "POKEMON_TCG"]))
    assert out["ONE_PIECE_CARD_GAME"]["state"] == "READY" and out["ONE_PIECE_CARD_GAME"]["urls_sent"] == 3
    assert calls[0] == ("/v1/features/index", "ONE_PIECE_CARD_GAME", 3)
    assert ("/v1/features/index", "POKEMON_TCG", 3) in calls


def test_no_reader_configured_means_unavailable_not_an_error():
    bench = load()
    status, body = asyncio.run(bench.reader_post(types.SimpleNamespace(), "/v1/features/nearest", {"k": 20}))
    assert status == 0 and body == {"error": "READER_NOT_CONFIGURED"}
    import recall
    assert {"vector_k20", "vector_k60", "vector_k200"} <= set(recall.VARIANTS) and recall.VECTOR_KS == (20, 60, 200)
    assert bench.GALLERY_URLS_SQL.lstrip().lower().startswith("select ") and ";" not in bench.GALLERY_URLS_SQL
