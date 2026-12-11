"""Scans no replay or benchmark may use as truth (Fable's data rule, 8 Dec 2026). One place, used by every mode.

    RANK_BUG_WINDOW     confirmations made 8 Dec 2026 13:03-13:15 UTC, while the free card was shown last
                        (the rank-0 bug, #1507): the seller may have confirmed what was on screen, not the card
    PRINTING_UNKNOWN    the five cards whose printing nobody could tell (BT18-043, BT18-004, OP10-046, OP10-111,
                        046/080), on any day
    CARDSIGHT_ASSISTED  confirmations of a CardSight suggestion (never learn from its answers)
    PANE_TEST_UPLOAD    a pane check, not a phone photo: a stock or shop picture uploaded through the scanner to test
                        it (the reviewed list app/data/pane_test_uploads.json, or a run tagged test_upload by the
                        scanner), 9 Dec 2026
    SUSPECT_PICTURE_TAP a scan bench label that may have been a picture tap: picked from the scan's own candidates at
                        printing level, with no control recorded, while the #1534 page was live (8 Dec 22:47:18 UTC
                        until #1535). Kept, never truth. The same rule in SQL:
                        tcg.recognition_bench_label_suspect_reason (migration 20261209090000), 11 Dec 2026.
                        The founder rechecks each one blind: a recheck that agrees makes it truth (two answers);
    SUSPECT_TAP_DISPUTED a recheck that differs from a suspected tap: not truth until a third answer decides
                        (tcg.recognition_bench_label_recheck_state = 'DIFFERS')

The confirmation time and the CardSight flag come from the audited read tcg.benchmark_kept_scan_candidates
(database/migrations/20261208210000), as the scan bench reads them. A replay that cannot read them still drops the
printing-unknown cards and says so.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Mapping

PRINTING_UNKNOWN = frozenset({"BT18-043", "BT18-004", "OP10-046", "OP10-111", "046/080", "046/80"})
RANK_BUG = ("2026-12-08T13:03", "2026-12-08T13:15")
# UTC, [from, until): #1534's deploy until #1535's. Must equal the times in migration 20261209090000.
SUSPECT_TAP_WINDOW = ("2026-12-08T22:47:18", "2026-12-11T11:25:03")
DETAILS_SQL = "select * from tcg.benchmark_kept_scan_candidates($1::uuid[])"


def feedback_by_run(details: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """benchmark_kept_scan_candidates rows -> each run's confirmation time and CardSight assist."""
    out: dict[str, dict[str, Any]] = {}
    for row in details:
        out.setdefault(str(row["run_id"]), {"created_at": row.get("feedback_at"), "assist_provider": row.get("assist_provider")})
    return out


def is_pane_test_upload(row: Mapping[str, Any]) -> bool:
    """A pane check's upload: listed after review, or tagged by the scanner (capture_quality.test_upload)."""
    from .recognition_label_policy import PANE_TEST_UPLOAD_RUN_IDS  # noqa: PLC0415
    return str(row.get("run_id") or "").lower() in PANE_TEST_UPLOAD_RUN_IDS or row.get("test_upload") is True


def bench_label_suspect_reason(label: Mapping[str, Any] | None) -> str | None:
    """'SUSPECT_PICTURE_TAP' for a scan bench label that may have been a picture tap (see above), else None."""
    if not label or label.get("level") != "PRINTING" or label.get("picked_from") != "CANDIDATES" or label.get("picked_via"):
        return None
    at = label.get("labelled_at")
    if hasattr(at, "astimezone"):
        from datetime import timezone  # noqa: PLC0415
        at = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    at = str(at or "").replace(" ", "T")[:19]
    return "SUSPECT_PICTURE_TAP" if at and SUSPECT_TAP_WINDOW[0] <= at < SUSPECT_TAP_WINDOW[1] else None


def excluded_reason(answer: Mapping[str, Any], feedback: Mapping[str, Any] | None) -> str | None:
    """Why this answer may not be used as truth, or None. An answer taken from a scan bench label carries it as
    answer["bench_label"] (level, picked_from, picked_via, labelled_at in UTC, and recheck_state from
    tcg.recognition_bench_label_recheck_state)."""
    if is_pane_test_upload(answer):
        return "PANE_TEST_UPLOAD"
    if bench_label_suspect_reason(answer.get("bench_label")):
        return "SUSPECT_PICTURE_TAP"
    if (answer.get("bench_label") or {}).get("recheck_state") == "DIFFERS":
        return "SUSPECT_TAP_DISPUTED"
    if str(answer.get("truth_number") or "").upper() in PRINTING_UNKNOWN:
        return "PRINTING_UNKNOWN"
    if feedback and feedback.get("assist_provider"):
        return "CARDSIGHT_ASSISTED"
    at = str((feedback or {}).get("created_at") or "").replace(" ", "T")
    if RANK_BUG[0] <= at[:16] < RANK_BUG[1]:
        return "RANK_BUG_WINDOW"
    return None


def apply(answers: Iterable[Mapping[str, Any]], feedback: Mapping[str, Mapping[str, Any]] | None) -> tuple[list[dict], dict[str, int]]:
    """The answers that may be used, and how many of each reason were dropped. feedback None: it could not be read
    (only the printing-unknown rule applies; reported as FEEDBACK_NOT_READ)."""
    kept, dropped = [], Counter()
    for answer in answers:
        why = excluded_reason(answer, (feedback or {}).get(str(answer.get("run_id"))))
        if why:
            dropped[why] += 1
        else:
            kept.append(dict(answer))
    return kept, dict(dropped)


async def read_and_apply(connection: Any, owners: list, answers: Iterable[Mapping[str, Any]]) -> tuple[list[dict], dict[str, int]]:
    """Reads the confirmation times through the audited function (the connection must not be read-only: the function
    writes its own audit row) and applies the rule. If the read fails, only PRINTING_UNKNOWN applies, said so."""
    try:
        details = [dict(r) for r in await connection.fetch(DETAILS_SQL, owners)]
        feedback: dict | None = feedback_by_run(details)
    except Exception:  # noqa: BLE001 - a replay still runs, with the rule it could apply
        feedback = None
    kept, dropped = apply(answers, feedback)
    if feedback is None:
        dropped["FEEDBACK_NOT_READ"] = 1
    return kept, dropped
