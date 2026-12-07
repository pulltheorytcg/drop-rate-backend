"""The ceiling table (overnight part 2, section A, 7 Dec 2026): which free signals each scan had.

For every replay scan, whether accepted or not:
  N    a number was read and it is the true card's number (the normalising rules);
  Np   a partial number was read: the true card's set code, or its digits, or N;
  M    the true card's name is in what the reader read (name band or number strip);
  P1 / P5 / P20  the true card's picture is first / top 5 / top 20 by DINOv2 over the gallery of its
       game: the true picture plus GALLERY_PER_GAME random library pictures of that game, the same
       gallery for every scan (the full library is too large for the job);
  G    the nearest gallery picture over all games is from the true card's game.
P* and G are known only where the scan kept the picture it showed for the seller's card.

Then, on the held-out part and overall, each acceptance branch's ceiling: the scans where both of
its signals are there and right (the most it could answer), and, where the replay already runs that
branch, what it actually accepted and got wrong. Read-only; nothing is stored.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

import numpy as np

GALLERY_PER_GAME = 200
GALLERY_SQL = """
select image_url, system_code
from (select image_url, system_code,
             row_number() over (partition by system_code order by md5(provider_id || ':ceiling')) as n
      from tcg.reference_cards
      where system_code = any($1::text[]) and image_url like 'https://%') g
where n <= $2
"""

BRANCHES = {
    "1_number_picture": ("N", "Pn"),
    "2_number_name": ("N", "M"),
    "3_name_picture": ("M", "P5"),
    "4_partial_number_name": ("Np", "M"),
    "5_partial_number_picture": ("Np", "P5"),
}


def _norm(text: object) -> str:
    return re.sub(r"[^0-9A-Z/]", "", str(text or "").upper())


def partial_number(truth_number: object, text: object) -> bool:
    """The strip shows the true card's set code or its digits (zero padding ignored)."""
    number = str(truth_number or "").upper()
    seen = _norm(text)
    if not number or not seen:
        return False
    if "-" in number:
        code, _, digits = number.partition("-")
        digits = re.sub(r"\D", "", digits)
        return (len(code) >= 2 and code.replace(" ", "") in seen) or (len(digits) >= 2 and digits in seen)
    left = number.split("/")[0].lstrip("0")
    return len(left) >= 2 and re.search(rf"(?<!\d)0*{left}(?!\d)", re.sub(r"[^0-9/]", " ", str(text or ""))) is not None


def rank(photo: np.ndarray, truth: np.ndarray, gallery: Sequence[np.ndarray]) -> int:
    """1-based rank of the true picture among itself and the gallery, by similarity to the photo."""
    own = float(photo @ truth)
    return 1 + sum(1 for g in gallery if float(photo @ g) > own)


def signals(row: Mapping[str, Any], name_agrees) -> dict[str, Any]:
    """The per-scan signals from the replay row (P*, G added by the caller where known)."""
    n = bool(row.get("number_read_right"))
    text = f"{row.get('strip_text') or ''} | {row.get('name_text') or ''}"
    return {"N": n, "Np": n or partial_number(row.get("truth_number"), row.get("strip_text")),
            "M": bool(row.get("truth_name")) and name_agrees(text, [row["truth_name"]]),
            "Pn": bool(row.get("truth_among_references"))}


def table(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Signal counts and branch ceilings for the held-out part and overall."""
    out: dict[str, Any] = {}
    for split, chosen in (("held_out", [r for r in rows if r["held_out"]]), ("all", list(rows))):
        sig = [r.get("signals") or {} for r in chosen]
        known_p = [s for s in sig if s.get("P1") is not None]
        part: dict[str, Any] = {
            "scans": len(chosen),
            "signals": {k: sum(1 for s in sig if s.get(k)) for k in ("N", "Np", "M", "Pn")},
            "picture_known": len(known_p),
            "picture": {k: sum(1 for s in known_p if s.get(k)) for k in ("P1", "P5", "P20", "G")},
            "branches": {}}
        for branch, (a, b) in BRANCHES.items():
            ceiling = sum(1 for s in sig if s.get(a) and s.get(b))
            entry: dict[str, Any] = {"ceiling": ceiling, "signals": f"{a}+{b}"}
            if branch == "1_number_picture":
                hits = [r for r in chosen if r.get("accepted_by") == "PICTURE"]
                entry.update(accepted=len(hits), right=sum(1 for r in hits if r.get("right")),
                             wrong=sum(1 for r in hits if not r.get("right")))
            elif branch == "2_number_name":
                hits = [r for r in chosen if r.get("name_ok")]
                entry.update(accepted=len(hits), right=sum(1 for r in hits if r.get("right")),
                             wrong=sum(1 for r in hits if not r.get("right")))
            else:
                entry["accepted"] = None if branch != "3_name_picture" else sum(
                    1 for r in chosen if r.get("name_references") is not None)
            part["branches"][branch] = entry
        # Any two independent signals (section B): number, name, picture (same-number pick or gallery top 5).
        picture = lambda s: bool(s.get("Pn") or s.get("P5"))  # noqa: E731
        part["any_two_signals"] = sum(1 for s in sig if bool(s.get("N")) + bool(s.get("M")) + picture(s) >= 2
                                      or (s.get("Np") and (s.get("M") or picture(s))))
        out[split] = part
    out["build_order"] = sorted(((v["ceiling"], k) for k, v in out["all"]["branches"].items() if v["ceiling"] >= 3),
                                reverse=True)
    return out
