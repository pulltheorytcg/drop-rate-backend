"""R6 in the live shadow (Fable, 8 Dec 2026): flag a paid answer that our own reads disagree with. Silent.

The scan bench's R6 (paid-answer check) caught 5/5 of the paid reader's wrong cards and 10/15 of its wrong printings
on the locked test set, but also flagged 18 correct answers. So it runs silently, for founder and test accounts only:
after the answer is sent, the free reader's shadow record gets a "paid_check" entry saying whether our reads
disagree with the paid first card, and which check disagreed. Nothing is shown on screen and the answer never
changes. Showing it is reconsidered only once false flags are under about 1 in 10 (measured from these records
against confirmed cards).

The checks (each needs both sides to have read something; otherwise it is "not_read"):
    number            the free reader's number read differs from the paid first card's number
    picture_card      the picture step's pick is another card number than the paid first card
    picture_printing  the picture step's pick is the paid card's number but another printing

Behind TCG_PAID_CHECK_SHADOW_ENABLED (default off). Never raises.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Mapping

log = logging.getLogger(__name__)

PAID_TOP_SQL = """
select c.provider_id, c.candidate_snapshot->>'card_number' as number, c.candidate_snapshot->>'name' as name,
       coalesce(c.catalogue_id, (select m.catalogue_id from tcg.provider_catalogue_mappings m
                                 where m.provider_id = c.provider_id and m.match_status = 'VERIFIED'
                                   and m.provider_entity_type = 'CARD_PRINTING' limit 1)) as catalogue_id
from tcg.recognition_candidates c
where c.run_id=$1 and not coalesce(c.hard_rejected,false)
order by c.rank nulls last, c.id
limit 1
"""
# 12 Dec 2026 (owner session 12:23, SCAN-REVIEW-2026-12-12.md): 5 of 6 flags were false. Two suppliers' ids for one
# printing are one printing when they are verified to the same catalogue card.
PICK_CATALOGUE_SQL = """
select distinct m.catalogue_id::text
from tcg.provider_catalogue_mappings m
where m.provider_id = $1 and m.match_status = 'VERIFIED' and m.provider_entity_type = 'CARD_PRINTING'
"""
# Fable, 11 Dec: Sunny's look-alike groups are judged at card level only; a printing there is neither right nor wrong.
LOOK_ALIKE = frozenset({"OP13-042", "OP10-046", "OP07-029", "OP15-060", "OP06-043", "PRB02-008", "OP07-085", "EB01-003",
                        "OP12-020", "P-003", "P-040", "OP10-111", "OP13-007", "FB05-039", "BT23-048"})


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "paid_check_shadow_enabled", False))


def _parts(number: object) -> tuple[str, str]:
    """A collector number as (number, set size), each without leading zeros: "058/102" -> ("58", "102")."""
    text = re.sub(r"[^0-9A-Z/]", "", str(number or "").upper())
    left, _, right = text.partition("/")
    strip = lambda part: re.sub(r"(?<![0-9])0+(?=[0-9])", "", part)  # noqa: E731
    return strip(left), strip(right)


def same_number(a: object, b: object) -> bool:
    """One card number: case, punctuation and zero padding aside, and a number given without its set size is the
    same card as with it ("58" = "58/102", the catalogue's bare form; "019/64" = "019/064")."""
    (a_num, a_size), (b_num, b_size) = _parts(a), _parts(b)
    if not a_num or a_num != b_num:
        return False
    return not (a_size and b_size) or a_size == b_size


def look_alike(number: object) -> bool:
    return any(same_number(number, other) for other in LOOK_ALIKE)


def check(record: Mapping[str, Any], paid_top: Mapping[str, Any] | None,
          pick_catalogues: Iterable[str] = ()) -> dict[str, Any]:
    """The flag and each check's verdict for one scan: "agrees", "disagrees" or "not_read".

    pick_catalogues: the catalogue cards the picture's printing is verified to (two suppliers' ids, one printing)."""
    paid_number = (paid_top or {}).get("number")
    paid_provider = (paid_top or {}).get("provider_id")
    paid_catalogue = str((paid_top or {}).get("catalogue_id") or "")
    read = record.get("snapped_number")
    pick = record.get("picture_pick") or {}
    pick_number, pick_provider = pick.get("card_number"), pick.get("provider_id")
    verdicts: dict[str, str] = {}
    verdicts["number"] = ("not_read" if not (read and paid_number)
                          else "agrees" if same_number(read, paid_number) else "disagrees")
    if not (pick_number and paid_number):
        verdicts["picture_card"] = "not_read"
    else:
        verdicts["picture_card"] = "agrees" if same_number(pick_number, paid_number) else "disagrees"
    if verdicts["picture_card"] != "agrees" or not (pick_provider and paid_provider) or look_alike(paid_number):
        verdicts["picture_printing"] = "not_read"          # a look-alike group is judged at card level only
    elif str(pick_provider) == str(paid_provider) or (paid_catalogue and paid_catalogue in {str(c) for c in pick_catalogues}):
        verdicts["picture_printing"] = "agrees"
    else:
        verdicts["picture_printing"] = "disagrees"
    disagreed = [name for name, verdict in verdicts.items() if verdict == "disagrees"]
    return {"flag": bool(disagreed), "disagreed": disagreed, "checks": verdicts, "paid_number": paid_number,
            "paid_provider_id": paid_provider, "shown": False}


async def attach(connection: Any, record: dict[str, Any], run_id: Any, settings: Any) -> None:
    """Adds record["paid_check"] for a founder or test account's scan when switched on. Never raises."""
    try:
        if not enabled(settings) or not isinstance(record, dict) or record.get("silence_cause") == "READER_ERROR":
            return
        from .live_pre_read import pre_read_allowed  # noqa: PLC0415 - the same founder/test rule as the free read
        if not await pre_read_allowed(connection, settings):
            return
        row = await connection.fetchrow(PAID_TOP_SQL, run_id)
        paid = dict(row) if row is not None else None
        pick_provider = (record.get("picture_pick") or {}).get("provider_id")
        catalogues: list[str] = []
        if paid and pick_provider and str(pick_provider) != str(paid.get("provider_id")) and paid.get("catalogue_id"):
            catalogues = [r[0] for r in await connection.fetch(PICK_CATALOGUE_SQL, str(pick_provider))]
        record["paid_check"] = check(record, paid, catalogues)
        if record["paid_check"]["flag"]:
            log.info("PAID_CHECK_FLAG run_id=%s disagreed=%s", run_id, ",".join(record["paid_check"]["disagreed"]))
    except Exception as exc:  # noqa: BLE001 - shadow only
        log.warning("PAID_CHECK_SHADOW_FAILED run_id=%s code=%s", run_id, type(exc).__name__)
