"""Sunny's 10 free-first scans of 8 Dec 2026 (13:04-13:10 UTC), replayed through free_first.apply.

The fixture holds public card data and the free reader's own text only, with synthetic ids. Each scan's
"served" list is what apply() returns today; tests/ui/scan-free-first-order.cjs renders it in the real
scanner and checks the card shown first is the free reader's card."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from app import free_first

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "free_first_replay_20261208.json"
ON = SimpleNamespace(ocr_free_first_number_picture=True, ocr_free_first_number_name=True)


def test_every_free_answer_is_first_with_ranks_one_to_n():
    scans = json.loads(FIXTURE.read_text(encoding="utf-8"))["scans"]
    assert len(scans) == 10
    for scan in scans:
        out = free_first.apply({"run": {"id": "run"}, "candidates": scan["candidates"]}, scan["record"], ON)
        assert out["free_reader"]["shown_first"] is True
        assert out["candidates"][0]["id"] == scan["expected_first"] and out["candidates"][0]["free_first"] is True
        assert [c["rank"] for c in out["candidates"]] == list(range(1, len(out["candidates"]) + 1))
        assert out["candidates"] == scan["served"]          # the UI replay renders exactly this


def test_the_fixture_holds_no_private_fields():
    text = FIXTURE.read_text(encoding="utf-8").lower()
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", text)
    assert not re.search(r"[0-9a-f]{32,}", text) and "object_key" not in text
    assert not re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", text)                     # email addresses
    assert set(re.findall(r"https?://[^/\"]+", text)) == {"https://example.test"}
