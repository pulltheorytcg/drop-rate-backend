"""Video review 6 Dec 2026 (mixed scan test, 17:12): engine and label fixes.

- A number read below 0.5 is a guess: every printing of the clearly read name is offered first
  (Bulma BT18-097 read as BT19-107 at 0.48; Son Goku : DA FB07-010 read as FB06-119 at 0.43).
- A printed "58/102" finds a catalogue card kept as "58" (Base Set Pikachu), for review only.
- The McDonald's Pikachu saved for a Base Set 58/102 (run 56875b17) never trains, tests or measures.
"""
from __future__ import annotations

import asyncio

import pytest

from app import recognition_engine as engine
from app import recognition_label_policy as policy
from test_number_name_conflict import observation

EXCLUDED = "56875b17-1878-44ca-999f-1856b2809202"


def dbs(name, number, number_confidence, name_confidence=0.98):
    return observation(game="Dragon Ball Super Masters", name_guess=name, name_english_guess=name,
                       name_confidence=name_confidence, card_number=number,
                       card_number_confidence=number_confidence)


def ranked(number, name, rejected=True, score=0.5):
    return {"candidate_key": number, "score": score, "printing_score": 0.0, "hard_rejected": rejected,
            "rejection_reasons": ["collector number mismatch"] if rejected else [], "signals": {"card_number": {}},
            "candidate_snapshot": {"name": name, "card_number": number}}


def test_a_guessed_number_lets_the_clearly_read_name_through():
    bulma = [ranked("BT19-107", "Bulla, Shopping With Dad", rejected=False, score=0.6),
             ranked("BT18-097", "Bulma, Searching for Adventure")]
    lifted = engine.lift_number_slips(dbs("Bulma, Searching for Adventure", "BT19-107", 0.48), [dict(i) for i in bulma])
    found = next(item for item in lifted if item["candidate_key"] == "BT18-097")
    assert found["hard_rejected"] is False and found["number_name_conflict"] is True
    assert found["signals"]["card_number"]["ocr_conflict"] is True                     # never exact
    # A number read with some confidence still needs a near miss (2 characters at most).
    kept = engine.lift_number_slips(dbs("Bulma, Searching for Adventure", "BT19-107", 0.70), [dict(i) for i in bulma])
    assert next(item for item in kept if item["candidate_key"] == "BT18-097")["hard_rejected"] is True
    # A name read without confidence never overrides the number.
    unsure = engine.lift_number_slips(dbs("Bulma, Searching for Adventure", "BT19-107", 0.48, name_confidence=0.6),
                                      [dict(i) for i in bulma])
    assert next(item for item in unsure if item["candidate_key"] == "BT18-097")["hard_rejected"] is True


def test_a_guessed_number_offers_every_printing_of_the_name_first():
    items = [{"name": "Son Goku : Childhood", "base_card_id": "FB06-119"},
             {"name": "Son Goku : DA", "base_card_id": "FB07-010"},
             {"name": "Son Goku : DA", "base_card_id": "FB07-009"},
             {"name": "Vegeta", "base_card_id": "FB07-011"}]
    read = dbs("Son Goku : DA", "FB06-119", 0.43)
    assert [item["base_card_id"] for item in engine.number_name_conflict(read, items)] == ["FB07-010", "FB07-009"]
    sure = dbs("Son Goku : DA", "FB06-119", 0.90)
    assert engine.number_name_conflict(sure, items) == []          # different set, many digits apart: as before


def test_a_printed_set_total_finds_a_number_kept_without_it():
    assert engine._bare_numerator_match("58/102", "58")
    assert engine._bare_numerator_match("058/102", "58")
    assert not engine._bare_numerator_match("58/102", "5")
    assert not engine._bare_numerator_match("58/102", "58/64")        # a different total is not this rule
    assert not engine._bare_numerator_match("OP01-058", "58")
    read = observation(game="Pokemon", name_guess="Pikachu", name_english_guess="Pikachu", name_confidence=0.99,
                       card_number="58/102", card_number_confidence=0.95, language="English")
    scored = engine.score_candidate(read, {"catalogue_id": "base-58", "name": "Pikachu", "card_number": "58",
                                           "language": "English", "game": "Pokemon"})
    assert "collector number mismatch" not in scored["rejection_reasons"]
    assert scored["signals"]["card_number"]["source"] == "catalogue_number_without_total"
    assert scored["signals"]["card_number"]["ocr_conflict"] is True                    # review, never exact


def test_the_catalogue_lookup_also_asks_for_the_bare_number():
    seen = {}

    class Connection:
        async def fetch(self, sql, *params):
            seen["sql"], seen["params"] = sql, params
            return []

    read = observation(game="Pokemon", name_guess="Pikachu", name_english_guess="Pikachu", name_confidence=0.99,
                       card_number="58/102", card_number_confidence=0.95, language="English")
    asyncio.run(engine.load_catalogue_candidates(Connection(), read))
    assert "58/102" in seen["params"] and "58" in seen["params"]


def test_the_wrong_pikachu_answer_never_trains():
    assert EXCLUDED in policy.EXCLUDED_LABEL_RUN_IDS
    sql = policy.training_label_sql("l", run_column="l.run_id")
    assert "l.run_id::text not in (" in sql and f"'{EXCLUDED}'" in sql   # with the pane-check list (9 Dec)
    assert policy.training_label_sql("l") == policy.training_label_sql("l", run_column=None)
    for bad in ("l.run_id; drop table x", "a.b.c", "1x"):
        with pytest.raises(ValueError):
            policy.training_label_sql("l", run_column=bad)


def test_every_label_export_passes_its_run_column():
    from pathlib import Path
    root = Path(engine.__file__).parent
    calls = {name: (root / f"{name}.py").read_text(encoding="utf-8") for name in (
        "recognition_auto_accept", "recognition_benchmark_api", "recognition_free_path_benchmark",
        "recognition_scoreboard", "recognition_shadow_report", "recognition_evaluation")}
    for name, source in calls.items():
        for line in source.splitlines():
            if "training_label_sql(" in line and "import" not in line:
                assert "run_column=" in line, f"{name}: {line.strip()}"
