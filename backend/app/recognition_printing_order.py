"""Which printing of a card is offered first: what the reader saw decides (4 Dec 2026).

Scan test 4 Dec: four cards (Portgas.D.Ace OP07-119, Shanks OP01-120, Lim
OP09-022, Nefeltari Vivi EB03-001) were offered a Reprint, Parallel or Alternate
Art catalogue row first. The base printing had no catalogue row (only a card
library printing), and the reader described special-printing art on every one
("full-card artwork", "gold-coloured border and gold name lettering"), each
also carrying a handwritten signature.

So among the offered printings that share the first suggestion's number and
name:

* the reader describes special art (full-card or full-art artwork, gold
  border or gold name, textured, parallel, alternate art, SP, manga): the
  special printings come first, a parallel / SP / alternate-art printing ahead
  of a reprint from another set;
* the reader describes a plain frame: the base printing comes first.

Order only; scores, gates and the decision are unchanged. A handwritten
signature is flagged SIGNED_MARKER. The run carries PRINTING_FROM_DESCRIPTION
only when the description changed which printing comes first, and such a run
is never auto-accepted; when it agrees with the first suggestion nothing changes.
"""
from __future__ import annotations

import re
from typing import Any

from .recognition_games import collector_key
from .recognition_vision import RecognitionObservation

PRINTING_FROM_DESCRIPTION = "PRINTING_FROM_DESCRIPTION"
SIGNED_MARKER = "SIGNED_MARKER"

_SPECIAL_ART = re.compile(
    r"full[-\s]?(?:card|art)|gold(?:en)?[-\s]?(?:colou?red)?\s*(?:border|frame|name|letter|foil)"
    r"|textured|parallel|alternate[-\s]?art|alt[-\s]?art|\bsp\b|special card|manga",
    re.IGNORECASE,
)
_SIGNATURE = re.compile(r"signature|signed|autograph|handwritten (?:inscription|name|marking|text)", re.IGNORECASE)
_PARALLEL_ROW = re.compile(r"\bparallel\b|alternate art|alt[-\s]?art|\bsp\b|special|manga", re.IGNORECASE)
_REPRINT_ROW = re.compile(r"\breprint\b", re.IGNORECASE)
_PROVIDER_PARALLEL = re.compile(r"_p\d+$", re.IGNORECASE)
_PROVIDER_REPRINT = re.compile(r"_r\d+$", re.IGNORECASE)
_SUFFIX = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\]|-\s+.*)\s*$")


def _described(observation: RecognitionObservation) -> str:
    return " ".join([observation.art_treatment_text, observation.finish_text, *observation.visible_markers])


def described_special(observation: RecognitionObservation) -> bool:
    return bool(_SPECIAL_ART.search(_described(observation)))


def described_signature(observation: RecognitionObservation) -> bool:
    return bool(_SIGNATURE.search(" ".join([*observation.visible_markers, *observation.notes])))


def _base_name(name: object) -> str:
    text = str(name or "").strip()
    while True:
        shorter = _SUFFIX.sub("", text)
        if shorter == text:
            return re.sub(r"[^0-9a-z]", "", text.casefold())
        text = shorter


def _card(candidate: dict[str, Any]) -> dict[str, Any]:
    return candidate.get("candidate_snapshot") or {}


def printing_kind(candidate: dict[str, Any]) -> str:
    """BASE, PARALLEL (parallel / SP / alternate art) or REPRINT."""
    card = _card(candidate)
    text = " ".join(str(card.get(key) or "") for key in ("name", "variant", "art_treatment"))
    provider_id = str(candidate.get("provider_id") or card.get("provider_id") or "")
    if _PROVIDER_PARALLEL.search(provider_id) or _PARALLEL_ROW.search(text):
        return "PARALLEL"
    if _PROVIDER_REPRINT.search(provider_id) or _REPRINT_ROW.search(text):
        return "REPRINT"
    return "BASE"


def order_by_description(
    observation: RecognitionObservation, candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Reorder the first suggestion's printings by what the reader described; return new flags."""
    flags = [SIGNED_MARKER] if described_signature(observation) else []
    viable = [candidate for candidate in candidates if not candidate.get("hard_rejected")]
    if not viable:
        return candidates, flags
    def number(candidate):
        card = _card(candidate)
        return collector_key(card.get("card_number") or card.get("base_card_id"))
    first = viable[0]
    key = (number(first), _base_name(_card(first).get("name")))
    if not key[0] or not key[1]:
        return candidates, flags
    group = [candidate for candidate in viable if (number(candidate), _base_name(_card(candidate).get("name"))) == key]
    if len({printing_kind(candidate) for candidate in group}) < 2:
        return candidates, flags
    special = described_special(observation)
    rank = ({"PARALLEL": 0, "REPRINT": 1, "BASE": 2} if special else {"BASE": 0, "PARALLEL": 1, "REPRINT": 2})
    ordered_group = sorted(group, key=lambda candidate: rank[printing_kind(candidate)])
    slots = iter(ordered_group)
    in_group = {id(candidate) for candidate in group}
    reordered = [next(slots) if id(candidate) in in_group else candidate for candidate in candidates]
    if ordered_group[0] is first:
        # The description agrees with the first suggestion: nothing decided here.
        return candidates, flags
    return reordered, [*flags, PRINTING_FROM_DESCRIPTION]
