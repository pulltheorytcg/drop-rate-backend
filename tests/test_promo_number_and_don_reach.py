"""A clearly read number's printings are offered first (scan test 4 Dec 2026).

A Japanese Luffy read "P-159" at 0.96 was offered P-007 from the card library
first; the catalogue's own P-159 row sat at rank 15.
"""
from __future__ import annotations

import plan23_resolver_scenarios as scenario
from app import recognition_engine as engine


def candidate(number, *, kind="PROVIDER", rejected=False, name="Monkey.D.Luffy"):
    return {"source_kind": kind, "hard_rejected": rejected,
            "candidate_snapshot": {"name": name, "card_number" if kind == "CATALOGUE" else "base_card_id": number}}


def luffy(**overrides):
    return scenario.observation(**{"name_guess": "モンキー・D・ルフィ", "card_number": "P-159",
                                   "card_number_confidence": 0.96, **overrides})


def test_a_clearly_read_promo_number_puts_its_catalogue_row_first():
    tonight = [candidate("P-007"), candidate("P-055"), candidate("P-033"), candidate("P-001", rejected=True),
               candidate("P-159", kind="CATALOGUE", name="Monkey D Luffy [Jump]")]
    ordered = engine.exact_number_first(luffy(), tonight)
    assert ordered[0]["candidate_snapshot"]["card_number"] == "P-159"
    assert [c["candidate_snapshot"].get("base_card_id") for c in ordered[1:4]] == ["P-007", "P-055", "P-033"]
    assert ordered[-1]["hard_rejected"] is True


def test_nothing_moves_when_the_number_is_unsure_already_first_or_not_offered():
    rows = [candidate("P-007"), candidate("P-159", kind="CATALOGUE")]
    assert engine.exact_number_first(luffy(card_number_confidence=0.8), rows) is rows
    first = [candidate("P-159", kind="CATALOGUE"), candidate("P-007")]
    assert engine.exact_number_first(luffy(), first) is first
    none = [candidate("P-007"), candidate("P-055")]
    assert engine.exact_number_first(luffy(), none) is none
    # Padding does not matter: "078/066" is the catalogue's "078/66".
    pokemon = [candidate("001/066"), candidate("078/66", kind="CATALOGUE", name="Eevee")]
    moved = engine.exact_number_first(luffy(card_number="078/066", card_number_confidence=0.95), pokemon)
    assert moved[0]["candidate_snapshot"]["card_number"] == "078/66"
