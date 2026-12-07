"""The picture check on the paid reader's answer, before it is shown first (7 Dec 2026, off by default).

Phone test 7 Dec 2026: the paid reader's first suggestion was the wrong version (Luffy OP10-111 shown
plain, the card was the parallel) or the wrong card (Piccolo shown as Pui Pui). The free reader already
asks the picture (the reader service's /v1/pick: DINOv2 on the whole card and on the art region, plus
ORB feature matches) before it shows a card. This module asks the same of the paid answer:

* versions: the first suggestion's printings (same number, same name) with different reference
  pictures. The printing whose art region is clearly closest (it leads the next by the version margin)
  and that ORB also picks comes first.
* cards: the first few different cards. The production rule "distinct + ORB" (free_number_reader.
  picture_verdict, no wrong accepts on the held-out replay) decides; its card comes first.

Order only; the scan's decision, flags and stored rows are unchanged and nothing is auto-accepted. A
failure or timeout leaves the answer as it was. The note "picture_check" says what was checked and
what moved. Off unless TCG_PAID_PICTURE_CHECK_ENABLED; the version margin is to be set from the
VERSION_ART_REPLAY measurement before it is switched on.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping, Sequence

from .free_first import _number, _snapshot
from .free_number_reader import bare, name_key, picture_verdict

log = logging.getLogger(__name__)

PICK_WAIT_SECONDS = 4.0          # the paid answer never waits longer than this for the picture
MAX_VERSIONS = 8
MAX_CARDS = 4


def wanted(settings: Any) -> bool:
    return bool(getattr(settings, "paid_picture_check_enabled", False)
                and getattr(settings, "ocr_reader_url", None) and getattr(settings, "ocr_reader_secret", None))


def _image(candidate: Mapping[str, Any]) -> str | None:
    snap = _snapshot(candidate)
    url = snap.get("reference_image_url") or snap.get("image_url") or candidate.get("image_url")
    return str(url) if isinstance(url, str) and url.startswith("https://") else None


def _base_name(candidate: Mapping[str, Any]) -> str:
    from .recognition_printing_order import _base_name as base  # noqa: PLC0415 - the printing order's own rule
    return base(_snapshot(candidate).get("name"))


def _ordered(candidates: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    viable = [c for c in candidates if not c.get("hard_rejected")]
    return sorted(viable, key=lambda c: float(c.get("rank") if c.get("rank") is not None else 9999))


def versions(candidates: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The first suggestion's printings with their own reference pictures (one per picture), first first."""
    ordered = _ordered(candidates)
    if not ordered:
        return []
    first = ordered[0]
    key = (bare(_number(first)), _base_name(first))
    if not key[0] or not key[1]:
        return []
    out, seen = [], set()
    for c in ordered:
        url = _image(c)
        if url and (bare(_number(c)), _base_name(c)) == key and url.split("?")[0] not in seen:
            seen.add(url.split("?")[0])
            out.append(c)
    return out[:MAX_VERSIONS] if len(out) >= 2 else []


def cards(candidates: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The first few different cards (one row each, the best ranked), each with a reference picture."""
    out, seen = [], set()
    for c in _ordered(candidates):
        name = name_key(_snapshot(c).get("name"))
        if name and name not in seen and _image(c):
            seen.add(name)
            out.append(c)
    return out[:MAX_CARDS] if len(out) >= 2 else []


def version_pick(reply: Mapping[str, Any], count: int, margin: float) -> int | None:
    """The index whose art region leads the next by ``margin`` and that ORB also picks; else None."""
    scores = [s for s in (reply.get("scores") or []) if "art" in s and 0 <= int(s.get("index", -1)) < count]
    if len(scores) < 2:
        return None
    art = sorted(scores, key=lambda s: (-float(s["art"]), int(s["index"])))
    if float(art[0]["art"]) - float(art[1]["art"]) < margin:
        return None
    orb = max(scores, key=lambda s: (int(s.get("orb") or 0), -int(s["index"])))
    if int(orb.get("orb") or 0) <= 0 or int(orb["index"]) != int(art[0]["index"]):
        return None
    return int(art[0]["index"])


def _first(result: dict[str, Any], chosen: Mapping[str, Any], note: dict[str, Any]) -> dict[str, Any]:
    candidates = list(result.get("candidates") or [])
    lowest = min(float(c.get("rank") or 0) for c in candidates) if candidates else 0
    reordered = [{**c, "rank": lowest - 1, "picture_first": True} if c is chosen else c for c in candidates]
    note.update(moved=True, candidate_id=str(chosen.get("id")))
    log.warning("PAID_PICTURE_FIRST by=%s run=%s", note.get("by"), (result.get("run") or {}).get("id"))
    return {**result, "candidates": reordered, "picture_check": note}


async def check(result: dict[str, Any], data: bytes | None, settings: Any, pick=None) -> dict[str, Any]:
    """The answer with the picture's version or card first when it is clear; otherwise unchanged."""
    if not data or not wanted(settings) or result.get("free_reader", {}).get("shown_first"):
        return result
    if pick is None:
        from .free_number_reader import _pick as pick  # noqa: PLC0415
    candidates = list(result.get("candidates") or [])
    note: dict[str, Any] = {"moved": False}
    try:
        group = versions(candidates)
        if group:
            note["by"] = "VERSION"
            reply = await asyncio.wait_for(pick(data, [_image(c) for c in group], settings), PICK_WAIT_SECONDS)
            index = version_pick(reply, len(group), settings.paid_picture_version_margin_bps / 10000)
            note["references"] = len(group)
            if index is not None and group[index] is not group[0]:
                return _first(result, group[index], note)
            note["reason"] = "FIRST_KEPT" if index == 0 else "NOT_CLEAR"
            return {**result, "picture_check": note}
        rows = cards(candidates)
        if rows:
            note["by"] = "CARD"
            refs = [{"name": _snapshot(c).get("name"), "provider_id": c.get("provider_id"),
                     "card_number": _number(c)} for c in rows]
            reply = await asyncio.wait_for(pick(data, [_image(c) for c in rows], settings), PICK_WAIT_SECONDS)
            verdict = picture_verdict(reply, refs, margin=settings.ocr_picture_margin_bps / 10000,
                                      floor=settings.ocr_picture_floor_bps / 10000)
            note["references"] = len(rows)
            top = verdict.get("picture_pick") or {}
            index = next((i for i, r in enumerate(refs)
                          if r["name"] == top.get("name") and r["provider_id"] == top.get("provider_id")), None)
            if verdict.get("picture_accepts") and index:
                return _first(result, rows[index], note)
            note["reason"] = "FIRST_KEPT" if verdict.get("picture_accepts") else "NOT_CLEAR"
            return {**result, "picture_check": note}
        note["reason"] = "NOTHING_TO_CHECK"
    except Exception as exc:  # noqa: BLE001 - the paid answer is never held up or lost
        note["reason"] = "ERROR"
        note["error"] = type(exc).__name__ if not isinstance(exc, RuntimeError) else str(exc)[:40]
    return {**result, "picture_check": note}
