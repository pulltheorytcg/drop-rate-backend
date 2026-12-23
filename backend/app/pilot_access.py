"""Who gets a scanner pilot (Plan 32 step 2, 19 Dec 2026).

Until now every scanner pilot (live number reading, the capture check, the early sheet and free-first read that
follow the live-reading rule, and "Sell for £X") went to founders automatically, and to a seller only if their
owner id was listed in that pilot's TCG_*_OWNER_IDS setting. A feature could therefore work on a founder account
and be invisible to sellers, with nothing on screen to say so.

TCG_PILOTS_LIST_ONLY (default off, which keeps that behaviour) removes the automatic founder rule: a founder's
account then gets a pilot only when it is listed, exactly like a seller's. The lists and each pilot's own on/off
switch are unchanged. Internal staff tools (scan bench, speed check, benchmarks) are not pilots and are untouched.
"""
from __future__ import annotations

from typing import Any


def founders_automatic(settings: Any) -> bool:
    """True while founders get every scanner pilot without being listed (today's rule)."""
    return not getattr(settings, "pilots_list_only", False)
