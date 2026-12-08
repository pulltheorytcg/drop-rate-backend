"""Printing labels, worked out on read and never stored (Fable approved, 8 Dec 2026).

Same-text rows of one card number (the same set, rarity and finish) carry no base / parallel /
reprint label, so a version tile cannot say truly what is different, and the bench cannot score
the exact printing. This module labels every printing of a number from data we already hold:

* the provider id suffix: none = base, ``_pN`` = parallel or alternate release, ``_rN`` = reprint,
  ``_b`` = the back face of a double-sided card (not a printing, never labelled);
* the set: its name says promotion, premium/best, starter deck, pre-release or other product;
* the stored picture fingerprints (dhash16, 256 bits): calibrated on One Piece, reprints of the
  same art are about 16 bits apart and parallels about 107. At most ``SAME_PICTURE_MAX`` bits is
  the same picture; at least ``DIFFERENT_PICTURE_MIN`` is a different one; between is unclear.

Each printing gets a label, the evidence behind it, and a class:

* ``TEXT``: set, rarity or finish already separate it from every other printing of the number;
* ``PICTURE``: its text is the same as another printing's, but the pictures differ;
* ``SAME_ART``: its text and picture match another printing's. The label is the honest
  "Same art, different release", never a guess; these are catalogue limits (Plan 25 error book);
* ``UNCLEAR``: same text, and no picture or a distance in the unclear band: "needs a glance".

Finish is never inferred (the sources do not hold it). Nothing is stored. Founders only: the bench
and the labelling page's candidate tiles, behind ``TCG_PRINTING_LABELS_ENABLED`` (default off).
"""
from __future__ import annotations

import os
import re
from typing import Any, Iterable

SWITCH = "TCG_PRINTING_LABELS_ENABLED"
SAME_PICTURE_MAX = 30
DIFFERENT_PICTURE_MIN = 60
SAME_ART_LABEL = "Same art, different release"
CLASSES = ("TEXT", "PICTURE", "SAME_ART", "UNCLEAR")

_SUFFIX = re.compile(r"_([prb])(\d*)(?:\.png)?$")


def enabled() -> bool:
    return os.getenv(SWITCH, "false").strip().lower() in {"true", "1", "yes", "on"}


def kind(provider_id: Any) -> tuple[str, int]:
    """("base"|"p"|"r"|"b", number) from a provider id such as OP06-007_p1 or 428001:BT1-001_b.png."""
    match = _SUFFIX.search(str(provider_id or ""))
    if not match:
        return "base", 0
    return match.group(1), int(match.group(2) or 0)


def set_category(set_name: Any) -> str:
    name = str(set_name or "").lower()
    if re.search(r"pre-?release", name):
        return "PRE_RELEASE"
    if re.search(r"promo|プロモ|tournament|championship|event pack|release event", name):
        return "PROMO"
    if re.search(r"other product|限定|collection|gift|tin|premium card", name) and "premium booster" not in name:
        return "PRODUCT"
    return "SET"


def distance(a: Any, b: Any) -> int | None:
    """Hamming distance of two fingerprint bit strings ('0101...'); None when either is missing."""
    if not a or not b or len(str(a)) != len(str(b)):
        return None
    try:
        return bin(int(str(a), 2) ^ int(str(b), 2)).count("1")
    except ValueError:
        return None


def _text_label(row: dict[str, Any], base_set: Any) -> tuple[str, list[str]]:
    k, _n = kind(row.get("provider_id"))
    set_name = row.get("set_name") or row.get("set_id") or "unknown set"
    category = set_category(set_name)
    if k == "base":
        if base_set is None:
            return str(set_name), [f"set: {set_name}"]
        return "Base", [f"set: {set_name}", "no variant suffix"]
    suffix = f"suffix _{k}{_n or ''}"
    if k == "r":
        return f"Reprint – {set_name}", [suffix, f"set: {set_name}"]
    if category == "PRE_RELEASE":
        return f"Pre-release – {set_name}", [suffix, f"set: {set_name}"]
    if category == "PROMO":
        return f"Promo – {set_name} (stamp not known)", [suffix, f"set: {set_name}"]
    if category == "PRODUCT":
        return f"Product exclusive – {set_name}", [suffix, f"set: {set_name}"]
    if base_set is not None and row.get("set_id") == base_set:
        return "Parallel (alt art)", [suffix, f"same set as the base: {set_name}"]
    return f"Alt art – {set_name}", [suffix, f"set: {set_name}"]


def _text_key(row: dict[str, Any]) -> tuple:
    return (row.get("set_id") or "", row.get("rarity") or "", row.get("finish") or "")


def label_group(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Labels for every printing of one card number (one provider, game and language).

    rows: provider_id, set_id, set_name, rarity, finish, fingerprint (bit string or None).
    Returns provider_id -> {label, class, evidence, same_art_as}. Back faces are left out.
    """
    printings = [dict(r) for r in rows if kind(r.get("provider_id"))[0] != "b"]
    bases = [r for r in printings if kind(r.get("provider_id"))[0] == "base"]
    base_set = bases[0].get("set_id") if len(bases) == 1 and len(printings) > 1 else None
    out: dict[str, dict[str, Any]] = {}
    for row in printings:
        label, evidence = _text_label(row, base_set)
        ties = [o for o in printings if o is not row and _text_key(o) == _text_key(row)]
        distances = {o["provider_id"]: distance(row.get("fingerprint"), o.get("fingerprint")) for o in ties}
        same_art = sorted(pid for pid, d in distances.items() if d is not None and d <= SAME_PICTURE_MAX)
        if not ties:
            klass = "TEXT"
        elif same_art:
            klass = "SAME_ART"
            label = SAME_ART_LABEL
            evidence = evidence + [f"same set, rarity and picture as {', '.join(same_art)}"]
        elif any(d is None or d < DIFFERENT_PICTURE_MIN for d in distances.values()):
            klass = "UNCLEAR"
            evidence = evidence + ["same text as another printing; picture difference unclear: needs a glance"]
        else:
            klass = "PICTURE"
            evidence = evidence + [f"picture differs from {', '.join(sorted(distances))}"]
        out[str(row["provider_id"])] = {"label": label, "class": klass, "evidence": evidence,
                                        "same_art_as": same_art}
    # The same label on two printings whose pictures differ: number them, so each is specific.
    by_label: dict[str, list[str]] = {}
    for pid, item in out.items():
        if item["class"] in ("TEXT", "PICTURE"):
            by_label.setdefault(item["label"], []).append(pid)
    for label, pids in by_label.items():
        if len(pids) > 1:
            for index, pid in enumerate(sorted(pids, key=lambda p: (kind(p)[1], p)), start=1):
                out[pid]["label"] = f"{label} {index}"
    return out


def printing_outcome(truth_id: Any, answer_id: Any, labels: dict[str, dict[str, Any]]) -> str:
    """Bench scoring at printing level, for two printings of the same card number.

    RIGHT, NOT_SEPARABLE (both share text and picture: a catalogue limit, reported apart, not as
    wrong) or WRONG_PRINTING. A missing answer or truth is UNKNOWN.
    """
    if not truth_id or not answer_id:
        return "UNKNOWN"
    if str(truth_id) == str(answer_id):
        return "RIGHT"
    truth = labels.get(str(truth_id)) or {}
    if str(answer_id) in (truth.get("same_art_as") or []):
        return "NOT_SEPARABLE"
    return "WRONG_PRINTING"


# Every printing of the numbers asked about (same provider, game and language), with set name and
# full-card fingerprint. $1..$4 are parallel arrays of provider, system_code, language, provider_id.
GROUP_SQL = """
with asked as (
    select distinct r.provider, r.system_code, r.language, r.number_key
    from unnest($1::text[], $2::text[], $3::text[], $4::text[]) as a(provider, system_code, language, provider_id)
    join tcg.reference_cards r
      on (r.provider, r.system_code, r.language, r.provider_id) = (a.provider, a.system_code, a.language, a.provider_id)
    where coalesce(r.number_key, '') <> ''
)
select r.provider, r.system_code, r.language, r.number_key, r.provider_id, r.set_id, s.name as set_name,
       r.rarity, r.finish, f.source_hashes[1]::text as fingerprint
from asked a
join tcg.reference_cards r
  on (r.provider, r.system_code, r.language, r.number_key) = (a.provider, a.system_code, a.language, a.number_key)
left join tcg.reference_sets s
  on (s.provider, s.system_code, s.language, s.set_id) = (r.provider, r.system_code, r.language, r.set_id)
left join tcg.recognition_provider_reference_fingerprints f
  on (f.provider, f.system_code, f.language, f.provider_id) = (r.provider, r.system_code, r.language, r.provider_id)
"""


async def labels_for(connection: Any, printings: Iterable[tuple[str, str, str, str]]) -> dict[tuple, dict[str, Any]]:
    """(provider, system_code, language, provider_id) -> label, for every printing of the asked numbers."""
    asked = [tuple(str(v) for v in p) for p in printings if all(p)]
    if not asked:
        return {}
    cols = list(zip(*asked))
    rows = [dict(r) for r in await connection.fetch(GROUP_SQL, *[list(c) for c in cols])]
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["provider"], row["system_code"], row["language"], row["number_key"]), []).append(row)
    out: dict[tuple, dict[str, Any]] = {}
    for (provider, system, language, _number), members in groups.items():
        for pid, item in label_group(members).items():
            out[(provider, system, language, pid)] = item
    return out
