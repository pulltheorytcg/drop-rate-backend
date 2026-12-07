"""Free-reader health (7 Dec 2026): UK-day windows, summary maths, read-only SQL, founder only."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from app import free_reader_health as frh
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]


def test_windows_follow_the_uk_calendar_in_summer_and_winter():
    summer = frh.windows(datetime(2026, 7, 10, 22, 30, tzinfo=timezone.utc))  # 23:30 BST on 10 Jul
    assert summer["today"][0] == datetime(2026, 7, 9, 23, 0, tzinfo=timezone.utc)
    assert summer["last_7_days"][0] == datetime(2026, 7, 3, 23, 0, tzinfo=timezone.utc)
    after_midnight = frh.windows(datetime(2026, 7, 10, 23, 30, tzinfo=timezone.utc))  # 00:30 BST on 11 Jul
    assert after_midnight["today"][0] == datetime(2026, 7, 10, 23, 0, tzinfo=timezone.utc)
    winter = frh.windows(datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc))
    assert winter["today"] == (datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc), datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc))
    assert winter["last_7_days"][0] == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    across_clock_change = frh.windows(datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc))  # BST ended 25 Oct
    assert across_clock_change["last_7_days"][0] == datetime(2026, 10, 20, 23, 0, tzinfo=timezone.utc)


def test_summary_counts_rate_and_live_not_recorded():
    row = {key: 0 for key in frh.COUNTS}
    row.update(scans=598, shadow_ran=107, free_answered=5, free_right_by_tap=4, free_wrong_by_tap=0,
               silence_causes={"UNREADABLE": 31})
    start, end = datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2026, 12, 7, tzinfo=timezone.utc)
    out = frh.summary(row, start, end)
    assert out["free_not_judged"] == 1 and out["free_right_rate"] == 1.0
    assert out["live_answered"] is None and "shadow" in out["live_note"]
    assert out["silence_causes"] == {"UNREADABLE": 31}
    empty = frh.summary({**{key: None for key in frh.COUNTS}, "silence_causes": None}, start, end)
    assert empty["scans"] == 0 and empty["free_right_rate"] is None and empty["silence_causes"] == {}


def test_sql_is_one_read_only_select_on_recognition_runs():
    sql = frh.HEALTH_SQL.lower()
    assert sql.strip().startswith("with runs as") and "tcg.recognition_runs" in sql
    for word in ("insert", "update", "delete", "merge", "truncate", "alter", "drop", "create", "grant"):
        assert not re.search(rf"\b{word}\b", sql), word
    for key in ("free_reader_shadow", "score_tap", "vision_telemetry", "would_accept", "agrees_with_paid"):
        assert key in sql


def test_route_is_founder_only_read_only_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in frh.router.dependencies)
    paths = {route.path for route in frh.router.routes}
    assert paths == {"/api/v1/founder/recognition/free-reader-health"}
    assert all(route.methods == {"GET"} for route in frh.router.routes)
    source = (ROOT / "backend/app/free_reader_health.py").read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source and "await require_platform_admin(connection)" in source
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(free_reader_health_router)" in main


def test_founders_page_loads_the_card():
    html = (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-free-reader.js?v=' in html
    assert "founder-free-reader.cjs" in (ROOT / "tests/ui/package.json").read_text(encoding="utf-8")
