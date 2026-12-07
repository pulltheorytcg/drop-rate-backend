"""Reader load guard (phone test 7 Dec 2026): lanes with fixed slots, fast BUSY, threads from the CPU limit.

With one CPU, several scans in flight and the pre-read frames, every read queued past the API's 12 s
limit. Each lane now has a fixed number of slots; a read that cannot start within its lane's short wait
is refused at once (503 BUSY) and the API falls through to the paid answer. Pre-read frames have their
own lane, so they never wait behind whole-photo reads. The real load check is the live-speed check
(#1456) against the deployed reader; this models the guard with timed fake reads."""
from __future__ import annotations

import asyncio
import importlib.util
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ocr_reader_service_lanes", ROOT / "tools/ocr_reader/ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)


def blocking(seconds):
    def read(*_args):
        time.sleep(seconds)
        return 200, {"reads": {}}
    return read


def test_a_full_lane_refuses_at_once_and_other_lanes_are_not_held_up():
    async def scenario():
        lanes = service.Lanes({"scan": (2, 0.05), "pre_read": (1, 0.5), "pick": (1, 0.05)})
        began = time.perf_counter()
        scans = [asyncio.create_task(lanes.run("scan", blocking(0.4))) for _ in range(3)]
        await asyncio.sleep(0.01)
        frame = await lanes.run("pre_read", blocking(0.05))
        frame_s = time.perf_counter() - began
        results = await asyncio.gather(*scans)
        return results, frame, frame_s
    results, frame, frame_s = asyncio.run(scenario())
    statuses = sorted(status for status, _ in results)
    assert statuses == [200, 200, 503] and [p for s, p in results if s == 503][0]["error"] == "BUSY"
    assert frame[0] == 200 and frame_s < 0.3                     # the frame did not wait behind the scans
    stats = service.stats()
    assert stats["busy_refusals"] >= 1 and stats["in_flight"] == 0 and stats["cpus"] >= 1 and stats["threads"] >= 1


def test_three_scans_in_flight_with_frames_keep_frames_fast_and_scans_bounded():
    """N=3 scans in flight (1.2 s each, 2 slots, 1.5 s wait) plus a frame every 0.4 s (0.15 s each):
    every frame answers within 1 s, and no scan waits more than its lane's wait before it starts."""
    async def scenario():
        lanes = service.Lanes({"scan": (2, 1.5), "pre_read": (1, 0.3), "pick": (1, 1.0)})
        frame_times, scan_times = [], []

        async def scan(delay):
            await asyncio.sleep(delay)
            began = time.perf_counter()
            status, _ = await lanes.run("scan", blocking(1.2))
            scan_times.append((status, time.perf_counter() - began))

        async def frame(delay):
            await asyncio.sleep(delay)
            began = time.perf_counter()
            status, _ = await lanes.run("pre_read", blocking(0.15))
            frame_times.append((status, time.perf_counter() - began))
        await asyncio.gather(*[scan(d) for d in (0.0, 0.1, 0.2)], *[frame(0.4 * k) for k in range(8)])
        return frame_times, scan_times
    frames, scans = asyncio.run(scenario())
    assert all(status == 200 for status, _ in frames) and max(t for _, t in frames) < 1.0
    assert all(status == 200 for status, _ in scans) and max(t for _, t in scans) < 1.2 + 1.5 + 0.3


def test_lanes_threads_and_routes():
    assert service.lane_of({"lane": "pre_read"}) == "pre_read" and service.lane_of({"lane": "x"}) == "scan"
    assert service.lane_of(None) == "scan" and service.cpu_limit() >= 1
    source = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert 'await lanes.run(lane_of(body), handle_read' in source and 'await lanes.run("pick", handle_pick' in source
    assert '@api.get("/v1/stats")' in source and "key_ok(x_ocr_reader_key" in source.split('@api.get("/v1/stats")')[1][:400]
    pre = (ROOT / "backend/app/live_pre_read.py").read_text(encoding="utf-8")
    assert '"lane": "pre_read"' in pre
    pick = (ROOT / "tools/ocr_reader/picture_pick.py").read_text(encoding="utf-8")
    assert "os.cpu_count() or 2) - 1" not in pick and "options.inter_op_num_threads = 1" in pick
