"""Japanese card names with a Japanese recogniser (7 Dec 2026, measurement only): the pure parts."""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import pytest

from app import free_number_reader as fr

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("jp_names", ROOT / "tools/picture_benchmark_readonly/jp_names.py")
jp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jp)


def test_the_dictionary_is_the_pinned_one():
    data = jp.DICT_PATH.read_bytes()
    assert hashlib.sha256(data).hexdigest() == jp.DICT_SHA256
    assert len(data.decode("utf-8").splitlines()) == 4399


def test_a_model_with_another_checksum_is_refused():
    with pytest.raises(ValueError, match="CHECKSUM_MISMATCH"):
        jp.verify(b"not the model", jp.MODEL_SHA256)
    jp.verify(b"x", hashlib.sha256(b"x").hexdigest())
    assert jp.MODEL_URL.startswith("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/")


def test_script_and_language_helpers():
    assert jp.latin_letters("ピカチュウ HP60") == 2 and jp.latin_letters("Pikachu") == 7
    assert jp.is_japanese("Japanese") and jp.is_japanese("ja") and not jp.is_japanese("English")
    assert jp.mean([0.5, 1.0]) == 0.75 and jp.mean([]) is None


def test_japanese_names_match_through_the_production_name_check():
    assert fr.name_agrees("ピカチュウ | HP60", {"ピカチュウ"})
    assert not fr.name_agrees("Pikachu", {"ピカチュウ"})


def _row(**over):
    row = {"japanese": True, "split": "held_out", "photo_era": "current", "game": "PKM",
           "name_today_band": False, "name_jp_band": True, "name_today_band_lower": False,
           "name_jp_band_lower": True, "name_either": True,
           "signal_few_latin": True, "signal_jp_confidence_higher": True, "ms_jp": 40.0}
    for route in ("today", "jp", "either", "few_latin"):
        row[f"accept_{route}"] = route != "today"
        row[f"right_{route}"] = True
    row.update(over)
    return row


def test_summary_counts_right_and_wrong_per_split_and_signal_errors():
    rows = [_row(), _row(japanese=False, signal_few_latin=True, accept_jp=True, right_jp=False, split="tuning", photo_era="old")]
    out = jp.summary(rows)
    held = out["held_out"]["japanese_cards"]
    assert held["right_first_jp"] == 1 and held["wrong_jp"] == 0 and held["right_first_today"] == 0
    tuning = out["tuning"]["other_cards"]
    assert tuning["wrong_jp"] == 1 and tuning["right_first_jp"] == 0
    assert out["tuning"]["signals"]["few_latin"]["says_jp_card_is_not"] == 1
    assert out["current_size"]["japanese_cards"]["scans"] == 1
    assert out["ms_jp_read"]["p50"] == 40.0
