"""Reading a slab label, and what graded price may be shown (plan 21b section 7.5).

The device reads the label strip when it is at least 28 px tall in the full frame and sends the
lines. Labels are printed in English even for Japanese cards, for example:
    "2025 POKEMON M2a JP" / "MEGA CHARIZARD X ex" / "#223" / "GEM MT 10"
    "2021 VMAX CLIMAX" / "CHARIZARD" / "HOLO" / "#017 JPN" / "10 GEM MINT"
    "PG Grading" slabs print the grader's name; some graders print only a logo.

Rules:
  * The parsed set and number pick among the picture's top 10; if they pin exactly one card, the
    answer may be EXACT, with the grade in the reply. Label and picture must agree on the artwork
    group, or the answer is UNSURE (decide.py does that check).
  * No readable label: treat as a raw card, ARTWORK at most; the panel says "Graded - grade not read".
    Never show a raw price as the slab's value.
  * A graded figure may be shown only from tcg.graded_asking_checks with its existing
    "asking, not sold" label, and only for graders that data covers. An unknown grader (for example
    "PG Grading") is "Graded - grade read, no graded price": never guess a value.
Standard library only.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# Graders whose graded asking figures Drop Rate may hold (tcg.graded_asking_checks).
# Extend only when that data is confirmed to cover the grader.
KNOWN_GRADERS = {"PSA": "PSA", "BGS": "BGS", "BECKETT": "BGS", "CGC": "CGC", "SGC": "SGC", "ACE": "ACE",
                 "TAG": "TAG"}
# Graders seen on streams whose figures Drop Rate does not hold.
OTHER_GRADERS = {"PG GRADING": "PG Grading", "PGS": "PGS", "GMA": "GMA", "AGS": "AGS", "MNT": "MNT",
                 "HGA": "HGA", "ARS": "ARS"}

GRADE_WORDS = ("GEM MT", "GEM MINT", "PRISTINE", "BLACK LABEL", "MINT+", "MINT", "NM-MT+", "NM-MT", "NM",
               "EX-MT", "EX", "VG-EX", "VG", "GOOD", "FAIR", "POOR", "AUTHENTIC")
NUMBER_RE = re.compile(r"#\s*((?:OP|ST|EB|PRB)\d{2}-\d{3}|P-\d{3}|[A-Z]{0,4}\s*\d{1,4}(?:\s*/\s*\d{1,4})?)")
YEAR_RE = re.compile(r"\b(19[89]\d|20[0-4]\d)\b")
GRADE_RE = re.compile(r"(?<![A-Z0-9#./-])(10|[1-9](?:\.5)?)(?![A-Z0-9/.-])")
CERT_RE = re.compile(r"\b(\d{6,10})\b")
LANG_RE = re.compile(r"\b(JPN|JP|JAPANESE|CHN|CHINESE|KOR|KOREAN|EN|ENG|ENGLISH)\b")
LANGS = {"JPN": "Japanese", "JP": "Japanese", "JAPANESE": "Japanese", "CHN": "Chinese", "CHINESE": "Chinese",
         "KOR": "Korean", "KOREAN": "Korean", "EN": "English", "ENG": "English", "ENGLISH": "English"}

NO_LABEL = "GRADE_NOT_READ"
NO_GRADED_PRICE = "GRADED_NO_PRICE"
GRADED_ASKING_ALLOWED = "GRADED_ASKING_ALLOWED"


@dataclass
class SlabLabel:
    grader: str | None = None        # as printed, normalised ("PSA", "PG Grading"), None if not printed
    grader_known: bool = False       # Drop Rate may hold graded asking figures for this grader
    grade: str | None = None         # "10", "9.5"
    grade_words: str | None = None   # "GEM MT"
    year: int | None = None
    number: str | None = None        # "223", "017", "OP07-109", "GG47/GG70"
    language: str | None = None      # from JPN / CHN on the label
    cert: str | None = None
    words: list[str] = field(default_factory=list)  # every remaining word (set and name text)

    @property
    def readable(self) -> bool:
        return self.grade is not None or self.number is not None


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").upper()


def parse(lines: list[str] | None) -> SlabLabel:
    label = SlabLabel()
    if not lines:
        return label
    text = " \n ".join(_fold(ln) for ln in lines)
    for raw, name in sorted({**KNOWN_GRADERS, **OTHER_GRADERS}.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(raw)}\b", text):
            label.grader, label.grader_known = name, raw in KNOWN_GRADERS
            text = re.sub(rf"\b{re.escape(raw)}\b", " ", text)
            break
    m = NUMBER_RE.search(text)
    if m:
        label.number = re.sub(r"\s+", "", m.group(1))
        text = text[:m.start()] + " " + text[m.end():]
    m = CERT_RE.search(text)
    if m:
        label.cert = m.group(1)
        text = text[:m.start()] + " " + text[m.end():]
    m = YEAR_RE.search(text)
    if m:
        label.year = int(m.group(1))
        text = text[:m.start()] + " " + text[m.end():]
    for words in GRADE_WORDS:
        if re.search(rf"(?<![A-Z]){re.escape(words)}(?![A-Z])", text):
            label.grade_words = words
            text = re.sub(rf"(?<![A-Z]){re.escape(words)}(?![A-Z])", " ", text, count=1)
            break
    m = GRADE_RE.search(text)
    if m:
        label.grade = m.group(1)
        text = text[:m.start()] + " " + text[m.end():]
    m = LANG_RE.search(text)
    if m:
        label.language = LANGS[m.group(1)]
    label.words = [w for w in re.split(r"[^A-Z0-9.\-']+", text) if w]
    return label


def _num_key(number: str) -> str:
    """Compare card numbers loosely: '#017' == '017/184' == '17'; 'OP07-109' stays as it is."""
    n = _fold(number).replace(" ", "")
    if re.fullmatch(r"[A-Z]{2,4}\d{2}-\d{3}|P-\d{3}", n):
        return n
    m = re.match(r"([A-Z]*)0*(\d+)", n)
    return f"{m.group(1)}{m.group(2)}" if m else n


def pick(label: SlabLabel, candidates: list[dict]) -> list[str]:
    """ref_keys among the candidates ({'ref_key','number','set_id','language'}) the label points at."""
    if not label.number:
        return []
    want = _num_key(label.number)
    hits = [c for c in candidates if c.get("number") and _num_key(c["number"].split("/")[0]) == want.split("/")[0]]
    if label.language:
        same = [c for c in hits if (c.get("language") or "") == label.language]
        hits = same or ([] if label.language in ("Chinese", "Korean") else hits)
    if len(hits) > 1:
        words = set(label.words)
        by_set = [c for c in hits if c.get("set_id") and _fold(c["set_id"]) in words]
        if by_set:
            hits = by_set
    return [c["ref_key"] for c in hits]


def price_policy(label: SlabLabel | None) -> tuple[str, str]:
    """(policy, panel text). Never a raw price as the slab's value; never a guessed graded value."""
    if label is None or not label.readable or label.grade is None:
        return NO_LABEL, "Graded – grade not read"
    grade = f"{label.grader + ' ' if label.grader else ''}{label.grade}"
    if label.grader is None or not label.grader_known:
        return NO_GRADED_PRICE, f"Graded {grade} – no graded price"
    return GRADED_ASKING_ALLOWED, f"Graded {grade}"
