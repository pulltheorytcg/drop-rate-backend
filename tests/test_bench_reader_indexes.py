"""The bench's reader index step (12 Dec 2026: 81a47af sat 3 h at ~1% CPU). A fake reader, no network."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"))
import scan_bench as sb  # noqa: E402

URLS = ["https://a.example/1.png", "https://a.example/2.png"]


def run(reader, games):
    async def post(settings, path, body, timeout=60.0):
        return reader(body)
    original = sb.reader_post
    sb.reader_post = post
    try:
        return asyncio.run(sb.build_reader_indexes(None, games, wait_s=5, poll_s=0.001))
    finally:
        sb.reader_post = original


def test_an_index_ready_for_the_same_pictures_is_kept():
    posts = []
    def reader(body):
        if body is not None:
            posts.append(body)
        return 200, {"indexes": {"OP": {"state": "READY", "urls": 2, "rows": 2, "missing": 0}}}
    out = run(reader, {"OP": URLS})
    assert out["OP"]["reused"] is True and posts == []


def test_busy_waits_for_the_running_build_then_starts():
    calls = {"n": 0, "started": False}
    def reader(body):
        if body is not None:
            if calls["n"] < 3:
                return 409, {"error": "BUSY"}
            calls["started"] = True
            return 202, {"accepted": 2}
        calls["n"] += 1
        other = {"state": "BUILDING" if calls["n"] < 3 else "READY", "rows": calls["n"], "urls": 9}
        mine = {"state": "READY", "urls": 2, "rows": 2} if calls["started"] else {}
        return 200, {"indexes": {"PK": other, **({"OP": mine} if mine else {})}}
    out = run(reader, {"OP": URLS})
    assert calls["started"] and out["OP"]["state"] == "READY"
    assert sb.indexes_ready(out, ["OP"])


def test_a_build_whose_rows_stop_moving_is_stalled_not_waited_on_for_30_minutes():
    original = sb.STALL_S
    sb.STALL_S = 0.01
    try:
        def reader(body):
            if body is not None:
                return 202, {"accepted": 2}
            return 200, {"indexes": {"OP": {"state": "BUILDING", "rows": 0, "urls": 2}}}
        out = run(reader, {"OP": URLS})
    finally:
        sb.STALL_S = original
    assert out["OP"]["state"] == "STALLED" and not sb.indexes_ready(out, ["OP"])
