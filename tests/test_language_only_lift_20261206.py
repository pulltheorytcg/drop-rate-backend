"""Evening video review, 6 Dec 2026: a printing hidden only by its language.

Korean Goomy 064/083 and Tauros 067/083 matched the catalogue's Japanese printings by number and
English name, and Kaido P-040 (read alike by both readers) exists only in Japanese; "language
mismatch" alone hid them. They are now offered first, for review, never exact or auto-accepted.
"""
from __future__ import annotations

from pathlib import Path

import plan23_resolver_scenarios as scenario
from app import recognition_engine as engine

ROOT = Path(__file__).resolve().parents[1]


def row(name, number, rejected=("language mismatch",), score=0.4, language="Japanese"):
    return {"candidate_key": f"{name}-{number}", "score": score, "printing_score": 0.0,
            "hard_rejected": bool(rejected), "rejection_reasons": list(rejected),
            "candidate_snapshot": {"name": name, "card_number": number, "language": language}}


def korean(name_en, number, confidence=0.97):
    return scenario.observation(game="Pokemon", language="Korean", name_guess="미끄메라", name_english_guess=name_en,
                                name_confidence=0.95, card_number=number, card_number_confidence=confidence)


def test_a_printing_hidden_only_by_language_is_offered_first():
    ranked = [row("Sliggoo", "065/083", rejected=(), score=0.6, language="English"), row("Goomy", "064/083")]
    lifted = engine.lift_language_only(korean("Goomy", "064/083"), [dict(r) for r in ranked])
    assert lifted[0]["candidate_snapshot"]["name"] == "Goomy"
    assert lifted[0]["hard_rejected"] is False and lifted[0]["language_conflict"] is True
    # Display order keeps it first among the usable rows.
    assert sorted(lifted, key=engine.candidate_display_order)[0]["candidate_snapshot"]["name"] == "Goomy"


def test_only_when_number_and_name_agree_and_nothing_else_is_wrong():
    goomy = korean("Goomy", "064/083")
    for ranked in ([row("Goomy", "065/083")],                                         # another number
                   [row("Sliggoo", "064/083")],                                       # another name
                   [row("Goomy", "064/083", rejected=("language mismatch", "name mismatch"))]):
        out = engine.lift_language_only(goomy, [dict(r) for r in ranked])
        assert all(r["hard_rejected"] for r in out)
    unsure = engine.lift_language_only(korean("Goomy", "064/083", confidence=0.6), [row("Goomy", "064/083")])
    assert unsure[0]["hard_rejected"] is True                                          # number not read clearly
    # A printing in the read language that already agrees wins: nothing is lifted.
    same = [row("Goomy", "064/083", rejected=(), language="Korean"), row("Goomy", "064/083")]
    out = engine.lift_language_only(goomy, [dict(r) for r in same])
    assert out[1]["hard_rejected"] is True


def test_the_kaido_promo_comes_first():
    read = scenario.observation(game="One Piece", language="English", name_guess="Kaido", name_english_guess="Kaido",
                                name_confidence=0.97, card_number="P-040", card_number_confidence=0.88)
    ranked = [row("Kaido", "ST04-003", rejected=(), score=0.69, language="English"),
              row("Kaido (Event Pack Vol. 9)", "P-040")]
    out = sorted(engine.lift_language_only(read, [dict(r) for r in ranked]), key=engine.candidate_display_order)
    assert out[0]["candidate_snapshot"]["card_number"] == "P-040"


def test_never_exact_and_never_auto_accepted():
    recognition = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    assert 'if any(candidate.get("language_conflict") for candidate in combined):' in recognition
    assert '"LANGUAGE_CONFLICT"' in recognition and 'resolved["decision"] = "NEEDS_REVIEW"' in recognition
    auto = (ROOT / "backend/app/recognition_auto_accept.py").read_text(encoding="utf-8")
    assert 'blockers.append("LANGUAGE_CONFLICT")' in auto
    engine_source = (ROOT / "backend/app/recognition_engine.py").read_text(encoding="utf-8")
    assert "ranked = lift_language_only(observation, ranked)" in engine_source
    js = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")
    assert 'printing, and your card reads as "' in js
