"""Owner decision, 6 Dec 2026: Korean cards are recognised only (named, never added for sale)."""
from __future__ import annotations

from pathlib import Path

from app import recognition

ROOT = Path(__file__).resolve().parents[1]


def test_korean_is_recognised_only():
    assert recognition.korean_recognise_only("Korean") and recognition.korean_recognise_only(" korean ")
    assert not recognition.korean_recognise_only("Japanese") and not recognition.korean_recognise_only(None)
    source = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    assert "if korean_recognise_only(observation.language):" in source
    assert "KOREAN_COLLECTION_ONLY if keep else KOREAN_RECOGNISE_ONLY" in source   # setting off: recognise only


def test_a_korean_scan_is_never_added_or_auto_accepted():
    intake = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    assert "r.ai_observation->>'language' as read_language" in intake
    assert 'read_korean = korean_recognise_only(run["read_language"])' in intake
    assert "raise HTTPException(status_code=409, detail=KOREAN_NOT_FOR_SALE)" in intake
    auto = (ROOT / "backend/app/recognition_auto_accept.py").read_text(encoding="utf-8")
    assert 'blockers.append("KOREAN_RECOGNISE_ONLY")' in auto
