"""The label record for one proposed span, its checks, and the append-only store.

Labels live in <bench>/labels/<folder>.jsonl (private, never commit). The file is
append-only: saving a span again adds a new line and the last line for a span wins,
so earlier answers (for example Claude's first pass before the owner confirmed) stay
on record.

Fields (plan 21b section 6.1 step 2, plus who labelled it and how sure they were):
    span_id, folder, first_frame, last_frame        copied from the span
    shown              card_front | card_back | slab | several_cards | not_a_card | nothing
    ref_key            the true card from the local export, or null
    card               {name, set, number, language, system_code} copied from the export
    candidates         ref_keys still in play when the card is narrowed down but not certain
    not_in_drop_rate   true when a card is clearly shown but Drop Rate does not hold it
    note               free text (what it is when not in Drop Rate, what is uncertain)
    printing_knowable  yes | no | unsure  (can the exact printing be told from the video?)
    grader, grade      as printed on a slab label, else null
    tags               subset of common.TAGS
    corners            [{frame, points: [[x, y] x4]}], x and y as fractions of the frame
    same_as_previous   this span continues the previous span's appearance (wobble split)
    labelled_by        "owner" or the model name, for example "claude-opus-5-5"
    confidence         high | medium | low
    needs_owner        true when the owner should confirm it
    owner_question     what to look at, in plain words
    owner_cannot_tell  the owner looked and cannot tell which exact card or printing it is
                       (1 Dec 2026: "a lot of these questions I can't actually tell"). The
                       candidates stay; the span is scored as unresolved, never as a known card;
                       it is not put to the owner again
    labelled_at        ISO time
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from common import SHOWN, TAGS

CARD_SHOWN = {"card_front", "slab"}
PRINTING = {"yes", "no", "unsure"}
CONFIDENCE = {"high", "medium", "low"}
REF_KEY_RE = re.compile(r"^r:[0-9a-f]{32}$")


class LabelError(ValueError):
    pass


def validate(label: dict, span: dict, known_keys: set[str] | None = None) -> dict:
    """Return a clean copy of `label` for `span`, or raise LabelError."""
    out: dict = {
        "span_id": span["span_id"], "folder": span["folder"],
        "first_frame": int(span["first_frame"]), "last_frame": int(span["last_frame"]),
    }
    shown = label.get("shown")
    if shown not in SHOWN:
        raise LabelError(f"shown must be one of {SHOWN}")
    out["shown"] = shown

    ref_key = label.get("ref_key") or None
    if ref_key is not None:
        if not REF_KEY_RE.match(ref_key):
            raise LabelError("ref_key must look like r:<32 hex>")
        if known_keys is not None and ref_key not in known_keys:
            raise LabelError("ref_key is not in the local card export")
        if shown not in CARD_SHOWN:
            raise LabelError("a ref_key needs shown = card_front or slab")
    out["ref_key"] = ref_key
    card = label.get("card") or None
    if card is not None and not isinstance(card, dict):
        raise LabelError("card must be an object")
    out["card"] = {k: str(card.get(k, "")) for k in ("name", "set", "number", "language", "system_code")} if card else None

    candidates = label.get("candidates") or []
    if not isinstance(candidates, list) or not all(isinstance(c, str) and REF_KEY_RE.match(c) for c in candidates):
        raise LabelError("candidates must be a list of ref_keys")
    if known_keys is not None and any(c not in known_keys for c in candidates):
        raise LabelError("a candidate is not in the local card export")
    out["candidates"] = list(dict.fromkeys(candidates))

    nidr = bool(label.get("not_in_drop_rate"))
    if nidr and ref_key:
        raise LabelError("not_in_drop_rate and ref_key cannot both be set")
    if nidr and shown not in CARD_SHOWN:
        raise LabelError("not_in_drop_rate needs shown = card_front or slab")
    out["not_in_drop_rate"] = nidr
    out["note"] = str(label.get("note") or "")[:500]

    printing = label.get("printing_knowable") or "unsure"
    if printing not in PRINTING:
        raise LabelError(f"printing_knowable must be one of {sorted(PRINTING)}")
    out["printing_knowable"] = printing
    out["grader"] = (str(label["grader"]).strip() or None) if label.get("grader") else None
    out["grade"] = (str(label["grade"]).strip() or None) if label.get("grade") else None
    if (out["grader"] or out["grade"]) and shown != "slab":
        raise LabelError("grader and grade are only for slabs")

    tags = label.get("tags") or []
    bad = [t for t in tags if t not in TAGS]
    if bad:
        raise LabelError(f"unknown tags: {bad}")
    out["tags"] = sorted(set(tags), key=TAGS.index)

    corners = label.get("corners") or []
    for c in corners:
        pts = c.get("points") if isinstance(c, dict) else None
        if not isinstance(c.get("frame"), int) or not isinstance(pts, list) or len(pts) != 4 or not all(
                isinstance(p, list) and len(p) == 2 and all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in p)
                for p in pts):
            raise LabelError("corners must be [{frame: int, points: [[x,y] x4]}] with x, y in 0..1")
        if not int(span["first_frame"]) <= c["frame"] <= int(span["last_frame"]):
            raise LabelError("a corner frame is outside the span")
    out["corners"] = corners

    out["same_as_previous"] = bool(label.get("same_as_previous"))
    by = str(label.get("labelled_by") or "").strip()
    if not by:
        raise LabelError("labelled_by is required")
    out["labelled_by"] = by
    conf = label.get("confidence")
    if conf not in CONFIDENCE:
        raise LabelError(f"confidence must be one of {sorted(CONFIDENCE)}")
    out["confidence"] = conf
    out["needs_owner"] = bool(label.get("needs_owner"))
    out["owner_question"] = str(label.get("owner_question") or "")[:300]
    if out["needs_owner"] and not out["owner_question"]:
        raise LabelError("needs_owner needs an owner_question")
    out["owner_cannot_tell"] = bool(label.get("owner_cannot_tell"))
    if out["owner_cannot_tell"]:
        if out["needs_owner"]:
            raise LabelError("owner_cannot_tell and needs_owner cannot both be set")
        if ref_key or nidr:
            raise LabelError("owner_cannot_tell is for a card whose identity is not known")
        if shown not in CARD_SHOWN and shown != "several_cards":
            raise LabelError("owner_cannot_tell needs shown = card_front, slab or several_cards")
    if shown in CARD_SHOWN and not ref_key and not nidr and not out["needs_owner"] and not out["owner_cannot_tell"]:
        raise LabelError("a card with no ref_key must be not_in_drop_rate, needs_owner or owner_cannot_tell")
    out["labelled_at"] = label.get("labelled_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")
    return out


def append(path: Path, labels: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for label in labels:
            fh.write(json.dumps(label, ensure_ascii=False) + "\n")
