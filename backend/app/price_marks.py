"""Plan 30 part 2 / Plan 31: keep each card page's UK price over time ("price marks").

The nightly card-pages job already decides each printing's UK price with the existing rule
(eBay UK asking from 3+ sellers, else Cardmarket). This module stores that answer in
``tcg.card_price_marks`` (only on days it changes), so set guides can show this week's movers
and the monthly UK price index can compare the start and end of a month.

Only public price facts are stored. The table is reached through three fixed database
functions (migration ``20261213233000_card_price_marks.sql``); nothing here deletes.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping
from uuid import UUID, uuid4

from .db import user_connection

log = logging.getLogger(__name__)

RECORD_SQL = "select tcg_private.record_card_price_marks($1::jsonb, $2::date)"
BETWEEN_SQL = "select * from tcg_private.card_price_marks_between($1, $2::date, $3::date)"
RANGE_SQL = "select * from tcg_private.card_price_mark_range()"


def marks_from_cards(cards: Iterable[Mapping[str, Any]], handles: Mapping[str, str],
                     titles: Mapping[str, str], set_names: Mapping[str, str]) -> list[dict[str, Any]]:
    """One mark per card printing: its decided UK price (or none) and how to name and link it."""
    marks = []
    for card in cards:
        price = card.get("price") or {}
        minor = price.get("market_value_minor")
        marks.append({
            "card_key": card["key"], "system_code": card["system_code"], "language": card["language"],
            "set_name": set_names.get(card["key"], ""), "card_title": titles.get(card["key"], ""),
            "card_number": str(card.get("number") or ""), "card_handle": handles.get(card["key"], ""),
            "price_minor": int(minor) if isinstance(minor, int) and minor > 0 else None,
            "source": str(price.get("source") or ""),
            "sellers": price.get("seller_count") if isinstance(price.get("seller_count"), int) else None,
        })
    return marks


async def record(pool: Any, actor_user_id: UUID, marks: list[dict[str, Any]], *, on: date) -> int:
    """Store today's marks (written only where a price changed). Returns rows written."""
    if not marks:
        return 0
    async with user_connection(pool, actor_user_id, f"price-marks:{uuid4()}") as connection:
        return int(await connection.fetchval(RECORD_SQL, json.dumps(marks), on) or 0)


async def between(pool: Any, actor_user_id: UUID, system_code: str, start: date, end: date) -> list[dict[str, Any]]:
    """Each card of a game with its price at ``start`` and at ``end`` (see the migration)."""
    async with user_connection(pool, actor_user_id, f"price-marks:{uuid4()}", readonly_snapshot=True) as connection:
        return [dict(r) for r in await connection.fetch(BETWEEN_SQL, system_code, start, end)]


async def ranges(pool: Any, actor_user_id: UUID) -> dict[str, tuple[date, date]]:
    """{system_code: (first day, last day)} of the marks held."""
    async with user_connection(pool, actor_user_id, f"price-marks:{uuid4()}", readonly_snapshot=True) as connection:
        return {r["system_code"]: (r["first_on"], r["last_on"]) for r in await connection.fetch(RANGE_SQL)}


def week_ago(rows: Iterable[Mapping[str, Any]], today: date) -> dict[str, int]:
    """{card_key: price a week ago} where the card had a mark at least 7 days ago."""
    cutoff = today - timedelta(days=7)
    return {r["card_key"]: int(r["start_minor"]) for r in rows
            if r.get("start_minor") and r.get("start_on") and r["start_on"] <= cutoff}


def today_of(now: datetime) -> date:
    return now.date()
