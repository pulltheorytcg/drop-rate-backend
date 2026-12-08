"""Live-speed check of the free reader (7 Dec 2026, after the phone test): pure parts and a faked run."""
from __future__ import annotations

import asyncio
import io
from pathlib import Path

from app import free_reader_speed_check as sc
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]


def test_schedule_sends_each_scans_frames_before_its_shutter_at_a_sellers_pace():
    events = sc.schedule(3, pace_s=9.0, frames=8, gap_s=0.4)
    scans = [(at, index) for at, kind, index in events if kind == "scan"]
    assert scans == [(3.2, 0), (12.2, 1), (21.2, 2)]
    frames = [at for at, kind, index in events if kind == "frame" and index == 1]
    assert len(frames) == 8 and frames[0] == 9.0 and frames[-1] == 11.8      # before shutter 1, after shutter 0
    assert [e[0] for e in events] == sorted(e[0] for e in events)
    assert sc.SCANS == 30 and sc.PACE_S == 9.0 and sc.FREE_READ_P95_LIMIT_MS == 6000.0 and sc.FRAME_P95_LIMIT_MS == 1000.0


def test_percentile_and_alert_rule():
    assert sc.percentile([], 0.95) is None
    assert sc.percentile(list(range(1, 21)), 0.95) == 19 and sc.percentile([5.0], 0.95) == 5.0
    assert sc.alert_due(4, 4) is False                # too few scans to judge
    assert sc.alert_due(33, 32) is True and sc.alert_due(30, 3) is False and sc.alert_due(30, 4) is True


def row(index, ms, *, accepted=True, number="OP01-001", right=True, error=None):
    return {"index": index, "ms": ms, "error": error, "would_accept": accepted, "accepted": accepted,
            "snapped_number": number if accepted else None, "right": right and accepted, "ms_ocr": ms / 2}


def test_verdict_passes_only_fast_error_free_and_same_answers_as_calm():
    calm = [row(i, 900) for i in range(20)]
    fast = [row(i, 1000 + i * 10) for i in range(20)]
    frames = [{"index": i, "ms": 300, "error": None} for i in range(40)]
    ok = sc.verdict(calm, fast, frames)
    assert ok["passes"] and ok["why"] == [] and ok["right_first_paced"] == 20 and ok["free_read_p95_ms"] == 1180
    ok_at_5s = sc.verdict(calm, [row(i, 5000) for i in range(20)], frames, paid_p50_ms=17000.0)
    assert ok_at_5s["passes"] and ok_at_5s["paid_read_p50_ms"] == 17000.0 and ok_at_5s["ocr_p95_ms"] == 2500
    slow = sc.verdict(calm, [row(i, 6500) for i in range(20)], frames)
    assert not slow["passes"] and "over 6000 ms" in slow["why"][0]
    slow_frames = sc.verdict(calm, fast, [{"index": i, "ms": 1200, "error": None} for i in range(40)])
    assert not slow_frames["passes"] and "frame p95 1200" in slow_frames["why"][0]
    errored = sc.verdict(calm, fast[:-1] + [row(19, 0, accepted=False, error="ReadTimeout")], frames)
    assert errored["scan_errors"] == 1 and errored["answer_mismatches"] == [19] and not errored["passes"]
    busy = sc.verdict(calm, fast, frames[:-1] + [{"index": 39, "ms": 5, "error": "BUSY"}])
    assert busy["frame_busy"] == 1 and not busy["passes"]
    differs = sc.verdict(calm, fast[:-1] + [row(19, 1000, number="OP01-002", right=False)], frames)
    assert differs["answer_mismatches"] == [19] and differs["wrong_first_paced"] == 1 and not differs["passes"]


def test_lock_follows_the_phones_vote_and_frames_say_why_not():
    def f(number=None, *, sure=False, error=None, cause=None):
        return {"number": number, "snap_distance": 0 if sure else 1, "confidence": 0.95 if sure else 0.5,
                "error": error, "cause": cause}
    assert sc.lock_of([f("A"), f(), f("A"), f("A")]) == {"locked": True, "number": "A", "best_agree": 3}
    assert sc.lock_of([f("A", sure=True), f("A", sure=True)])["locked"] is True        # two exact, confident
    assert sc.lock_of([f("A"), f(), f(), f(), f(), f("A"), f("A")])["locked"] is False  # only 5 frames count
    assert sc.lock_of([f(error="ReadTimeout")] * 8) == {"locked": False, "number": None, "best_agree": 0}
    reasons = sc.frame_reasons([f("A", sure=True), f(cause="NO_STRIP_TEXT"), f(error="BUSY"), f(error="ReadTimeout")])
    assert reasons == {"frames": 4, "answered": 2, "numbered": 1, "exact": 1, "errors": 1, "busy": 1,
                       "cause_NO_STRIP_TEXT": 1}
    paced = [{**row(0, 1000), "truth": "OP01-001"}, {**row(1, 1000), "truth": "OP01-002"}]
    frames = [{"index": 0, "order": k, "ms": 200, **f("OP01-001")} for k in range(3)] + \
             [{"index": 1, "order": k, "ms": 200, **f()} for k in range(3)]
    out = sc.verdict(paced, paced, frames)
    assert out["locks_formed"] == 1 and out["locks_right"] == 1 and out["lock_reasons"]["numbered"] == 3


def photo(width=630, height=880) -> bytes:
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (200, 200, 200)).save(buffer, "JPEG")
    return buffer.getvalue()


def test_the_frame_is_the_guide_boxs_number_band_as_a_jpeg():
    from PIL import Image
    frame = sc.strip_frame(photo(1200, 1600))
    assert sc.strip_frame(photo(1200, 1600), 0.02, 0.98) != b""
    with Image.open(io.BytesIO(frame)) as image:
        assert image.format == "JPEG" and image.width == sc.FRAME_WIDTH and image.height < image.width / 3


def test_a_faked_run_measures_both_passes_and_the_reader_without_touching_data():
    photos = [{"data": photo(), "truth": "OP01-00%d" % i, "game": "ONE_PIECE_CARD_GAME"} for i in range(4)]
    in_flight = {"now": 0, "peak": 0}

    async def free_read(data):
        in_flight["now"] += 1
        in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
        await asyncio.sleep(0.01)
        in_flight["now"] -= 1
        return {"would_accept": True, "snapped_number": "OP01-000", "ms_ocr": 5.0, "accepted_by": "NAME"}

    async def read_frame(data):
        return {"number": "OP01-000", "snap_distance": 0, "confidence": 0.95, "cause": None, "ms_ocr": 3.0}

    import itertools
    probes = itertools.chain([{"wall_s": 0, "cpu_s": 0, "rss_mb": 900}], itertools.repeat(
        {"wall_s": 10, "cpu_s": 8.0, "rss_mb": 1000, "rss_peak_mb": 1300, "in_flight": 0, "busy_refusals": 2}))

    async def probe():
        return next(probes)

    class Settings:
        ocr_picture_signal_enabled = True
        ocr_free_first_number_picture = True
        ocr_free_first_number_name = True
        ocr_free_first_variant_picture = False

    async def no_wait(_seconds):
        await asyncio.sleep(0)

    result = asyncio.run(sc.run_check(None, None, Settings(), photos=photos, pace_s=0.01, free_read=free_read,
                                      read_frame=read_frame, reader_probe=probe, sleep=no_wait))
    assert result["mode"] == "LIVE_SPEED_CHECK" and result["scans"] == 4 and result["frames"] == 4 * sc.FRAMES_PER_SCAN
    assert result["right_first_calm"] == 1 and result["right_first_paced"] == 1     # only photo 0 is OP01-000
    assert result["scan_errors"] == 0 and result["answer_mismatches"] == [] and result["passes"] is True
    assert result["branches_on"]["ocr_free_first_variant_picture"] is False
    assert result["reader"]["rss_peak_mb"] == 1300 and result["reader"]["busy_refusals"] == 2
    assert result["reader"]["cpu_avg_vcpu"] == 0.8
    assert result["by_game"]["ONE_PIECE_CARD_GAME"]["scans"] == 4
    assert result["locks_formed"] == 4 and result["locks_right"] == 1 and result["paid_read_p50_ms"] is None
    assert result["early_sheet"]["shown_early"] == 0                      # no pool and no early reader: nothing timed

    async def early(record):
        await asyncio.sleep(0.005)
        return {"card": {"number": record["snapped_number"], "name": "X"}, "printings": []}
    probes = itertools.chain([{"wall_s": 0, "cpu_s": 0, "rss_mb": 900}], itertools.repeat({"wall_s": 10, "cpu_s": 8.0}))
    timed = asyncio.run(sc.run_check(None, None, Settings(), photos=photos, pace_s=0.01, free_read=free_read,
                                     read_frame=read_frame, reader_probe=probe, sleep=no_wait, early=early))
    sheet = timed["early_sheet"]
    assert sheet["accepted"] == 4 and sheet["shown_early"] == 4 and sheet["first_card_p50_ms"] >= sheet["early_card_p95_ms"] > 0


def test_early_sheet_times_against_the_paid_read():
    rows = [{"accepted": True, "early_shown": True, "ms": 1000.0, "ms_early_card": 50.0},
            {"accepted": True, "early_shown": True, "ms": 3000.0, "ms_early_card": 100.0},
            {"accepted": True, "early_shown": False, "ms": 900.0}, {"accepted": False, "ms": 800.0}]
    out = sc.early_sheet_times(rows, 18000.0)
    assert out["accepted"] == 3 and out["shown_early"] == 2 and out["first_card_p50_ms"] == 1050.0
    assert out["first_card_p95_ms"] == 3100.0 and out["saved_p50_ms"] == 16950.0
    assert sc.early_sheet_times([], None)["first_card_p50_ms"] is None


def test_read_only_sql_founder_routes_and_the_watch_is_off_by_default():
    for sql in (sc.PHOTOS_SQL, sc.ANSWERS_SQL, sc.OWN_OWNERS_SQL, sc.ERROR_RATE_SQL, sc.LAST_SCAN_SQL, sc.PAID_P50_SQL):
        assert sql.strip().lower().startswith("select")
        assert not any(word in sql.lower().split() for word in ("insert", "update", "delete"))
    assert any(d.dependency is require_platform_admin_request for d in sc.router.dependencies)
    paths = {(route.path, tuple(sorted(route.methods))) for route in sc.router.routes}
    assert ("/api/v1/founder/recognition/free-reader-speed-check", ("GET",)) in paths
    assert ("/api/v1/founder/recognition/free-reader-speed-check", ("POST",)) in paths
    from app.settings import Settings
    assert Settings.__dataclass_fields__["free_reader_watch_enabled"].default is False
    assert 'free_reader_watch_enabled=_failsafe_boolean("TCG_FREE_READER_WATCH_ENABLED", False)' in (
        ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(free_reader_speed_check_router)" in main
    assert "if settings.free_reader_watch_enabled and settings.catalogue_maintenance_actor_user_id" in main
    assert "run_watch_loop(job_db, settings)" in main                     # background work on the job pool
    source = (ROOT / "backend/app/free_reader_speed_check.py").read_text(encoding="utf-8")
    assert "recognition_runs" not in source.split("ERROR_RATE_SQL")[0]       # no scan rows are made or read for photos
    assert 'storage.put_job_state, STATE_NAME' in source and "QUIET_S" in source


def test_the_result_says_where_the_free_read_time_goes():
    """Fable, 7 Dec 2026: OCR, picture downloads, the picture model and ORB, so the feature cache can be judged."""
    rows = [{"ms": 4000.0, "ms_ocr": 1000.0, "ms_picture": 2800.0, "ms_pick_fetch": 2000.0, "ms_pick_embed": 600.0,
             "ms_pick_orb": 150.0, "error": None},
            {"ms": 9.0, "ms_ocr": None, "ms_picture": None, "error": "ReadTimeout"}]
    out = sc.breakdown(rows)
    assert out["ocr"]["p95"] == 1000.0 and out["picture_downloads"]["p95"] == 2000.0 and out["picture_model"]["p95"] == 600.0
    assert out["orb"]["p95"] == 150.0 and out["rest"]["p95"] == 200.0 and out["ocr"]["scans"] == 1
    assert out["target_whole_p95_ms"] == 3000.0
    record_keys = (ROOT / "backend/app/free_number_reader.py").read_text(encoding="utf-8")
    assert '**{f"ms_pick_{part}": reply.get(f"ms_{part}") for part in ("fetch", "embed", "orb")}' in record_keys
    pick = (ROOT / "tools/ocr_reader/picture_pick.py").read_text(encoding="utf-8")
    assert '"ms_embed": round(spent["embed"] * 1000, 1)' in pick and '"ms_orb": round(spent["orb"] * 1000, 1)' in pick



def test_the_result_splits_reader_queue_from_inference_and_keeps_codes_and_per_scan_reasons():
    """7 Dec 2026: the 13:21 check said "reading p95 9.3 s" with 1.66 of 4 vCPU busy; the next run must say
    whether reads waited or worked, what the errors were, and why each lock did or did not form."""
    rows = [{**row(0, 4000), "ms_reader_wait": 2500.0, "ms_reader_work": 1400.0,
             "ms_cuts": {"strip": 600.0, "name": 300.0, "lower": 500.0}},
            {**row(1, 0, accepted=False, error="ReadTimeout"), "ms_reader_wait": None}]
    out = sc.breakdown(rows)
    assert out["reader_queue"]["p95"] == 2500.0 and out["reader_work"]["p95"] == 1400.0
    assert out["cut_strip"]["p95"] == 600.0 and out["cut_lower"]["p95"] == 500.0 and out["cut_name"]["p95"] == 300.0
    frames = [{"index": 0, "order": 0, "ms": 300, "error": None, "number": "OP01-001", "ms_reader_wait": 250.0},
              {"index": 1, "order": 0, "ms": 5, "error": "BUSY"}]
    verdict = sc.verdict(rows, rows, frames)
    assert verdict["error_codes"] == {"ReadTimeout": 1} and verdict["frame_error_codes"] == {"BUSY": 1}
    assert verdict["frame_queue_p95_ms"] == 250.0
    scan1 = verdict["per_scan"][1]
    assert scan1["error"] == "ReadTimeout" and scan1["frames"]["busy"] == 1 and scan1["lock"]["locked"] is False
    reader = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert '"lane_wait_ms": round(waited, 1), "lane_work_ms": round(worked, 1)' in reader
    assert 'counts["wait_ms_max"] = round(max(counts["wait_ms_max"], waited), 1)' in reader
    fr = (ROOT / "backend/app/free_number_reader.py").read_text(encoding="utf-8")
    assert '"ms_reader_wait": reply.get("lane_wait_ms")' in fr



def test_the_reader_timing_probe_is_founder_only_and_times_each_thread_count():
    paths = {(route.path, tuple(sorted(route.methods))) for route in sc.router.routes}
    assert ("/api/v1/founder/recognition/free-reader-speed-check/reader-timing", ("POST",)) in paths
    reader = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert '@api.post("/v1/timing")' in reader and "def timing_probe(image, thread_options=(1, 2, 4)" in reader
    assert '"cpu_max": read("/sys/fs/cgroup/cpu.max"), "cpu_stat": read("/sys/fs/cgroup/cpu.stat")' in reader
    timing = reader.split('@api.post("/v1/timing")')[1][:900]
    assert "key_ok(x_ocr_reader_key" in timing and '_timing["busy"]' in timing
