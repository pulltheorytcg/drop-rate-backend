"""A confirmed scan fills a held card's blank catalogue language (7 Dec 2026, lead-approved).

119 held catalogue cards have no language, so they get no printing link and no price. When a
seller confirms a scan of a copy they hold, the scan names the exact library printing. If that
printing exists in exactly one language and neither the photo's read language nor the seller's
item language says otherwise, that is the card's language. The decision and the write happen in
the database (tcg.scan_language_fill, migration 20261207170000), which writes only through
tcg.set_legacy_card_language: blanks only, audited, rule SCAN_CONFIRMED_PRINTING_20261207.

The catalogue maintenance loop calls it at most once an hour as the maintenance actor (a platform
admin). It is a dry run (counts and reasons logged, nothing written) unless
TCG_SCAN_LANGUAGE_FILL_APPLY is on; then at most CAP cards are filled a run. A card whose printing
disagrees with a scan reading or an item language is never filled and is logged for a founder.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .db import user_connection

log = logging.getLogger(__name__)

SETTING = "TCG_SCAN_LANGUAGE_FILL_APPLY"
CAP = 50
EVERY = timedelta(hours=1)
FILL_SQL = "select tcg.scan_language_fill($1, $2)"
DISAGREEMENTS = ("DISAGREES_WITH_SCAN_READING", "DISAGREES_WITH_ITEM_LANGUAGE")

_last_run: datetime | None = None


def apply_enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def due(now: datetime, last: datetime | None) -> bool:
    return last is None or now - last >= EVERY


def summarise(report: dict) -> dict:
    """What the log line carries: counts, how many filled, and each disagreement for a founder."""
    cards = report.get("cards") or []
    return {"apply": bool(report.get("apply")), "filled": int(report.get("filled") or 0),
            "counts": report.get("counts") or {},
            "disagreements": [{key: card.get(key) for key in ("catalogue_id", "decision", "language",
                                                               "scan_reads", "item_languages", "printings")}
                              for card in cards if card.get("decision") in DISAGREEMENTS]}


async def scan_language_pass(pool, actor, *, now: datetime | None = None, connection_factory=user_connection) -> dict | None:
    """One bounded pass, at most hourly. Returns the summary, or None when not due."""
    global _last_run
    now = now or datetime.now(timezone.utc)
    if not due(now, _last_run):
        return None
    _last_run = now
    apply = apply_enabled()
    async with connection_factory(pool, actor, "scan-language-" + str(uuid4())) as connection:
        raw = await connection.fetchval(FILL_SQL, apply, CAP)
    report = json.loads(raw) if isinstance(raw, str) else (raw or {})
    summary = summarise(report)
    log.warning("SCAN_LANGUAGE_FILL %s", json.dumps(summary, sort_keys=True, default=str))
    return summary
