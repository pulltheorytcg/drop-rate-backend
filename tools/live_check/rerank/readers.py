"""The interface between the rerank stage and whatever reads text off a card.

The rerank stage (rerank.py) only ever sees these two small result types, never a model. Any
reader that fills them can be dropped in: today the third-party CardCorpus language classifier and
number reader (cardcorpus.py, Apache-2.0), later Drop Rate's own models, or the phone's own text
reader (Apple Vision / ML Kit) once the device sends its reads.

Standard library only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, Sequence

# The languages the Drop Rate library holds, in the names cards.json uses.
LIBRARY_LANGUAGES = {"en": "English", "ja": "Japanese"}


@dataclass(frozen=True)
class LanguageGuess:
    """What language the card is printed in.

    language: an ISO-style code ("en", "ja", "ko", "zh-Hans", ...) or None when the reader cannot tell.
    confidence: the reader's share of probability for that language, 0..1.
    probs: every language the reader knows with its probability (may be empty)."""
    language: str | None
    confidence: float = 0.0
    probs: dict = field(default_factory=dict)

    def library_language(self) -> str | None:
        """The cards.json language name, or "other" for a language the library does not hold."""
        if self.language is None:
            return None
        return LIBRARY_LANGUAGES.get(self.language, "other")


@dataclass(frozen=True)
class NumberRead:
    """The collector number read off the card.

    text: the read as printed ("057/217", "OP04-104", "TG14/TG30"), or None when nothing was read.
    votes: how many strip variants agreed on it (the confidence: higher is surer).
    fits: optional {catalogue number: log-likelihood that the card shows it}, for numbers asked about
    (a constrained read, still useful when the free read is too blurry)."""
    text: str | None
    votes: int = 0
    fits: dict = field(default_factory=dict)


class LanguageReader(Protocol):
    name: str

    def guess(self, card_rgb) -> LanguageGuess:  # straightened, upright card crop (H, W, 3) uint8 RGB
        ...


class NumberReader(Protocol):
    name: str

    def read(self, card_rgb, numbers: Sequence[str] = ()) -> NumberRead:
        """Free read, plus a constrained fit for each of `numbers` when given."""
        ...
