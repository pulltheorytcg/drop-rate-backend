"""How far a card page's UK price has moved over 30 and 90 days (30 Dec 2026).

Off unless ``TCG_CARD_PAGE_MOVEMENT_ENABLED`` is on: ``card_pages.card_fields`` then returns exactly
what it returned before (a changed digest would rewrite thousands of live Shopify pages).

The earlier price is a stored mark (``price_marks``) and nothing else: never an estimate, an average
or a value worked out between two marks. A period is left blank unless all of these hold:

* today's price is an observed one that may be quoted (``card_pages.price_quotable``, the "firm"
  rule of the weekly movers);
* the mark is dated within ``PERIODS[days]`` days of the day 30 (or 90) days ago;
* the earlier price was at least ``MIN_EARLIER_MINOR``, the weekly movers' £1 floor.

Marks are stored only on days a price changes, so a card whose price has been steady for longer than
the window has no mark near the day and gets a blank, not "no change".

The Shopify page type ``card`` is made by hand; ``definition_ready`` checks it holds the new fields,
and the pass leaves movement out completely until it does.
"""
from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable, Mapping
from uuid import UUID

from . import price_marks

log = logging.getLogger(__name__)

SETTING = "TCG_CARD_PAGE_MOVEMENT_ENABLED"
PERIODS = {30: 3, 90: 7}  # days back: how many days either side of that day a mark may be dated
MIN_EARLIER_MINOR = 100  # pence-level cards produce silly percentages
FIELDS = tuple(name for days in PERIODS for name in (f"change_{days}d_pct", f"price_{days}d_ago"))
FIELD_TYPE = "single_line_text_field"

DEFINITION_QUERY = """
query DropRateCardPageFields($type: String!) {
  metaobjectDefinitionByType(type: $type) { fieldDefinitions { key type { name } } }
}
"""


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def _amount(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def earlier_prices(rows: Iterable[Mapping[str, Any]], *, days: int, today: date) -> dict[str, int]:
    """{card_key: price ``days`` ago} from ``price_marks.between`` rows whose mark is close to that day.

    ``between`` falls back to a card's first later mark however recent, so the date is checked here.
    """
    target = today - timedelta(days=days)
    out: dict[str, int] = {}
    for row in rows:
        minor, on = _amount(row.get("start_minor")), row.get("start_on")
        if minor and isinstance(on, date) and abs((on - target).days) <= PERIODS[days]:
            out[str(row["card_key"])] = minor
    return out


def change_pct(earlier: Any, current: Any) -> str:
    """Signed change to one decimal place ("12.5", "-8.0", "0.0"), or "" without two usable prices."""
    earlier, current = _amount(earlier), _amount(current)
    if not earlier or not current or earlier < MIN_EARLIER_MINOR:
        return ""
    pct = (Decimal(current - earlier) * 100 / earlier).quantize(Decimal("0.1"), ROUND_HALF_UP)
    return str(abs(pct) if pct == 0 else pct)  # never "-0.0"


def page_fields(current: Any, earlier: Mapping[int, Any]) -> tuple[dict[str, str], list[str]]:
    """The page's movement fields (blank where the evidence is missing) and its plain sentences."""
    fields: dict[str, str] = {}
    lines: list[str] = []
    for days in PERIODS:
        before = earlier.get(days)
        pct = change_pct(before, current)
        fields[f"change_{days}d_pct"] = pct
        fields[f"price_{days}d_ago"] = f"{before / 100:.2f}" if pct else ""
        if not pct:
            continue
        if before == current:
            lines.append(f"No change over {days} days.")
        elif pct != "0.0":  # a move too small to show at one decimal place is not called "no change"
            lines.append(f"{'Down' if pct.startswith('-') else 'Up'} {pct.lstrip('-')}% over {days} days.")
    return fields, lines


async def definition_ready(client: Any, page_type: str) -> bool:
    """Whether the live Shopify page type holds every movement field, as single-line text."""
    data = await client.graphql(query=DEFINITION_QUERY, variables={"type": page_type})
    definition = data.get("metaobjectDefinitionByType") or {}
    held = {f.get("key") for f in definition.get("fieldDefinitions") or []
            if (f.get("type") or {}).get("name") == FIELD_TYPE}
    return set(FIELDS) <= held


async def prepare(pool: Any, client: Any, actor_user_id: UUID, page_type: str, system_codes: Iterable[str], *,
                  today: date, counts: dict[str, Any]) -> dict[str, dict[int, int]] | None:
    """{card_key: {days: earlier price}} for a whole pass, or None when movement is left out.

    Two reads per game for the pass, not one per card. Never raises: switched off, page type not
    ready or not readable: None (pages exactly as without movement). Marks not readable: {}, so
    the fields are blanked rather than left showing an old movement.
    """
    if not enabled():
        return None
    try:
        ready = await definition_ready(client, page_type)
    except Exception as exc:  # noqa: BLE001 - movement never stops the pages
        counts["movement"] = "DEFINITION_UNREADABLE"
        log.warning("CARD_PAGES_MOVEMENT_SKIPPED reason=definition_unreadable type=%s", type(exc).__name__)
        return None
    if not ready:
        counts["movement"] = "DEFINITION_NOT_READY"
        log.warning("CARD_PAGES_MOVEMENT_SKIPPED reason=definition_not_ready needs=%s", ",".join(FIELDS))
        return None
    earlier: dict[str, dict[int, int]] = {}
    try:
        for system_code in sorted(set(system_codes)):
            for days in PERIODS:
                rows = await price_marks.between(pool, actor_user_id, system_code,
                                                 today - timedelta(days=days), today)
                for key, minor in earlier_prices(rows, days=days, today=today).items():
                    earlier.setdefault(key, {})[days] = minor
    except Exception as exc:  # noqa: BLE001 - blank movement rather than no pages
        counts["movement"] = "MARKS_UNREADABLE"
        log.warning("CARD_PAGES_MOVEMENT_BLANK reason=marks_unreadable type=%s", type(exc).__name__)
        return {}
    counts["movement"] = "ON"
    return earlier
