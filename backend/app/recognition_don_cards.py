"""DON!! cards are only ever offered DON!! cards (scan test 4 Dec 2026).

A DON!! card read with no number and no printed language was offered
unrelated Japanese characters (Black Maria, Kumadori, Zoro...) from the card
library at scores near 0.19: the library holds no DON!! cards, so the name
"DON!!" matched nothing and the weakest rows filled the list. When the reader
says the card is a DON!! card, library and provider rows that are not DON!!
cards are dropped, so the scan says plainly that nothing matched rather than
suggesting a wrong card. Catalogue DON!! rows are untouched (the 2 Dec language
rule still applies to them).
"""
from __future__ import annotations

from typing import Any

from .recognition_vision import _DON_CARD, RecognitionObservation


def is_don_card(observation: RecognitionObservation) -> bool:
    """A One Piece DON!! card, by the printed type or name the reader gave."""
    if observation.game.strip().casefold() != "one piece":
        return False
    return any(_DON_CARD.search(str(value or "").casefold())
               for value in (observation.card_type_text, observation.name_guess, observation.name_english_guess))


def only_don_rows(observation: RecognitionObservation, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """For a DON!! card, the provider and library rows that are DON!! cards; otherwise all rows."""
    if not is_don_card(observation):
        return items
    return [item for item in items if _DON_CARD.search(str(item.get("name") or "").casefold())
            or str(item.get("rarity") or "").strip().casefold() == "don!!"]
