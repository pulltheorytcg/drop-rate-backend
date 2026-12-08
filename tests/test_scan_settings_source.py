"""8 Dec 2026: a scanner that could not load GET /recognition/status says so (server side of scan-settings-source)."""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app import scanner_events as se
from app.recognition_capture_quality import ClientTiming

ROOT = Path(__file__).resolve().parents[1]
BASE = {"capture_to_request": 2, "request_to_response": 20000, "response_to_render": 8}


@pytest.mark.parametrize("source,status", [("server", None), ("defaults", 422), ("defaults", 0), ("pending", None)])
def test_every_scan_can_say_where_its_settings_came_from(source, status):
    timing = ClientTiming(**BASE, settings=source, settings_status=status).model_dump(mode="json")
    assert timing["settings"] == source and timing["settings_status"] == status


@pytest.mark.parametrize("bad", [{"settings": "guessed"}, {"settings_status": 700}, {"settings_status": -1}])
def test_nothing_else_is_accepted(bad):
    with pytest.raises(ValidationError):
        ClientTiming(**BASE, **bad)


def test_older_scanners_still_send_timing_without_it():
    assert ClientTiming(**BASE).settings is None


@pytest.mark.parametrize("reason", ["http_4xx", "http_5xx", "network"])
def test_the_scanner_event_records_the_failure(reason):
    event = se.ScannerEvent(event="SETTINGS_FAILED", at_ms=5, reason=reason)
    assert event.event == "SETTINGS_FAILED"


def test_the_database_accepts_the_new_event_and_reasons():
    sql = (ROOT / "database/migrations/20261209010000_scanner_settings_failed_event.sql").read_text(encoding="utf8")
    assert "'SETTINGS_FAILED'" in sql and all(f"'{r}'" in sql for r in ("http_4xx", "http_5xx", "network"))
    for kept in ("CAMERA_STARTED", "THUMB_BLANK", "page_hidden", "reopen"):     # nothing older is dropped
        assert f"'{kept}'" in sql
