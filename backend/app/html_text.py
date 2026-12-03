"""Decode HTML entities that provider feeds leave in plain-text names.

3 Dec 2026: Punk Records (One Piece) stored "Kid &amp; Killer" and the Bandai
Fusion World checklist "Babidi&#039;s Spaceship" (its alt text is double
encoded). Names are plain text everywhere in Drop Rate, so an entity is always
a leftover: it breaks name matching (0.833 < 0.85 for "Kid & Killer") and shows
"&amp;" to sellers. Decode at ingest and before every name comparison.
"""
from __future__ import annotations

import html
from typing import TypeVar

T = TypeVar("T")

# A double-encoded feed ("&amp;amp;", "&amp;#039;") needs more than one pass;
# three is enough for any feed seen so far and keeps the loop bounded.
_MAX_PASSES = 3


def decode_entities(value: T) -> T:
    """Return ``value`` with HTML entities decoded; non-strings are unchanged."""
    if not isinstance(value, str) or "&" not in value:
        return value
    text = value
    for _ in range(_MAX_PASSES):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return text  # type: ignore[return-value]
