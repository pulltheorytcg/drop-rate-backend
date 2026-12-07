"""Fail-safe settings (7 Dec 2026, capture trial): five hand changes on Railway must never stop the API.

Every setting added for the free reader, the capture trial and today's owner switches falls back to its
default, with a warning naming the variable, when its value is malformed or out of range; a valid value
reads exactly as before."""
from __future__ import annotations

import logging

import pytest

from app import settings as settings_module
from app.settings import Settings
from test_capture_stage_one import base_env

# variable -> (Settings field, default, a valid non-default value as typed, its parsed value, malformed values)
SWITCHES = {
    "TCG_CAPTURE_GATE_ENABLED": "capture_gate_enabled", "TCG_PAID_PICTURE_CHECK_ENABLED": "paid_picture_check_enabled",
    "TCG_OCR_PICTURE_ONE_CARD_VERSIONS": "ocr_picture_one_card_versions",
    "TCG_KOREAN_COLLECTION_ENABLED": "korean_collection_enabled", "TCG_FREE_READER_WATCH_ENABLED": "free_reader_watch_enabled",
    "TCG_ASKING_WIDE_STOCK_ENABLED": "asking_wide_stock_enabled",
    "TCG_FREE_FIRST_NUMBER_PICTURE": "ocr_free_first_number_picture", "TCG_FREE_FIRST_NUMBER_NAME": "ocr_free_first_number_name",
    "TCG_FREE_FIRST_VARIANT_PICTURE": "ocr_free_first_variant_picture",
    "TCG_OCR_PICTURE_SIGNAL_ENABLED": "ocr_picture_signal_enabled", "TCG_LIVE_PRE_READ_ENABLED": "live_pre_read_enabled",
}
NUMBERS = {
    "TCG_CAPTURE_GATE_BOTTOM_MIN": ("capture_gate_bottom_min", 0, "120"),
    "TCG_CAPTURE_GATE_GUIDE_MIN": ("capture_gate_guide_min", 0, "230"),
    "TCG_CAPTURE_GATE_RELATIVE_PCT": ("capture_gate_relative_pct", 90, "85"),
    "TCG_CAPTURE_GATE_WINDOW": ("capture_gate_window", 6, "8"),
    "TCG_CAPTURE_GATE_ZOOM_PCT": ("capture_gate_zoom_pct", 200, "300"),
    "TCG_CAPTURE_GATE_FILL_MAX_PCT": ("capture_gate_fill_max_pct", 103, "105"),
    "TCG_CAPTURE_GATE_FILL_MIN_PCT": ("capture_gate_fill_min_pct", 70, "65"),
    "TCG_CAPTURE_GATE_READY_MS": ("capture_gate_ready_ms", 300, "500"),
    "TCG_CAPTURE_GATE_AUTO_ANYWAY_MS": ("capture_gate_auto_anyway_ms", 4000, "5000"),
    "TCG_PAID_PICTURE_VERSION_MARGIN_BPS": ("paid_picture_version_margin_bps", 300, "400"),
    "TCG_OCR_PICTURE_MARGIN_BPS": ("ocr_picture_margin_bps", 800, "900"),
    "TCG_OCR_PICTURE_FLOOR_BPS": ("ocr_picture_floor_bps", 5000, "6000"),
}


def load(monkeypatch, **env):
    base_env(monkeypatch)
    for name in [*SWITCHES, *NUMBERS, "TCG_CAPTURE_GATE_LENS"]:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings.from_env()


@pytest.mark.parametrize("name", list(SWITCHES))
@pytest.mark.parametrize("bad", ["ture", "enabled", "2"])
def test_a_malformed_switch_is_off_with_a_warning(monkeypatch, caplog, name, bad):
    with caplog.at_level(logging.WARNING):
        loaded = load(monkeypatch, **{name: bad})
    assert getattr(loaded, SWITCHES[name]) is False
    assert any(f"name={name}" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("name", list(SWITCHES))
@pytest.mark.parametrize("good,expected", [("true", True), (" ON ", True), ("false", False), ("", False)])
def test_a_valid_switch_reads_as_before(monkeypatch, caplog, name, good, expected):
    with caplog.at_level(logging.WARNING):
        loaded = load(monkeypatch, **{name: good})
    assert getattr(loaded, SWITCHES[name]) is expected
    assert not [r for r in caplog.records if "SETTING_INVALID_FALLBACK" in r.getMessage()]


@pytest.mark.parametrize("name", list(NUMBERS))
@pytest.mark.parametrize("bad", ["3x", "3.0", "99999", "-5", "abc"])
def test_a_malformed_or_out_of_range_number_is_its_default_with_a_warning(monkeypatch, caplog, name, bad):
    field, default, _ = NUMBERS[name]
    with caplog.at_level(logging.WARNING):
        loaded = load(monkeypatch, **{name: bad})
    assert getattr(loaded, field) == default
    assert any(f"name={name}" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("name", list(NUMBERS))
def test_a_valid_number_reads_as_before(monkeypatch, caplog, name):
    field, default, good = NUMBERS[name]
    with caplog.at_level(logging.WARNING):
        assert getattr(load(monkeypatch, **{name: good}), field) == int(good)
        assert getattr(load(monkeypatch), field) == default
    assert not [r for r in caplog.records if "SETTING_INVALID_FALLBACK" in r.getMessage()]


def test_the_lens_falls_back_with_a_warning_and_reads_valid_words_as_before(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        assert load(monkeypatch, TCG_CAPTURE_GATE_LENS="fisheye").capture_gate_lens == "default"
    assert any("name=TCG_CAPTURE_GATE_LENS" in r.getMessage() for r in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        for typed, expected in (("wide", "wide"), (" Virtual ", "virtual"), ("DEFAULT", "default"), ("", "default")):
            assert load(monkeypatch, TCG_CAPTURE_GATE_LENS=typed).capture_gate_lens == expected
    assert not [r for r in caplog.records if "SETTING_INVALID_FALLBACK" in r.getMessage()]


def test_older_settings_still_refuse_bad_values():
    """Only the settings above changed: the shared parsers still refuse (tests elsewhere rely on it)."""
    source = open(settings_module.__file__, encoding="utf-8").read()
    assert 'grading_cost_minor=_bounded_int("TCG_GRADING_COST_MINOR"' in source
    assert "def _failsafe_boolean" in source and "def _failsafe_int" in source and "def _failsafe_choice" in source
