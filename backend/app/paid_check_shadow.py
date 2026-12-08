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
from typing import Any, Mapping

log = logging.getLogger(__name__)

PAID_TOP_SQL = """
select provider_id, candidate_snapshot->>'card_number' as number, candidate_snapshot->>'name' as name
from tcg.recognition_candidates
where run_id=$1 and not coalesce(hard_rejected,false)
order by rank nulls last, id
limit 1
"""


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "paid_check_shadow_enabled", False))


def _bare(number: object) -> str:
    return "".join(ch for ch in str(number or "").upper() if ch.isalnum()).lstrip("0")


def check(record: Mapping[str, Any], paid_top: Mapping[str, Any] | None) -> dict[str, Any]:
    """The flag and each check's verdict for one scan: "agrees", "disagrees" or "not_read"."""
    paid_number = (paid_top or {}).get("number")
    paid_provider = (paid_top or {}).get("provider_id")
    read = record.get("snapped_number")
    pick = record.get("picture_pick") or {}
    pick_number, pick_provider = pick.get("card_number"), pick.get("provider_id")
    verdicts: dict[str, str] = {}
    verdicts["number"] = ("not_read" if not (read and paid_number)
                          else "agrees" if _bare(read) == _bare(paid_number) else "disagrees")
    if not (pick_number and paid_number):
        verdicts["picture_card"] = "not_read"
    else:
        verdicts["picture_card"] = "agrees" if _bare(pick_number) == _bare(paid_number) else "disagrees"
    if verdicts["picture_card"] != "agrees" or not (pick_provider and paid_provider):
        verdicts["picture_printing"] = "not_read"
    else:
        verdicts["picture_printing"] = "agrees" if str(pick_provider) == str(paid_provider) else "disagrees"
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
        record["paid_check"] = check(record, dict(row) if row is not None else None)
        if record["paid_check"]["flag"]:
            log.info("PAID_CHECK_FLAG run_id=%s disagreed=%s", run_id, ",".join(record["paid_check"]["disagreed"]))
    except Exception as exc:  # noqa: BLE001 - shadow only
        log.warning("PAID_CHECK_SHADOW_FAILED run_id=%s code=%s", run_id, type(exc).__name__)
