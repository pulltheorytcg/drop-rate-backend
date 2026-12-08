"""Scanner client telemetry and the busy message (video review 4 Dec 2026, item F)."""
import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import scanner_events as se

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261204230000_scanner_client_events.sql"


def batch(**extra):
    data = {"session": str(uuid4()), "device_class": "phone", "app_version": "scanner-20261204",
            "events": [{"event": "CAMERA_NO_FRAMES", "at_ms": 120000, "seconds": 5}]}
    data.update(extra)
    return data


def test_a_batch_is_a_fixed_list_of_events_with_no_ids_beyond_the_session():
    parsed = se.ScannerEventBatch(**batch())
    assert parsed.events[0].event == "CAMERA_NO_FRAMES"
    assert set(se.ScannerEventBatch.model_fields) == {"session", "device_class", "app_version", "events"}
    assert set(se.ScannerEvent.model_fields) == {"event", "at_ms", "reason", "seconds", "kind"}
    for bad in ({"events": [{"event": "USER_EMAIL", "at_ms": 1}]},
                {"events": [{"event": "THUMB_BLANK", "at_ms": 1, "kind": "selfie"}]},
                {"events": [{"event": "CAMERA_STOPPED", "at_ms": 1, "reason": "free text"}]},
                {"events": []}, {"events": [{"event": "CAMERA_STARTED", "at_ms": 1}] * 51},
                {"app_version": "has spaces and <script>"}, {"user_id": "x"}):
        with pytest.raises(ValidationError):
            se.ScannerEventBatch(**batch(**bad))


def test_the_table_keeps_no_images_or_user_ids_purges_after_30_days_and_founders_read():
    sql = MIGRATION.read_text(encoding="utf8").lower()
    every = chr(10).join(path.read_text(encoding="utf8").lower()
                      for path in sorted((ROOT / "database/migrations").glob("*.sql"))
                      if "scanner_client_events" in path.read_text(encoding="utf8"))
    assert "owner_id" not in sql and "user_id uuid" not in sql and "image_" not in sql
    assert "interval '30 days'" in sql and "security definer" in sql
    assert "for select using (tcg.is_platform_admin())" in sql
    assert "grant select, insert on tcg.scanner_client_events to tcg_api" in sql
    grants = json.loads((ROOT / "tests/fixtures/tcg_api_production_grants.json").read_text(encoding="utf8"))
    assert grants["tcg.scanner_client_events"] == "s i"
    for event in se.EVENTS:
        assert f"'{event.lower()}'" in every


def test_routes_insert_then_purge_and_the_summary_is_founder_only():
    source = (ROOT / "backend/app/scanner_events.py").read_text(encoding="utf8")
    assert 'await connection.fetchval("select tcg.purge_scanner_client_events()")' in source
    paths = {route.path: route for route in se.router.routes}
    assert set(paths) == {"/api/v1/scanner/events", "/api/v1/founder/scanner/events"}
    from app.access_control import require_platform_admin_request
    assert any(dep.dependency is require_platform_admin_request for dep in paths["/api/v1/founder/scanner/events"].dependencies)
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf8")
    assert "app.include_router(scanner_events_router)" in main


def test_the_scanner_says_busy_not_no_match_and_records_camera_events():
    js = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf8")
    assert 'item.guess = "Scanning busy · photo kept"' in js
    assert '/rate limit|quota|busy|paused|429/i' in js
    assert 'this.stopCamera("track_ended")' in js and 'this.stopCamera("page_hidden")' in js
    assert 'this.recordEvent("CAMERA_NO_FRAMES"' in js and 'this.recordEvent("THUMB_BLANK"' in js
    css = (ROOT / "backend/app/static/scanner-flow.css").read_text(encoding="utf8")
    assert "-webkit-line-clamp: 2" in css
