"""Free reader first (overnight part 2, sections B, C and E, 7 Dec 2026).

When a free-reader branch has passed the replay gate (held-out: 0 wrong and at least 2 added; whole
set: under 2% wrong), its answer may be SHOWN FIRST. Each branch has its own setting, off by default:

  TCG_FREE_FIRST_NUMBER_PICTURE  number read + picture picks one card of that number (distinct + ORB)
  TCG_FREE_FIRST_NUMBER_NAME     number read + the printed name agrees with that number's card

What changes, and only for founder and listed test accounts: the order of the suggestions in this
scan's answer. The card the free reader names is moved first. Nothing else: the paid reader still
runs on every scan, the scan row keeps the paid reader's top card (so a Right tap records "chose
option 1", never a confirmation of the paid answer), nothing is added, priced or listed, and the
auto-accept never fires on a reordered answer (it needs the paid top card shown first).

What the seller sees (phone test 7 Dec 2026; Fable's rule, checked by tests/test_free_first.py):
  1. the paid read starts at once, in parallel with the free read (the account check runs inside the
     free task, never in front of the paid read);
  2. the free answer is shown first only if a live branch accepted it AND it was ready before the paid
     answer arrived;
  3. otherwise the paid answer is shown as soon as it arrives: there is no extra wait
     (FREE_FIRST_EXTRA_WAIT_S is 0), and a free read still running is cancelled;
  4. so a slow, hung or down reader adds 0 s to any scan.
Turning both settings off leaves the scanner exactly as it was on 6 December.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
import weakref
from typing import Any, Mapping

from .free_number_reader import bare, enabled as reader_enabled, name_agrees, name_key

log = logging.getLogger(__name__)

FREE_FIRST_EXTRA_WAIT_S = 0.0     # 7 Dec 2026: was 2 s; the free reader may only make a scan faster
BRANCH_SETTING = {"PICTURE": "ocr_free_first_number_picture", "NAME": "ocr_free_first_number_name",
                  "VARIANT_PICTURE": "ocr_free_first_variant_picture"}
BRANCH_NAME = {"PICTURE": "number_picture", "NAME": "number_name", "VARIANT_PICTURE": "variant_picture"}


def live_marker(note: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the scan row keeps when the free answer was shown first (provider_evidence.free_reader_live),
    so the founders' health card counts live answers; None when nothing was shown first."""
    if not note or not note.get("shown_first"):
        return None
    return {"used": True, "branch": BRANCH_NAME.get(str(note.get("by")), str(note.get("by")).lower()),
            "candidate_id": note.get("candidate_id")}


def wanted(settings: Any) -> bool:
    """Any free-first branch is on and the reader is configured."""
    return any(bool(getattr(settings, name, False)) for name in BRANCH_SETTING.values()) and reader_enabled(settings)


def photo_bytes(image_data_url: str) -> bytes | None:
    header, _, encoded = str(image_data_url or "").partition(",")
    if not header.startswith("data:image/") or ";base64" not in header:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None
    return data or None


_progress: "weakref.WeakKeyDictionary[asyncio.Task, dict[str, Any]]" = weakref.WeakKeyDictionary()


def track(task: "asyncio.Task", progress: dict[str, Any]) -> "asyncio.Task":
    """Remember how far this free read got (``reader_replied``, ``allowed``, ``outcome``)."""
    _progress[task] = progress
    return task


def progress_of(task: "asyncio.Task | None") -> dict[str, Any]:
    return _progress.get(task, {}) if task is not None else {}


async def wait(task: "asyncio.Task", seconds: float = FREE_FIRST_EXTRA_WAIT_S) -> dict[str, Any] | None:
    """The free reader's record if it is ready when the paid answer is, else None (then it is cancelled).

    With the default (0 s) nothing waits. A tracked task whose reader has not replied is never waited
    for, whatever ``seconds`` says."""
    progress = _progress.get(task)
    if not task.done() and (seconds <= 0 or (progress is not None and not progress.get("reader_replied"))):
        task.cancel()
        if progress is not None:
            progress["outcome"] = "LATE" if progress.get("reader_replied") else "NOT_READY"
        log.warning("FREE_FIRST_NOT_READY replied=%s", bool(progress and progress.get("reader_replied")))
        return None
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=seconds)
    except asyncio.TimeoutError:
        task.cancel()
        if progress is not None:
            progress["outcome"] = "LATE"
        log.warning("FREE_FIRST_LATE extra_wait_s=%s", seconds)
    except asyncio.CancelledError:
        if progress is not None:
            progress["outcome"] = "CANCELLED"
    except Exception as exc:  # noqa: BLE001 - the paid answer goes out unchanged
        if progress is not None:
            progress["outcome"] = type(exc).__name__ if not isinstance(exc, RuntimeError) else str(exc)[:40]
        log.warning("FREE_FIRST_FAILED code=%s", type(exc).__name__)
    return None


def failure_record(task: "asyncio.Task | None", version: str) -> dict[str, Any] | None:
    """For the shadow: what the live read's failure was, so it records that instead of reading again.
    None when no live read ran for this account (the shadow then reads as before)."""
    progress = progress_of(task)
    if not progress.get("allowed") or not progress.get("outcome"):
        return None
    outcome = str(progress["outcome"])
    late = outcome in ("NOT_READY", "LATE", "CANCELLED")
    return {"version": version, "would_accept": False, "from_live_failure": True,
            "silence_cause": "READER_LATE" if late else "READER_ERROR", "error": outcome,
            "ms_total": round((time.perf_counter() - float(progress.get("began", time.perf_counter()))) * 1000, 1)}


def _snapshot(candidate: Mapping[str, Any]) -> dict[str, Any]:
    snap = candidate.get("candidate_snapshot") or {}
    if isinstance(snap, str):
        try:
            snap = json.loads(snap)
        except ValueError:
            snap = {}
    return snap if isinstance(snap, dict) else {}


def _number(candidate: Mapping[str, Any]) -> str:
    snap = _snapshot(candidate)
    return str(snap.get("card_number") or snap.get("base_card_id") or "")


def choose(record: Mapping[str, Any], candidates: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The suggestion the free reader names, from this scan's own suggestions; None when it is not
    among them or the choice is not one card."""
    number = record.get("snapped_number")
    if not number:
        return None
    same_number = sorted((c for c in candidates if not c.get("hard_rejected") and bare(_number(c)) == bare(number)),
                         key=lambda c: float(c.get("rank") or 9999))
    if record.get("accepted_by") in ("PICTURE", "VARIANT_PICTURE"):
        pick = record.get("picture_pick") or {}
        exact = [c for c in same_number if pick.get("provider_id") and str(c.get("provider_id")) == str(pick["provider_id"])]
        if exact:
            return exact[0]
        named = [c for c in same_number if name_key(_snapshot(c).get("name")) == name_key(pick.get("name"))]
        return named[0] if named else None
    if record.get("accepted_by") == "NAME":
        text = f"{record.get('name_text') or ''} | {record.get('strip_text') or ''}"
        named = [c for c in same_number if name_agrees(text, [str(_snapshot(c).get("name") or "")])]
        cards = {name_key(_snapshot(c).get("name")) for c in named}
        return named[0] if len(cards) == 1 else None       # one card; its versions keep the paid order
    return None


def apply(result: dict[str, Any], record: Mapping[str, Any], settings: Any) -> dict[str, Any]:
    """The answer with the free reader's card first when its branch is on; otherwise unchanged
    (with a note of what the free reader would have done)."""
    by = record.get("accepted_by")
    note: dict[str, Any] = {"accepted": bool(record.get("would_accept")), "by": by, "shown_first": False}
    if not record.get("would_accept") or not by or not getattr(settings, BRANCH_SETTING.get(by, ""), False):
        note["reason"] = "NOT_ACCEPTED" if not record.get("would_accept") else "BRANCH_OFF"
        return {**result, "free_reader": note}
    candidates = list(result.get("candidates") or [])
    chosen = choose(record, candidates)
    if chosen is None:
        note["reason"] = "NOT_AMONG_SUGGESTIONS"
        return {**result, "free_reader": note}
    # 8 Dec 2026 (Sunny's recording): the chosen card used to get rank min-1, i.e. 0 when ranks start at 1,
    # and the phone sorts with `rank || 9999`, so the free card was shown LAST. Now the chosen card is moved
    # to the front and every candidate is renumbered 1..n in its existing order: no rank is ever 0 or below.
    ordered = sorted((c for c in candidates if c is not chosen), key=lambda c: float(c.get("rank") or 9999))
    reordered = [{**chosen, "rank": 1, "free_first": True},
                 *({**c, "rank": index} for index, c in enumerate(ordered, start=2))]
    note.update(shown_first=True, candidate_id=str(chosen.get("id")))
    log.warning("FREE_FIRST_SHOWN by=%s run=%s", by, (result.get("run") or {}).get("id"))
    return {**result, "candidates": reordered, "free_reader": note}
