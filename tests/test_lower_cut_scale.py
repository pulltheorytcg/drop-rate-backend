"""The lower cut's enlargement as a reader setting (7 Dec 2026, LOWER_CUT_SIZES): 2.5x until switched."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "tools" / "ocr_reader" / "ocr_reader_service.py"


def load(monkeypatch, value=None):
    if value is None:
        monkeypatch.delenv("OCR_LOWER_UPSCALE", raising=False)
    else:
        monkeypatch.setenv("OCR_LOWER_UPSCALE", value)
    spec = importlib.util.spec_from_file_location("ocr_reader_service_scale", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_is_unchanged_and_bad_values_fall_back(monkeypatch):
    assert load(monkeypatch).LOWER_UPSCALE == 2.5
    for bad in ("x", "0.5", "9"):
        assert load(monkeypatch, bad).LOWER_UPSCALE == 2.5


def test_the_lower_cut_uses_its_own_enlargement_and_the_strip_keeps_2_5(monkeypatch):
    from PIL import Image
    service = load(monkeypatch, "1.5")
    image = Image.new("RGB", (630, 880))
    lower, strip = service.cut(image, "lower", 1.0), service.cut(image, "strip", 1.0)
    left, top, card_w, card_h = service.card_box(image.size, 1.0)
    band_h = round(min(880, top + card_h * 1.04)) - round(top + card_h * 0.60)
    assert lower.size == (round(round(card_w) * 1.5), round(band_h * 1.5))
    assert strip.size[0] == round(round(card_w) * 2.5)
    assert service.LOWER_UPSCALE == 1.5
