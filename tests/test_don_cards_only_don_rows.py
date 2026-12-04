"""A DON!! card is only offered DON!! cards (scan test 4 Dec 2026).

Run c86d04c3: the reader said "DON!!" (type DON!! CARD, language Unknown) and the
scan offered Black Maria, Kumadori and Zoro from the card library at ~0.19.
"""
from __future__ import annotations

from pathlib import Path

import plan23_resolver_scenarios as scenario
from app import recognition_don_cards as don_cards

ROOT = Path(__file__).resolve().parents[1]


def don(**overrides):
    return scenario.observation(**{"name_guess": "DON!!", "name_english_guess": "DON!!", "card_type_text": "DON!! CARD",
                                   "card_number": "", "card_number_confidence": 0.0, "language": "Unknown",
                                   "language_confidence": 0.0, **overrides})


TONIGHT = [{"name": "ブラックマリア", "base_card_id": "OP01-111"}, {"name": "クマドリ", "base_card_id": "OP03-082"},
           {"name": "ロロノア・ゾロ", "base_card_id": "ST01-013"}]


def test_a_don_card_drops_every_non_don_library_row():
    assert don_cards.only_don_rows(don(), TONIGHT) == []
    kept = don_cards.only_don_rows(don(), [*TONIGHT, {"name": "DON!! Card (Egghead)", "rarity": "DON!!"}])
    assert kept == [{"name": "DON!! Card (Egghead)", "rarity": "DON!!"}]


def test_other_cards_keep_all_rows():
    luffy = scenario.observation(name_guess="Monkey.D.Luffy", card_type_text="CHARACTER")
    assert don_cards.only_don_rows(luffy, TONIGHT) is TONIGHT
    doffy = scenario.observation(name_guess="Donquixote Doflamingo", card_type_text="LEADER")
    assert don_cards.only_don_rows(doffy, TONIGHT) is TONIGHT
    assert not don_cards.is_don_card(don(game="Pokemon"))


def test_the_filter_runs_before_matching_and_leaves_catalogue_rows_alone():
    source = (ROOT / "backend" / "app" / "recognition.py").read_text(encoding="utf-8")
    at = source.index("provider_items = only_don_rows(observation, provider_items)")
    assert at < source.index("async def _load_candidates():")
    assert "only_don_rows(observation, candidates" not in source
