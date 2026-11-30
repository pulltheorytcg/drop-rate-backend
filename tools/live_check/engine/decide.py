"""The decision rules (plan 21b section 7.2): what the service answers for one look.

    best  = highest-scoring artwork group
    gap   = best score - highest score from a different artwork group
    finder says card back or nothing new            -> NO_CARD
    best score < T_reject for 3 looks in a row      -> NOT_IN_CATALOGUE ("Not in Drop Rate yet")
    best score < T_accept or gap < T_gap            -> UNSURE
    same group won on the previous look too         -> ARTWORK, or EXACT if text proves the printing
    (or the score is above the stricter T_sure)
    otherwise                                       -> WAIT (send nothing new)

Text (textmatch.py) only adds: a read number that matches one card in the winning group proves the
printing; a read number that matches none of the candidates lowers ARTWORK to UNSURE; a read number
that points at a different group, or a clear name clash on a large sharp crop, forces UNSURE.
A similar picture is never proof of printing (CLAUDE.md section 9): without text, the best answer
is ARTWORK, which shows every printing in the group as its own row.

Thresholds have no defaults: they must be set from the WP-A tuning split so that wrong answers
shown as certain stay under 1 in 100, and recorded in plan 21's Log.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

try:  # package import (service, tests) or flat import (scripts run from this folder)
    from . import textmatch
except ImportError:  # pragma: no cover
    import textmatch  # type: ignore

EXACT, ARTWORK, UNSURE, NO_CARD, NOT_IN_CATALOGUE, WAIT = (
    "EXACT", "ARTWORK", "UNSURE", "NO_CARD", "NOT_IN_CATALOGUE", "WAIT")
CARD_CLASSES = {"card_front", "slab"}


@dataclass(frozen=True)
class Thresholds:
    accept: float       # T_accept: below this the best match is not trusted
    gap: float          # T_gap: the winning group must lead the next group by this much
    reject: float       # T_reject: below this the card is probably not in the catalogue
    sure: float         # T_sure: above this one look is enough (no tuning example above it was wrong)
    reject_looks: int = 3

    def __post_init__(self):
        if not (self.reject <= self.accept <= self.sure):
            raise ValueError("thresholds must satisfy reject <= accept <= sure")
        if self.gap < 0 or self.reject_looks < 1:
            raise ValueError("gap must be >= 0 and reject_looks >= 1")


@dataclass(frozen=True)
class Candidate:
    ref_key: str
    score: float
    group: str | None = None   # artwork group id; None = the card is its own group
    number: str = ""
    name: str = ""

    @property
    def group_id(self) -> str:
        return self.group or self.ref_key


@dataclass
class Look:
    finder: str                          # card_front | slab | card_back | none
    candidates: list[Candidate] = field(default_factory=list)  # the top 10 from the search
    new_card: bool = True                # from the lot tracker: is this a new card being shown?
    ocr_lines: list[str] | None = None   # text the device read on the card, if any
    large_sharp: bool = False            # the crop is large and sharp enough to trust a name clash


@dataclass(frozen=True)
class Decision:
    decision: str
    ref_keys: tuple[str, ...] = ()
    group: str | None = None
    reason: str = ""


class Decider:
    """One per live session; remembers the last few looks for the two-looks and reject rules."""

    def __init__(self, thresholds: Thresholds, memory: int = 3):
        self.t = thresholds
        self.recent: deque[str | None] = deque(maxlen=memory)
        self.low_streak = 0

    def reset(self) -> None:
        self.recent.clear()
        self.low_streak = 0

    def decide(self, look: Look) -> Decision:
        if look.finder not in CARD_CLASSES or not look.new_card:
            self.low_streak = 0
            self.recent.append(None)
            return Decision(NO_CARD, reason="card back" if look.finder == "card_back" else "nothing new")

        ranked = sorted(look.candidates, key=lambda c: c.score, reverse=True)
        best_score = ranked[0].score if ranked else float("-inf")
        if best_score < self.t.reject:
            self.low_streak += 1
            self.recent.append(None)
            if self.low_streak >= self.t.reject_looks:
                return Decision(NOT_IN_CATALOGUE, reason=f"best score below T_reject for {self.low_streak} looks")
            return Decision(UNSURE, reason=f"best score below T_reject ({self.low_streak} of {self.t.reject_looks})")
        self.low_streak = 0

        group = ranked[0].group_id
        members = [c for c in ranked if c.group_id == group]
        others = [c.score for c in ranked if c.group_id != group]
        gap = best_score - (others[0] if others else float("-inf"))
        keys = tuple(c.ref_key for c in members)
        if best_score < self.t.accept or gap < self.t.gap:
            self.recent.append(None)
            return Decision(UNSURE, reason="best score below T_accept" if best_score < self.t.accept else "gap below T_gap")

        cands = [{"ref_key": c.ref_key, "number": c.number, "name": c.name} for c in ranked]
        ev = textmatch.check(look.ocr_lines, cands, look.large_sharp)
        if ev.name_clash:
            self.recent.append(None)
            return Decision(UNSURE, reason="name read on the card clashes with the picture")
        proven = ev.proves_one
        if proven is not None and proven not in keys:
            self.recent.append(None)
            return Decision(UNSURE, reason="number read on the card points at a different card")
        if ev.number_clash:
            self.recent.append(None)
            return Decision(UNSURE, reason="number read on the card matches none of the candidates")

        agreed = bool(self.recent) and self.recent[-1] == group
        self.recent.append(group)
        if not agreed and best_score < self.t.sure:
            return Decision(WAIT, keys, group, "first look at this card; waiting for a second look to agree")
        if proven is not None:
            return Decision(EXACT, (proven,), group, "picture and the number read on the card agree")
        return Decision(ARTWORK, keys, group, "artwork certain; printing not proven")
