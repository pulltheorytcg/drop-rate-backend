"""Which sports Drop Rate offers for now (owner decision, 7 Dec 2026: football (soccer) only).

One setting, ``TCG_ALLOWED_SPORTS``: a comma-separated list of sports; unset means "Football".
"Soccer" and "Association football" are the same sport as "Football". Other sports are hidden,
never deleted: their reference catalogue is not offered in search, sets, counts, add-by-key or
scan lookups, and a new sports card of another sport cannot be added. A card a seller already
holds is never touched by this.

A reference publication names no sport per record we can trust beyond its reviewed source, so
each sports source is mapped to its sport here; an unmapped sports source counts as unknown and
is hidden (fail closed) until it is reviewed and added.
"""
from __future__ import annotations

import os

DEFAULT = "Football"
_SAME = {"soccer": "football", "association football": "football"}
# Reviewed R2 sports sources and their one sport (r2_first_sports, r2_first_topps_heritage,
# football_checklist).
PUBLICATION_SPORTS = {"cardcollectorcapital": "Baseball", "cardcollectorcapital_heritage": "Baseball",
                      # Soccer checklists only (football_checklist.py refuses any other sport).
                      "sportscardchecklist": "Football"}


def _key(sport: object) -> str:
    text = " ".join(str(sport or "").split()).casefold()
    return _SAME.get(text, text)


def allowed_sports() -> frozenset[str]:
    raw = os.getenv("TCG_ALLOWED_SPORTS")
    names = (raw if raw is not None and raw.strip() else DEFAULT).split(",")
    return frozenset(key for key in (_key(name) for name in names) if key)


def sport_allowed(sport: object) -> bool:
    key = _key(sport)
    return bool(key) and key in allowed_sports()


def publication_allowed(publication: dict) -> bool:
    """A reference publication: every non-sports one is allowed; a sports one only for an allowed sport."""
    if publication.get("system_code") != "SPORTS_CARDS":
        return True
    return sport_allowed(PUBLICATION_SPORTS.get(str(publication.get("provider") or "")))


NOT_ALLOWED = "Only football (soccer) cards can be added for now."
