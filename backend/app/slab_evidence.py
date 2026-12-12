"""Conservative presentation of slab evidence; never approves identity or stock.

Literal labels and provider receipts are preserved. Unsupported translations,
qualifiers and uncertain digits are not repaired or guessed here.
"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Mapping, Any


def evidence_key(value: object) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", str(value or "")).casefold() if c.isalnum())


def grade_value(grader: str, label: str | None) -> str | None:
    """Map an unambiguous printed grade to an existing picker value, not a new grade."""
    company = str(grader or "").upper()
    if company not in {"PSA", "ACE", "CGC", "BGS", "BVG", "BCCG", "TAG"}:
        return None
    text = re.sub(r"\s+", " ", str(label or "").upper()).strip()
    if company == "BGS" and re.fullmatch(r"(?:10(?:\.0)? BLACK LABEL|BLACK LABEL 10(?:\.0)?)", text):
        return "10 BLACK LABEL"
    if company == "BGS" and re.fullmatch(r"(?:PRISTINE 10(?:\.0)?|10(?:\.0)? PRISTINE)", text):
        return "10"
    if company in {"CGC", "TAG"} and re.fullmatch(r"(?:PRISTINE 10(?:\.0)?|10(?:\.0)? PRISTINE)", text):
        return "Pristine 10"
    # Do not strip qualifiers (OC, altered, authentic) or collapse Black Label
    # and Pristine into ordinary 10. No other numbers on the label are searched.
    # 12 Dec 2026 (owner's Graded-mode scan of an ACE slab, run 1fe88d42): ACE prints the number first, "10 GEM MINT".
    # It is read as "GEM MINT 10", with the same checks; it used to be unreadable, which the certificate check then
    # reported as a grade conflict.
    after = re.fullmatch(r"(\d{1,2}(?:\.[05])?) (GEM MT|GEM MINT|MINT|NEAR MINT|NM-MT|NM|EX-MT|EX|VG-EX|VG|GOOD|FAIR|POOR)", text)
    if after:
        text = f"{after.group(2)} {after.group(1)}"
    match = re.fullmatch(r"(?:(?:GEM MT|GEM MINT|MINT|NEAR MINT|NM-MT|NM|EX-MT|EX|VG-EX|VG|GOOD|FAIR|POOR|GRADE)\s+)?(\d{1,2}(?:\.[05])?)", text)
    if not match:
        return None
    try:
        value = Decimal(match.group(1))
    except InvalidOperation:
        return None
    if not 1 <= value <= 10 or value * 2 != (value * 2).to_integral_value():
        return None
    if company in {"ACE", "TAG", "BCCG"} and value != value.to_integral_value():
        return None
    if company == "BCCG" and value < 5 or company == "PSA" and value == Decimal("9.5"):
        return None
    # A contradictory descriptive/numeric grade needs a person, not a conversion.
    if text.startswith(("GEM MT ", "GEM MINT ")):
        accepted = {Decimal("9.5")} if company == "BGS" else {Decimal("9.5"), Decimal("10")} if company == "CGC" else {Decimal("10")}
        if value not in accepted:
            return None
    return format(value.normalize(), "f")


def card_numbers_agree(label: str, candidate: str) -> bool:
    """A slab may omit the denominator, but a supplied denominator must agree."""
    left, right = str(label or "").strip().lstrip("#"), str(candidate or "").strip().lstrip("#")
    if not left or not right:
        return False
    if evidence_key(left) == evidence_key(right):
        return True
    if re.fullmatch(r"\d+", left) and re.fullmatch(r"\d+\s*/\s*\d+", right):
        return left == right.split("/")[0].strip()
    return False


# Words a grading label adds around the set (game, language, filler). They are
# not set evidence, so a label such as "POKEMON SV5a JP" is compared as "SV5a".
_LABEL_NOISE = re.compile(
    r"\b(?:POK[EÉ]MON|PKMN|P\s*\.?\s*M\s*\.?|ONE\s+PIECE|DRAGON\s+BALL(?:\s+SUPER)?|DBS|FUSION\s+WORLD|"
    r"MAGIC(?:\s+THE\s+GATHERING)?|MTG|YU\s*-?\s*GI\s*-?\s*OH!?|LORCANA|DISNEY|CARD\s+GAME|TCG|"
    r"JAPANESE|JPN|JP|ENGLISH|ENG|EN|KOREAN|KOR|KR|CHINESE|CHN|CN|"
    r"SIMPLIFIED|TRADITIONAL|FRENCH|GERMAN|ITALIAN|SPANISH)\b")
# A printed set code: letters then digits, hyphen optional (OP-01 = OP01,
# SV5a, FB05, SWSH12, M2a, EB-01). Bare numbers and plain words are not codes.
_SET_CODE = re.compile(r"(?<![A-Z0-9])([A-Z]{1,6})-?(\d{1,3}[A-Z]?)(?![A-Z0-9])")
_BRACKETED = re.compile(r"[\[【(（]([^\]】)）]{2,40})[\]】)）]")


def _upper(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).upper()


def slab_label_set_codes(set_label: str) -> set[str]:
    """Set codes printed in a slab label's set line, hyphens ignored."""
    text = _LABEL_NOISE.sub(" ", _upper(set_label))
    return {a + b for a, b in _SET_CODE.findall(text)}


def slab_label_set_words(set_label: str) -> str:
    """The label's set wording without game/language words or punctuation."""
    text = _LABEL_NOISE.sub(" ", _upper(set_label))
    return " ".join(re.findall(r"[^\W_]+", text))


def candidate_set_codes(row: Mapping[str, Any]) -> set[str]:
    """Codes a library row can show: a code-shaped set id or bracketed codes in the set name."""
    codes = set()
    set_id = _upper(row.get("set_id")).strip()
    if set_id and not re.search(r"\s", set_id) and _SET_CODE.fullmatch(set_id):
        codes.add(set_id.replace("-", ""))
    for inner in _BRACKETED.findall(_upper(row.get("set_name"))):
        codes.update(a + b for a, b in _SET_CODE.findall(inner))
    return codes


def slab_candidate_rank(row: Mapping[str, Any], *, card_name: str, card_number: str, set_name: str) -> int | None:
    """Suggestion rank (higher first) or None when the label does not support the row.

    Never accepts a bare shared number. Returns:
      3  number + name + set agree
      2  number + set agree (name absent or in another script)
      1  number + exact same-script name; the label's set wording differs
    A same-script name that differs, or a printed set code that contradicts the
    row's own code, rejects. Cross-script names need a set match.
    """
    if row.get("product_type") != "CARD" or not card_numbers_agree(card_number, row.get("card_number", "")):
        return None
    name_key, candidate_name = evidence_key(card_name), evidence_key(row.get("name"))
    name_match = bool(name_key and candidate_name and name_key == candidate_name)
    def latin_only(value):
        letters = [c for c in value if c.isalpha()]
        return bool(letters) and all("LATIN" in unicodedata.name(c, "") for c in letters)
    if name_key and candidate_name and latin_only(name_key) == latin_only(candidate_name) and not name_match:
        return None
    set_key = evidence_key(set_name)
    row_set_keys = {evidence_key(row.get("set_name")), evidence_key(row.get("set_id"))} - {""}
    label_codes, row_codes = slab_label_set_codes(set_name), candidate_set_codes(row)
    words = slab_label_set_words(set_name)
    padded_row_name = " " + slab_label_set_words(row.get("set_name")) + " "
    set_match = bool(set_key and (
        set_key in row_set_keys
        or label_codes & row_codes
        or (len(evidence_key(words)) >= 6 and " " + words + " " in padded_row_name)))
    if label_codes and row_codes and not label_codes & row_codes and not set_match:
        # The label prints a different set code: evidence against, not unresolved.
        return None
    if set_match:
        return 3 if name_match else 2
    if set_key and not name_match:
        # Names may be abbreviated/translated on a slab. They are unresolved,
        # not evidence that the first result from another set is a match.
        return None
    return 1 if name_match else None


def slab_candidate_supported(row: Mapping[str, Any], *, card_name: str, card_number: str, set_name: str) -> bool:
    """Filter *suggestions*, not verification. Never accept a bare shared number.

    Cross-script names without a verified alias do not corroborate each other.
    A set name/code can corroborate an otherwise untranslated name; an exact
    same-script name with the number is shown even when the label's set wording
    differs (ranked after set-corroborated rows); a contradictory same-script
    name still rejects the suggestion. See slab_candidate_rank.
    """
    return slab_candidate_rank(row, card_name=card_name, card_number=card_number, set_name=set_name) is not None
