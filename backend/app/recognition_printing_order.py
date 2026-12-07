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

# Only an explicit marker read on the card makes a special printing come first. Test 6 Dec 2026
# (21:17): "full-card art" and "gold border" put the parallel first for Kyros, Kuzan and Silvers
# Rayleigh, but the cards were the plain printings (4 of 5 One Piece cards); on Fusion World and
# Masters full-card art is the normal layout. The "Which version?" row shows the rest by artwork.
_SPECIAL_ART = re.compile(
    r"textured|parallel|alternate[-\s]?art|alt[-\s]?art|\bsp\b|special card|manga",
    re.IGNORECASE,
)
_SIGNATURE = re.compile(r"signature|signed|autograph|handwritten (?:inscription|name|marking|text)", re.IGNORECASE)
_PARALLEL_ROW = re.compile(r"\bparallel\b|alternate art|alt[-\s]?art|\bsp\b|special|manga", re.IGNORECASE)
_REPRINT_ROW = re.compile(r"\breprint\b", re.IGNORECASE)
_PROVIDER_PARALLEL = re.compile(r"_p\d+$", re.IGNORECASE)
_PROVIDER_REPRINT = re.compile(r"_r\d+$", re.IGNORECASE)
# Video review 4 Dec: "Pre-Release Cards" rows came first for six Dragon Ball cards
# (Rage Shenron, Vegeta Lone Saiyan Warrior, Omega Shenron, Mijorin, Sarta, Trunks)
# though no pre-release stamp was read. Such a printing comes first only when the
# reader read the stamp; otherwise it is offered after the card's other printings.
_PRERELEASE_ROW = re.compile(r"pre[-\s]?release", re.IGNORECASE)
_PROVIDER_PRERELEASE = re.compile(r"_PR\d*(?:\.[a-z]+)?$", re.IGNORECASE)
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


def described_prerelease(observation: RecognitionObservation) -> bool:
    return bool(_PRERELEASE_ROW.search(" ".join([_described(observation), *observation.ocr_lines])))


def printing_kind(candidate: dict[str, Any]) -> str:
    """BASE, PARALLEL (parallel / SP / alternate art), REPRINT or PRERELEASE."""
    card = _card(candidate)
    text = " ".join(str(card.get(key) or "") for key in ("name", "variant", "art_treatment"))
    provider_id = str(candidate.get("provider_id") or card.get("provider_id") or "")
    # Phone test 7 Dec 2026 (Bonney OP12-118, Shanks OP06-007, Kuzan OP02-121): catalogue rows made from
    # the card library carry the library's id as their variant ("OP12-118_p2") and no provider id, so a
    # parallel was counted as the plain printing and offered first. The variant's suffix counts too.
    variant = str(card.get("variant") or "").strip()
    if variant and (_PROVIDER_PARALLEL.search(variant) or _PROVIDER_REPRINT.search(variant)):
        provider_id = provider_id or variant
    if _PROVIDER_PRERELEASE.search(provider_id) or _PRERELEASE_ROW.search(f"{text} {card.get('set_name') or ''}"):
        return "PRERELEASE"
    if _PROVIDER_PARALLEL.search(provider_id) or _PARALLEL_ROW.search(text):
        return "PARALLEL"
    if _PROVIDER_REPRINT.search(provider_id) or _REPRINT_ROW.search(text):
        return "REPRINT"
    return "BASE"


# 5 Dec 2026, run 1f452254 (Kid & Killer EB01-003, the Regionals participation card): the reader
# read "REGIONALS" with no winner text, but a generic "Promotion card" row tied at 1.00 with the
# named "(Offline Regional Participation Pack ...)" row and came first. Event printings of one
# number: participation first unless the card says WINNER / FINALIST / CHAMPION / TOP n / JUDGE.
_EVENT_STAMP = re.compile(r"regionals?|championship|treasure\s*cup|store\s*(?:tournament|championship)|flagship"
                          r"|premier\s*tournament|nationals?|world\s*finals?|celebration", re.IGNORECASE)
_WINNER_TEXT = re.compile(r"\bwinner\b|finalist|\bchampion\b|\btop\s*\d+|\bjudge\b|\b(?:1st|2nd|3rd)\s*place",
                          re.IGNORECASE)
_PARTICIPATION = re.compile(r"participa", re.IGNORECASE)
_GENERIC_SET = re.compile(r"^\s*(?:promotion\s*cards?|promo(?:tion)?s?)\s*$", re.IGNORECASE)


def described_event(observation: RecognitionObservation) -> tuple[bool, bool]:
    """(an event stamp is printed on the card, winner/finalist-type text is printed on it)."""
    text = " ".join([_described(observation), *observation.ocr_lines])
    return bool(_EVENT_STAMP.search(text)), bool(_WINNER_TEXT.search(text))


def event_role(candidate: dict[str, Any]) -> str | None:
    """WINNER (winner/finalist/champion/top/judge printing), PARTICIPATION, or None (not said)."""
    card = _card(candidate)
    # A winner-type label read from the official picture (reference_event_labels) is the surest
    # source. A PARTICIPATION label is not: it only means a stamp was seen and no winner word was
    # read (pass 2, 5 Dec 2026, read FINALIST card EB01-003_p3 as participation). Alone it counts as
    # "not said", so it never puts a row ahead of a sibling whose role is unknown; it still sorts
    # against known winner rows, which move on their own label.
    labelled = str(card.get("event_role") or "").upper()
    if labelled in {"FINALIST", "CHAMPION", "TOP", "JUDGE", "WINNER"}:
        return "WINNER"
    text = " ".join(str(card.get(key) or "") for key in ("name", "variant", "set_name", "art_treatment", "event_label"))
    if _WINNER_TEXT.search(text):
        return "WINNER"
    if _PARTICIPATION.search(text):
        return "PARTICIPATION"
    return None


def generic_printing(candidate: dict[str, Any]) -> bool:
    """A row that names nothing about its printing: the bare card name in a generic promotion set."""
    card = _card(candidate)
    name = str(card.get("name") or "")
    return _base_name(name) == re.sub(r"[^0-9a-z]", "", name.casefold()) and bool(
        _GENERIC_SET.match(str(card.get("set_name") or "")))


def order_event_printings(
    observation: RecognitionObservation, candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Within the first suggestion's number and name: the event role the card shows first, and a
    named printing ahead of a generic one on an exact score tie. Returns (candidates, changed)."""
    viable = [candidate for candidate in candidates if not candidate.get("hard_rejected")]
    if not viable:
        return candidates, False
    event, winner = described_event(observation)
    def number(candidate):
        card = _card(candidate)
        return collector_key(card.get("card_number") or card.get("base_card_id"))
    first = viable[0]
    key = (number(first), _base_name(_card(first).get("name")))
    if not key[0] or not key[1]:
        return candidates, False
    group = [c for c in viable if (number(c), _base_name(_card(c).get("name"))) == key]
    if len(group) < 2:
        return candidates, False
    if event:
        wanted, unwanted = ("WINNER", "PARTICIPATION") if winner else ("PARTICIPATION", "WINNER")
        role_rank = {wanted: 0, None: 1, unwanted: 2}
    else:
        role_rank = {"PARTICIPATION": 0, None: 0, "WINNER": 0}
    role_sorted = sorted(group, key=lambda c: role_rank.get(event_role(c), 1))   # stable
    position = {id(c): i for i, c in enumerate(role_sorted)}
    def score(c):
        return round(float(c.get("score") or 0.0), 4)
    first_of_tie: dict[tuple, int] = {}
    for c in role_sorted:
        first_of_tie.setdefault((role_rank.get(event_role(c), 1), score(c)), position[id(c)])
    # Exact ties sit together at their first slot, a generic row after the named ones; nothing else moves.
    ordered_group = sorted(role_sorted, key=lambda c: (
        role_rank.get(event_role(c), 1), first_of_tie[(role_rank.get(event_role(c), 1), score(c))],
        1 if generic_printing(c) else 0, position[id(c)]))
    if [id(c) for c in ordered_group] == [id(c) for c in group]:
        return candidates, False
    slots = iter(ordered_group)
    in_group = {id(c) for c in group}
    return [next(slots) if id(c) in in_group else c for c in candidates], True


# Owner slab test 5 Dec 2026 (ACE 590532, Nico Robin OP01-017): the grading label read "ONE PIECE
# FILM RED" / "PREMIUM CARD COLLECTION", yet a Parallel library row came first and the catalogue's
# "Nico Robin (Premium Card Collection -ONE PIECE FILM RED Edition-)" second. On a slab, the
# label's product / edition words strongly prefer the printing whose name or set carries them.
_LABEL_MARKER = re.compile(r"^\s*grading\s+label\s*:\s*(.+)$", re.IGNORECASE)
_LABEL_GRADE = re.compile(r"\b(?:gem\s*mi?n?t|gem\s*mt|mint|pristine|near\s*mint|nm|ex|vg|good|fair|poor|authentic|"
                          r"black\s*label)\b|^\W*\d{1,2}(?:\.5)?\W*$", re.IGNORECASE)


def label_edition_keys(observation: RecognitionObservation) -> list[str]:
    """Product / edition phrases from a slab's grading label, as comparison keys (game words removed)."""
    from .slab_evidence import evidence_key, slab_label_set_words  # noqa: PLC0415
    if str(getattr(observation, "object_type", "") or "") != "GRADED_CARD":
        return []
    name_key = evidence_key(getattr(observation, "name_english_guess", "") or observation.name_guess)
    keys = []
    for marker in observation.visible_markers:
        found = _LABEL_MARKER.match(str(marker))
        if not found or _LABEL_GRADE.search(found.group(1)) or re.search(r"\d{5,}", found.group(1)):
            continue
        key = evidence_key(slab_label_set_words(found.group(1)))
        if len(key) >= 6 and key != name_key and key not in keys:
            keys.append(key)
    return keys


def order_label_edition(
    observation: RecognitionObservation, candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Within the first suggestion's number and name, rows that carry the label's edition words first."""
    from .slab_evidence import evidence_key  # noqa: PLC0415
    keys = label_edition_keys(observation)
    viable = [candidate for candidate in candidates if not candidate.get("hard_rejected")]
    if not keys or not viable:
        return candidates, False
    def number(candidate):
        card = _card(candidate)
        return collector_key(card.get("card_number") or card.get("base_card_id"))
    key = (number(viable[0]), _base_name(_card(viable[0]).get("name")))
    if not key[0] or not key[1]:
        return candidates, False
    group = [c for c in viable if (number(c), _base_name(_card(c).get("name"))) == key]
    def carries(candidate):
        card = _card(candidate)
        text = evidence_key(" ".join(str(card.get(k) or "") for k in ("name", "variant", "set_name", "art_treatment")))
        return any(phrase in text for phrase in keys)
    carrying = [c for c in group if carries(c)]
    if not carrying or len(carrying) == len(group):
        return candidates, False
    ordered_group = carrying + [c for c in group if not carries(c)]
    if [id(c) for c in ordered_group] == [id(c) for c in group]:
        return candidates, False
    slots = iter(ordered_group)
    in_group = {id(c) for c in group}
    return [next(slots) if id(c) in in_group else c for c in candidates], True


def order_by_description(
    observation: RecognitionObservation, candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Reorder the first suggestion's printings by what the reader described, then by the event
    stamp it read; return new flags."""
    ordered, flags = _order_by_art(observation, candidates)
    ordered, changed = order_event_printings(observation, ordered)
    ordered, edition_changed = order_label_edition(observation, ordered)
    changed = changed or edition_changed
    if changed and PRINTING_FROM_DESCRIPTION not in flags:
        flags = [*flags, PRINTING_FROM_DESCRIPTION]
    return ordered, flags


def _order_by_art(
    observation: RecognitionObservation, candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Reorder the first suggestion's printings by the art the reader described; return new flags."""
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
    rank["PRERELEASE"] = -1 if described_prerelease(observation) else 3
    ordered_group = sorted(group, key=lambda candidate: rank[printing_kind(candidate)])
    slots = iter(ordered_group)
    in_group = {id(candidate) for candidate in group}
    reordered = [next(slots) if id(candidate) in in_group else candidate for candidate in candidates]
    if ordered_group[0] is first:
        # The description agrees with the first suggestion: nothing decided here.
        return candidates, flags
    return reordered, [*flags, PRINTING_FROM_DESCRIPTION]
