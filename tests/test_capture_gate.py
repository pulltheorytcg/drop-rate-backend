"""The capture gate (7 Dec 2026, Fable step C): off by default, founder and listed test accounts only,
thresholds from the server, one bounded record per photo."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app import recognition_capture_quality as quality
from app import recognition_speed as speed

ROOT = Path(__file__).resolve().parents[1]


def test_off_by_default_and_none_for_the_scanner():
    from app.settings import Settings
    fields = Settings.model_fields if hasattr(Settings, "model_fields") else Settings.__dataclass_fields__
    assert "capture_gate_enabled" in fields
    assert speed.capture_gate_settings(SimpleNamespace(capture_gate_enabled=False)) is None
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert '_boolean("TCG_CAPTURE_GATE_ENABLED", False)' in source and "capture_gate_enabled: bool = False" in source


def test_the_thresholds_the_scanner_is_told():
    on = SimpleNamespace(capture_gate_enabled=True, capture_gate_bottom_min=0, capture_gate_guide_min=0,
                         capture_gate_relative_pct=90, capture_gate_window=6, capture_gate_zoom_pct=100, capture_gate_lens="virtual",
                         capture_gate_fill_max_pct=103, capture_gate_fill_min_pct=70, capture_gate_ready_ms=300,
                         capture_gate_auto_anyway_ms=4000)
    assert speed.capture_gate_settings(on) == {"bottom_min": 0, "guide_min": 0, "relative": 0.9, "window": 6, "zoom": 1.0,
                                               "lens": "virtual", "fill_max": 1.03, "fill_min": 0.7, "ready_ms": 300, "auto_anyway_ms": 4000}
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert "capture_gate_bottom_min: int = 0" in source and "capture_gate_guide_min: int = 0" in source


def test_only_founders_and_listed_test_owners_are_told():
    source = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    assert 'if scan_settings.get("capture_gate") and not await _capture_gate_scanner(request, _user, settings):' in source
    assert 'scan_settings["capture_gate"] = None' in source and "tcg.is_platform_admin()" in source
    assert "capture_gate_owner_ids" in source


def test_the_gate_record_is_kept_and_bounded():
    record = quality.CaptureQuality(checks_version="pq5", gate={"cue": "READY", "sharp_bottom": 151.3, "sharp_guide": 402.3,
                                                                 "fill": 0.935, "ready": True, "taken": "READY", "waited_ms": 1800})
    assert record.stored()["gate"]["taken"] == "READY"
    for bad in ({"cue": "SMILE"}, {"fill": 4.0}, {"taken": "LATER"}, {"waited_ms": -1}, {"extra": 1}):
        with pytest.raises(Exception):
            quality.CaptureQuality(checks_version="pq5", gate=bad)


def test_the_camera_lens_is_a_class_never_the_label_or_device_id():
    record = quality.CaptureQuality(checks_version="pq5", camera_lens="TRIPLE", lens_code="SELECTED", zoom_min=1.0)
    assert record.stored()["camera_lens"] == "TRIPLE"
    for bad in ({"camera_lens": "Back Triple Camera"}, {"lens_code": "MAYBE"}, {"camera_label": "x"}, {"device_id": "x"}):
        with pytest.raises(Exception):
            quality.CaptureQuality(checks_version="pq5", **bad)
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert 'capture_gate_lens: str = "default"' in source and "TCG_CAPTURE_GATE_LENS" in source
    assert 'minimum=100, maximum=400' in source
