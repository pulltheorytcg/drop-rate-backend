"""Text read on the card by the device, checked against the picture's candidates (21b 7.4).

The engine must work with no text at all; text only adds:
  * a card number that matches exactly one candidate proves the printing (EXACT);
  * a number that matches none of the candidates lowers confidence by one step;
  * a name that agrees raises confidence; a clear name clash on a large, sharp crop forces UNSURE.
Names are compared like with like: Japanese names are stored in Japanese, so no translation.
Standard library only.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# Pokemon: 014/162, 4/102, GG47/GG70, TG05/TG30, RC21/83, SV-P/SWSH/SM/XY/BW promos.
POKEMON_SLASH = re.compile(r"(?<![A-Z0-9])([A-Z]{0,3})\s*(\d{1,3})\s*/\s*([A-Z]{0,3})\s*(\d{1,3})(?![0-9])")
POKEMON_PROMO = re.compile(r"\b(SWSH|SVP|SV-P|SM|XY|BW|DP|HGSS|MEP)\s*-?\s*(\d{1,3})\b")
# One Piece: OP05-119, ST01-001, EB01-006, PRB01-001, P-001.
ONE_PIECE = re.compile(r"\b((?:OP|ST|EB|PRB)\d{2})\s*-\s*(\d{3})\b|\bP\s*-\s*(\d{3})\b")


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").upper()


def numbers_in(lines: list[str]) -> set[str]:
    """Card numbers found in the lines, normalised (014/162 -> '14/162', op05-119 -> 'OP05-119')."""
    found: set[str] = set()
    for raw in lines or []:
        text = _fold(raw)
        for m in ONE_PIECE.finditer(text):
            found.add(f"{m.group(1)}-{m.group(2)}" if m.group(1) else f"P-{m.group(3)}")
        for m in POKEMON_SLASH.finditer(text):
            found.add(f"{m.group(1)}{int(m.group(2))}/{m.group(3)}{int(m.group(4))}")
        for m in POKEMON_PROMO.finditer(text):
            found.add(f"{m.group(1).replace('-', '')}{int(m.group(2))}")
    return found


def normalise_number(number: str) -> str:
    """A catalogue card number in the same form as numbers_in()."""
    got = numbers_in([number])
    if len(got) == 1:
        return next(iter(got))
    m = re.fullmatch(r"\s*0*(\d{1,3})\s*", number or "")
    return m.group(1) if m else _fold(number).strip()


def _name_tokens(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"\[[^\]]*\]", " ", text)  # drop "[115/190 SV4a]" style suffixes
    return {t for t in re.split(r"[\s\W_]+", text) if len(t) >= 2}


def name_agrees(read: list[str], name: str) -> bool:
    """True when the card's name is in the read text (all its words, or the whole name for CJK)."""
    want = _name_tokens(name)
    if not want:
        return False
    joined = unicodedata.normalize("NFKC", " ".join(read or [])).casefold()
    got = _name_tokens(joined)
    if want <= got:
        return True
    compact = re.sub(r"[\s・\.\-]", "", unicodedata.normalize("NFKC", name).casefold())
    return len(compact) >= 2 and compact in re.sub(r"[\s・\.\-]", "", joined)


@dataclass
class TextEvidence:
    number_hits: list[str] = field(default_factory=list)  # candidate ref_keys whose number was read
    number_read: bool = False                               # any card number was read at all
    number_clash: bool = False                              # a number was read and matches no candidate
    name_hits: list[str] = field(default_factory=list)      # candidate ref_keys whose name was read
    name_clash: bool = False                                # names were readable but none matched

    @property
    def proves_one(self) -> str | None:
        return self.number_hits[0] if len(self.number_hits) == 1 else None


def check(lines: list[str] | None, candidates: list[dict], large_sharp: bool = False) -> TextEvidence:
    """candidates: [{'ref_key', 'number', 'name'}] (the top 10). lines: text the device read, or None."""
    ev = TextEvidence()
    if not lines:
        return ev
    read = numbers_in(lines)
    ev.number_read = bool(read)
    if read:
        ev.number_hits = [c["ref_key"] for c in candidates if normalise_number(c.get("number", "")) in read]
        ev.number_clash = not ev.number_hits
    ev.name_hits = [c["ref_key"] for c in candidates if c.get("name") and name_agrees(lines, c["name"])]
    # Only a large, sharp crop gives text good enough to call a name clash.
    letters = sum(ch.isalpha() for ln in lines for ch in ln)
    ev.name_clash = large_sharp and letters >= 4 and not ev.name_hits and not ev.number_hits
    return ev
