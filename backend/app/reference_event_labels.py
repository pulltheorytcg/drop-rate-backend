"""Event printing labels for library rows (Plan 25, 5 Dec 2026).

The library provider names EB01-003_p2 / _p3 / _p4 all "Promotion card"; the
official pictures say which is the plain event card and which FINALIST or
CHAMPION. Labels live in tcg.reference_card_event_labels (the library sync
rewrites names) and are attached to a scan's candidates before the printing
order runs: ``event_role`` drives the order, ``event_label`` is shown. A
failed read changes nothing.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable

log = logging.getLogger(__name__)

PRINTING_ID = re.compile(r"^[A-Z]{1,5}[0-9]{0,3}[A-Z]?-[0-9]{2,4}_p[0-9]+$")
LABELS_SQL = """
select provider_id, event_role, label from tcg.reference_card_event_labels
where provider_id = any($1::text[])
"""


def printing_ids(candidate: dict[str, Any]) -> list[str]:
    """The library printing ids a candidate stands for (its own id, or a catalogue row's mapped variant)."""
    card = candidate.get("candidate_snapshot") or {}
    ids = [str(candidate.get("provider_id") or ""), str(card.get("provider_id") or ""), str(card.get("variant") or "")]
    return [value for value in dict.fromkeys(ids) if PRINTING_ID.match(value)]


def with_labels(candidates: Iterable[dict[str, Any]], labels: dict[str, tuple[str, str]]) -> list[dict[str, Any]]:
    """Candidates with ``event_role`` / ``event_label`` in their snapshot where a label is known."""
    out = []
    for candidate in candidates:
        found = next((labels[key] for key in printing_ids(candidate) if key in labels), None)
        if found:
            card = {**(candidate.get("candidate_snapshot") or {}), "event_role": found[0], "event_label": found[1]}
            candidate = {**candidate, "candidate_snapshot": card}
        out.append(candidate)
    return out


async def attach_event_labels(connection: Any, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read the labels for these candidates and attach them. Never raises."""
    keys = sorted({key for candidate in candidates for key in printing_ids(candidate)})
    if not keys:
        return candidates
    try:
        rows = await connection.fetch(LABELS_SQL, keys)
    except Exception as exc:  # noqa: BLE001 - labels only refine the order and the display
        log.warning("EVENT_LABELS_NOT_READ code=%s", type(exc).__name__)
        return candidates
    labels = {str(row["provider_id"]): (str(row["event_role"]), str(row["label"])) for row in rows}
    return with_labels(candidates, labels) if labels else candidates
