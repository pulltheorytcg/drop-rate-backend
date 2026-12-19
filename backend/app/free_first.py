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
# 8 Dec 2026: "NAME_BAND" is the number + name rule with the name read where the game prints it; it is
# shown under the same branch as "NAME" (its own read is off unless TCG_FREE_READER_NAME_BAND_ENABLED).
BRANCH_SETTING = {"PICTURE": "ocr_free_first_number_picture", "NAME": "ocr_free_first_number_name",
                  "NAME_BAND": "ocr_free_first_number_name", "VARIANT_PICTURE": "ocr_free_first_variant_picture"}
BRANCH_NAME = {"PICTURE": "number_picture", "NAME": "number_name", "NAME_BAND": "number_name",
               "VARIANT_PICTURE": "variant_picture"}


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


def core_name(name: object, number: object) -> str:
    """A catalogue name without a seller-listing suffix naming its own number: "Vegeta (Mini) : DA - FP-047
    (Tournament Pack 07)" -> "Vegeta (Mini) : DA" (8 Dec 2026: the card prints only the core, so the free reader's
    read never matched that suggestion). A " - " part that does not carry the card's number is kept."""
    text = str(name or "")
    head, sep, tail = text.partition(" - ")
    return head if sep and number and bare(str(number)) in bare(tail) else text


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
    if record.get("accepted_by") in ("NAME", "NAME_BAND"):
        text = f"{record.get('name_text') or ''} | {record.get('strip_text') or ''} | {record.get('name_band_text') or ''}"
        named = [c for c in same_number if name_agrees(text, [core_name(_snapshot(c).get("name"), number)])]
        cards = {name_key(core_name(_snapshot(c).get("name"), number)) for c in named}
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


# --- The early sheet (8 Dec 2026, TCG_FREE_FIRST_EARLY_SHEET) ---------------------------------------------------

EARLY_PRINTINGS_SQL = """
select distinct on (r.image_url) r.provider, r.system_code, r.provider_id, r.name, r.card_number, r.language, r.set_id,
       s.name as set_name, r.rarity, r.image_url
from tcg.reference_cards r
left join tcg.reference_sets s
  on (s.provider, s.system_code, s.language, s.set_id) = (r.provider, r.system_code, r.language, r.set_id)
where upper(r.card_number) = any($1::text[]) and r.image_url like 'https://%'
order by r.image_url, r.provider_id
limit 40
"""
EARLY_MAX_PRINTINGS = 12


async def early_card(connection: Any, record: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the phone shows early: the card the free reader accepted (number, name) and every printing of it the
    card library holds, as version tiles. Nothing is preselected (Fable, 8 Dec: not until the bench shows the
    picture check right at printing level with 0 wrong); the picture's own pick is sent as information only."""
    from .free_number_reader import _candidates, number_forms  # noqa: PLC0415
    number = record.get("snapped_number")
    if not number or not record.get("would_accept"):
        return None
    pick = record.get("picture_pick") or {}
    # The late name read (NAME_BAND) keeps the name it read in name_band_text, as choose() reads it.
    text = f"{record.get('name_text') or ''} | {record.get('strip_text') or ''} | {record.get('name_band_text') or ''}"
    names = (await _candidates(connection, [number])).get(number) or set()
    agreeing = sorted(n for n in names if name_agrees(text, [n]))
    # 11 Dec 2026 (owner's live scan 2a3ee555, Kyros OP10-046): the picture picked a Japanese printing (the same art as
    # the English one) and its name "キュロス" was shown, though the strip read "Kyros". A picture cannot tell the
    # language: its name stands only when the read agrees with it, or when no name agrees at all.
    name = pick.get("name") if pick.get("name") and (not agreeing or pick.get("name") in agreeing) else None
    name = name or (agreeing[0] if agreeing else None)
    if not name:
        return None
    rows = [dict(r) for r in await connection.fetch(EARLY_PRINTINGS_SQL, number_forms(number))]
    mine = name_key(name)
    printings = [r for r in rows if name_key(r.get("name")) and (name_key(r.get("name")) == mine
                                                                 or mine in name_key(r.get("name"))
                                                                 or name_key(r.get("name")) in mine)]
    printings.sort(key=lambda r: (str(r.get("language") or ""), str(r.get("set_id") or ""), str(r.get("provider_id") or "")))
    printings = await _tiles(connection, printings[:EARLY_MAX_PRINTINGS])
    # English words for Japanese printings on the tiles (19 Dec 2026; switch off by default). The
    # name matching above read the stored text.
    from . import english_display  # noqa: PLC0415
    printings = await english_display.overlay(connection, printings)
    return {"card": {"number": number, "name": name, "language": pick.get("language")},
            "printings": [{k: r.get(k) for k in ("provider", "provider_id", "set_id", "set_name", "rarity", "language",
                                                 "image_url", "reference_image_path", "printing_label")}
                          for r in printings],
            "by": record.get("accepted_by"), "picture_pick": pick.get("provider_id")}


# "Mine isn't here" (Fable, 8 Dec 2026): every printing we hold for the card number, library and catalogue, nothing
# collapsed, filtered or capped, each with its printing label, in the shape the scanner's search chooses from.
ALL_LIBRARY_PRINTINGS_SQL = """
select r.provider, r.system_code, r.language, r.provider_id, r.name, r.card_number, r.set_id, s.name as set_name,
       r.rarity, r.image_url
from tcg.reference_cards r
left join tcg.reference_sets s
  on (s.provider, s.system_code, s.language, s.set_id) = (r.provider, r.system_code, r.language, r.set_id)
where upper(r.card_number) = any($1::text[])
order by r.system_code, r.language, r.set_id nulls last, r.provider_id
limit 80
"""
ALL_CATALOGUE_PRINTINGS_SQL = """
select p.id, p.name, p.set_name, p.card_number, p.variant, p.rarity, p.language, pr.system_code,
       coalesce(array_agg(m.provider_id) filter (where m.provider_id is not null), '{}') as provider_ids
from tcg.catalogue_products p
join tcg.catalogue_product_profiles pr on pr.catalogue_id = p.id
left join tcg.provider_catalogue_mappings m on m.catalogue_id = p.id and m.match_status = 'VERIFIED'
where p.product_type = 'CARD' and upper(p.card_number) = any($1::text[])
group by p.id, pr.system_code
order by p.language, p.set_name, p.id
limit 80
"""


async def all_versions(connection: Any, number: str) -> list[dict[str, Any]]:
    """Every printing of the number: catalogue cards first (each with the library printings it links), then library
    printings no catalogue card holds yet. Each has its printing label (printing_labels.py) and the fields the
    scanner's search result has (catalogue_id, or reference_selection for a library printing)."""
    from .free_number_reader import number_forms  # noqa: PLC0415
    from . import printing_labels  # noqa: PLC0415
    forms = number_forms(number)
    library = [dict(r) for r in await connection.fetch(ALL_LIBRARY_PRINTINGS_SQL, forms)]
    catalogue = [dict(r) for r in await connection.fetch(ALL_CATALOGUE_PRINTINGS_SQL, forms)]
    try:
        labels = await printing_labels.labels_for(connection, [(r["provider"], r["system_code"], r["language"], r["provider_id"])
                                                               for r in library])
    except Exception as exc:  # noqa: BLE001 - versions without labels are still every version
        log.warning("EARLY_VERSIONS_LABELS_FAILED code=%s", type(exc).__name__)
        labels = {}

    def label_of(ref):
        item = labels.get((ref["provider"], ref["system_code"], ref["language"], ref["provider_id"])) or {}
        return item.get("label")

    from .catalogue_browser import with_artwork_path  # noqa: PLC0415 - pictures through our own proxy

    def picture_of(ref):
        return with_artwork_path({**ref, "source_kind": "REFERENCE"}).get("reference_image_path")
    by_pid = {r["provider_id"]: r for r in library}
    linked: set[str] = set()
    out = []
    for c in catalogue:
        refs = [by_pid[p] for p in c.get("provider_ids") or [] if p in by_pid]
        linked.update(r["provider_id"] for r in refs)
        out.append({"key": f"catalogue:{c['id']}", "source_kind": "CATALOGUE", "catalogue_id": str(c["id"]),
                    "name": c["name"], "card_number": c["card_number"], "set_name": c["set_name"], "variant": c["variant"],
                    "rarity": c["rarity"], "language": c["language"], "system_code": c["system_code"],
                    "image_url": next((r["image_url"] for r in refs if r.get("image_url")), None),
                    "reference_image_path": next((picture_of(r) for r in refs if picture_of(r)), None),
                    "printing_label": next((label_of(r) for r in refs if label_of(r)), None)})
    for r in library:
        if r["provider_id"] in linked:
            continue
        out.append({"key": f"reference:{r['provider']}:{r['provider_id']}", "source_kind": "REFERENCE",
                    "requires_materialization": True, "provider": r["provider"], "system_code": r["system_code"],
                    "language": r["language"], "provider_id": r["provider_id"], "name": r["name"],
                    "card_number": r["card_number"], "set_name": r.get("set_name"), "rarity": r["rarity"],
                    "image_url": r["image_url"], "reference_image_path": picture_of(r), "printing_label": label_of(r)})
    # English words for Japanese printings (19 Dec 2026; english_display, switch off by default).
    from . import english_display  # noqa: PLC0415
    return await english_display.overlay(connection, out)


async def _tiles(connection: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each version tile's picture through our own image proxy (8 Dec 2026, live check: the publisher's site refuses
    cross-site loads, so a raw image URL drew a blank tile) and its printing label (printing_labels.py)."""
    from .catalogue_browser import with_artwork_path  # noqa: PLC0415
    from . import printing_labels  # noqa: PLC0415
    try:
        labels = await printing_labels.labels_for(connection, [(r.get("provider"), r.get("system_code"), r.get("language"),
                                                                 r.get("provider_id")) for r in rows])
    except Exception as exc:  # noqa: BLE001 - tiles without labels still show set and rarity
        log.warning("EARLY_TILE_LABELS_FAILED code=%s", type(exc).__name__)
        labels = {}
    out = []
    for r in rows:
        item = with_artwork_path({**r, "source_kind": "REFERENCE"})
        label = labels.get((r.get("provider"), r.get("system_code"), r.get("language"), r.get("provider_id"))) or {}
        out.append({**r, "reference_image_path": item.get("reference_image_path"), "printing_label": label.get("label")})
    return out


def early_agrees(early: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """The paid answer's first card is the card shown early (same number, same name)."""
    candidates = [c for c in (result.get("candidates") or []) if not c.get("hard_rejected")]
    if not candidates:
        return False
    top = _snapshot(candidates[0])
    a, b = name_key(top.get("name")), name_key(early.get("name"))
    return (bare(_number(candidates[0])) == bare(early.get("number"))
            and bool(a and b) and (a == b or a in b or b in a))
