"""Plan 30 part 2 item 2 / Plan 31: the monthly Drop Rate UK card price index.

One page per game per month, e.g. ``/pages/price-index/one-piece-uk-price-index-december-2026``
("One Piece UK price index, December 2026"), built only from our stored price marks
(``price_marks``): the UK price each card page showed at the start and end of the month, with
the existing price rule (eBay UK asking from 3+ sellers, else Cardmarket).

* **When:** the nightly card-pages job refreshes the current month's page every night, so the
  page for a new month appears automatically on the 1st, and the run on the 1st fixes the
  finished month's figures. Past months are rebuilt from unchanging marks, so their content
  never changes; they stay live and link to the month before and after.
* **What:** how many cards were compared, the change across all of them, how many rose and
  fell by 5% or more, the biggest risers and fallers (each linked to its card page), and the
  average price per set.
* **Google's rule on thin pages:** a month is shown to search only when it compares at least
  20 cards over at least 7 days; otherwise the page exists but is marked ``noindex``.
* Writes Shopify metaobjects of type ``price_index`` by handle; never deletes.
"""
from __future__ import annotations

import json
import logging
import statistics
from datetime import date, datetime, timedelta
from typing import Any, Mapping
from uuid import UUID

from . import card_pages as cp
from . import price_marks

log = logging.getLogger(__name__)

INDEX_TYPE = "price_index"
GAME_SHORT = {"ONE_PIECE_CARD_GAME": "One Piece", "POKEMON_TCG": "Pokémon",
              "DRAGON_BALL_SUPER_MASTERS": "Dragon Ball Super", "DRAGON_BALL_FUSION_WORLD": "Dragon Ball Fusion World"}
MOVERS = 15
MOVE_MIN_PCT = 5.0
MOVE_MIN_MINOR = 25
MIN_CARDS_FOR_SEARCH = 20
MIN_DAYS_FOR_SEARCH = 7
MIN_SET_CARDS = 3
RULE = ("Prices are the middle of current UK eBay asking prices from three or more sellers, "
        "otherwise the Cardmarket guide in pounds, as shown on our card pages.")


def game_name(system_code: str) -> str:
    return GAME_SHORT.get(system_code) or cp.GAME_NAMES.get(system_code) or system_code.replace("_", " ").title()


def month_start(day: date) -> date:
    return day.replace(day=1)


def month_end(first: date) -> date:
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return following - timedelta(days=1)


def months(first_on: date, today: date) -> list[date]:
    out, current = [], month_start(first_on)
    while current <= today:
        out.append(current)
        current = month_end(current) + timedelta(days=1)
    return out


def handle(system_code: str, first: date) -> str:
    return cp.slug(f"{game_name(system_code)} uk price index {first:%B} {first.year}")


def title(system_code: str, first: date) -> str:
    return f"{game_name(system_code)} UK price index, {first:%B} {first.year}"


def _d(day: date) -> str:
    return f"{day.day} {day:%b} {day.year}"


def _p(minor: int) -> float:
    return round(minor / 100, 2)


def build_month(system_code: str, first: date, rows: list[Mapping[str, Any]], *, today: date,
                previous: str = "", following: str = "",
                coverage: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """The month page's fields (before digest) from every card's start and end price."""
    last = month_end(first)
    final = today > last
    end_day = last if final else today
    tracked, new = [], 0
    for row in rows:
        start, end = row.get("start_minor"), row.get("end_minor")
        if start and end:
            tracked.append(row)
        elif end and not start:
            new += 1
    starts = [r["start_on"] for r in tracked if r.get("start_on")]
    period_start = min(starts) if starts else None
    moves = []
    for row in tracked:
        change = row["end_minor"] - row["start_minor"]
        pct = change / row["start_minor"] * 100
        moves.append((row, change, pct))
    up = [m for m in moves if m[2] >= MOVE_MIN_PCT and m[1] >= MOVE_MIN_MINOR]
    down = [m for m in moves if m[2] <= -MOVE_MIN_PCT and -m[1] >= MOVE_MIN_MINOR]

    def mover(entry) -> dict[str, Any]:
        row, change, pct = entry
        return {"t": row["card_title"], "s": row["set_name"], "h": row["card_handle"] or None,
                "from": _p(row["start_minor"]), "to": _p(row["end_minor"]), "pct": round(pct, 1)}

    risers = [mover(m) for m in sorted(up, key=lambda m: (-m[2], m[0]["card_title"]))[:MOVERS]]
    fallers = [mover(m) for m in sorted(down, key=lambda m: (m[2], m[0]["card_title"]))[:MOVERS]]
    total_start = sum(r["start_minor"] for r in tracked)
    total_end = sum(r["end_minor"] for r in tracked)
    basket = round((total_end - total_start) / total_start * 100, 1) if total_start else None
    sets: dict[str, list[Mapping[str, Any]]] = {}
    for row in tracked:
        sets.setdefault(row["set_name"] or "Other", []).append(row)
    set_rows = []
    for name, members in sets.items():
        if len(members) < MIN_SET_CARDS:
            continue
        s, e = sum(r["start_minor"] for r in members), sum(r["end_minor"] for r in members)
        cover = (coverage or {}).get(name)
        label = name
        if cover and not cover.get("covered"):
            # Lead decision 14 Dec: say what the average covers when the rarer cards have no price.
            missing = cover.get("rare", 0) - cover.get("rare_priced", 0)
            label = (f"{name} · average of the {len(members)} cards with a price (of {cover['cards']}; "
                     + (f"{missing} of {cover['rare']} rarer cards unpriced)" if cover.get("rare")
                        else "some rarer cards unpriced)"))
        set_rows.append({"s": label, "n": len(members), "from": _p(s // len(members)), "to": _p(e // len(members)),
                         "pct": round((e - s) / s * 100, 1), "covered": bool(not cover or cover.get("covered"))})
    set_rows.sort(key=lambda r: (-r["to"], r["s"]))
    days = (end_day - period_start).days if period_start else 0
    game = game_name(system_code)
    name = title(system_code, first)
    if tracked and period_start and days < 1:
        # Day one of our records: nothing to compare yet. Say so plainly instead of "unchanged".
        intro = (f"Our UK price records for {game} cards start on {_d(period_start)}, with "
                 f"{len(tracked)} cards priced. The first comparison appears here once we have a few days "
                 f"of prices. {RULE}")
        risers, fallers, set_rows, up, down, moves, basket = [], [], [], [], [], [], None
        tracked = []
    elif tracked and period_start:
        direction = "rose" if basket and basket > 0 else "fell" if basket and basket < 0 else "were unchanged"
        intro = (f"The {game} UK price index for {first:%B} {first.year} compares the UK price of "
                 f"{len(tracked)} {game} cards on {_d(period_start)} with {_d(end_day)}. "
                 f"Taken together they {direction}"
                 + (f" {abs(basket):.1f}%" if basket else "") + ": "
                 f"{len(up)} {'card' if len(up) == 1 else 'cards'} rose by 5% or more and "
                 f"{len(down)} fell by 5% or more. {RULE}")
        if period_start > first and not final:
            intro += f" Our price records start on {_d(period_start)}, so this first month is shorter."
        elif period_start > first:
            intro += f" Our price records started on {_d(period_start)}, so this month covers part of it."
    else:
        intro = (f"Our UK price records for {game} cards start in {first:%B} {first.year}. "
                 f"The first comparison appears here once we have a week of prices. {RULE}")
    if not final:
        intro += f" This month is still running: the page is updated every night and fixed on {_d(last + timedelta(days=1))}."
    searchable = len(tracked) >= MIN_CARDS_FOR_SEARCH and days >= MIN_DAYS_FOR_SEARCH
    summary = {"tracked": len(tracked), "up": len(up), "down": len(down), "flat": len(tracked) - len(up) - len(down),
               "new": new, "basket_pct": basket, "days": days,
               "median_pct": round(statistics.median(m[2] for m in moves), 1) if moves else None,
               "final": final}
    return {
        "title": name,
        "game": game,
        "month": first.isoformat(),
        "period_start": period_start.isoformat() if period_start else "",
        "period_end": end_day.isoformat(),
        "status": "final" if final else "in progress",
        "intro": intro,
        "summary": json.dumps(summary),
        "risers": json.dumps(risers, ensure_ascii=False),
        "fallers": json.dumps(fallers, ensure_ascii=False),
        "set_averages": json.dumps(set_rows, ensure_ascii=False),
        "previous_handle": previous,
        "next_handle": following,
        "seo_title": cp.seo_title_text(name),
        "seo_description": intro[:320],
        "noindex": "false" if searchable else "true",
    }


async def run_pass(pool: Any, client: Any, actor_user_id: UUID, *, now: datetime,
                   counts: dict[str, Any], coverage: Mapping[tuple[str, str], Mapping[str, Any]] | None = None) -> None:
    """Write (or refresh) every month page of every game with price marks."""
    today = now.date()
    counts.setdefault("index_written", 0)
    counts.setdefault("index_unchanged", 0)
    counts.setdefault("index_errors", 0)
    games = await price_marks.ranges(pool, actor_user_id)
    if not games:
        return
    known = await cp.existing_pages(client, INDEX_TYPE)
    for system_code, (first_on, _last_on) in sorted(games.items()):
        month_list = months(first_on, today)
        handles = [handle(system_code, m) for m in month_list]
        for position, first in enumerate(month_list):
            rows = await price_marks.between(pool, actor_user_id, system_code,
                                             first - timedelta(days=1), min(month_end(first), today))
            fields = build_month(system_code, first, rows, today=today,
                                 previous=handles[position - 1] if position else "",
                                 following=handles[position + 1] if position + 1 < len(handles) else "",
                                 coverage={name: c for (system, name), c in (coverage or {}).items()
                                           if system == system_code})
            fields = cp._with_digest(fields, now)
            try:
                _gid, wrote = await cp.upsert(client, INDEX_TYPE, handles[position], fields, known=known)
            except Exception as exc:  # noqa: BLE001 - one bad page never stops the pass
                counts["index_errors"] += 1
                log.warning("PRICE_INDEX_WRITE_FAILED handle=%s type=%s", handles[position], type(exc).__name__)
                continue
            counts["index_written" if wrote else "index_unchanged"] += 1
