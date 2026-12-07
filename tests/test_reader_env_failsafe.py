"""Reader settings never stop the reader starting (7 Dec 2026): a malformed value falls back with a warning."""
from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / "tools" / "ocr_reader"


def load(name, monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.syspath_prepend(str(READER))
    spec = importlib.util.spec_from_file_location(f"{name}_failsafe_test", READER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("bad", ["0.9x", "abc", "5", "0.0", "-1"])
def test_a_malformed_feature_share_keeps_90_percent(monkeypatch, caplog, bad):
    with caplog.at_level(logging.WARNING):
        module = load("feature_cache", monkeypatch, OCR_FEATURE_MAX_SHARE=bad)
    assert module.FULL_SHARE == 0.90
    assert any("name=OCR_FEATURE_MAX_SHARE" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("good,expected", [("0.85", 0.85), ("", 0.90), (" 0.95 ", 0.95)])
def test_a_valid_feature_share_reads_as_before(monkeypatch, good, expected):
    assert load("feature_cache", monkeypatch, OCR_FEATURE_MAX_SHARE=good).FULL_SHARE == expected


@pytest.mark.parametrize("bad", ["3x", "three", "2.5", "-1"])
def test_malformed_build_fetches_keep_3(monkeypatch, caplog, bad):
    pytest.importorskip("numpy")
    with caplog.at_level(logging.WARNING):
        module = load("picture_pick", monkeypatch, OCR_FEATURE_BUILD_FETCHES=bad)
    assert module.BUILD_FETCHES == 3
    assert any("name=OCR_FEATURE_BUILD_FETCHES" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("good,expected", [("4", 4), ("", 3), ("9", 6), ("0", 1)])
def test_valid_build_fetches_read_as_before(monkeypatch, good, expected):
    pytest.importorskip("numpy")
    assert load("picture_pick", monkeypatch, OCR_FEATURE_BUILD_FETCHES=good).BUILD_FETCHES == expected


@pytest.mark.parametrize("value,expected", [("2", "2"), ("", "1"), ("x", "1"), ("99", "1"), ("0", "1")])
def test_library_threads_are_a_whole_number_1_to_16_or_1(monkeypatch, value, expected):
    pytest.importorskip("numpy")
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        monkeypatch.delenv(name, raising=False)
    if value:
        monkeypatch.setenv("OCR_LIBRARY_THREADS", value)
    else:
        monkeypatch.delenv("OCR_LIBRARY_THREADS", raising=False)
    load("ocr_reader_service", monkeypatch)
    import os
    assert os.environ["OMP_NUM_THREADS"] == expected and os.environ["OPENBLAS_NUM_THREADS"] == expected
