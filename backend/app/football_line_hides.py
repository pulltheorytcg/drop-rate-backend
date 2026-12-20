"""Football product lines hidden as outside the UK scope (owner decision, 20 Dec 2026).

Owner, 20 Dec 2026: "fix duplicates and hide non-UK product". Approved categories (from the
read-only analysis of the published football partition, 12,049 rows):
  * MLS lines (Major League Soccer, USA)          10 lines  6,691 rows
  * K League (South Korea)                         4 lines  2,353 rows
  * NWSL (US women's league)                       2 lines  1,586 rows
  * Copa America / CONMEBOL (South America)        2 lines  1,326 rows
  * Panini Instant (US print-to-order line)        2 lines     93 rows
NOT approved (stay visible): women's Champions League, Women's World Cup, single-club sets,
stickers, Match Attax / Adrenalyn, older seasons.

How it works, like the comics hide (migration 20261204210000): a line is hidden by a row in
``tcg_private.football_line_hides`` (migration 20261220130000, NOT applied by its author), written
only by a platform admin through ``tcg_private.football_line_hide_put``; restoring sets
``restored_at`` (nothing is ever deleted). With ``TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED`` on
(default off) the next publication leaves hidden lines out, the listing sweep and the price job
skip them, and the coverage receipt counts them as out of scope. Staged lines, sweep state,
observations and prices are never touched.

The categories are explicit rules on the line's own name (``category_for``), tested; a line that
mentions a category word in another way is listed as AMBIGUOUS and never hidden.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Iterable, Mapping

FLAG = "TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED"
CONFIRM_WORD = "HIDE-NON-UK-FOOTBALL"
CATEGORIES = ("MLS", "K_LEAGUE", "NWSL", "COPA_AMERICA", "PANINI_INSTANT")
REASONS = {
    "MLS": "Non-UK product: Major League Soccer (USA)",
    "K_LEAGUE": "Non-UK product: K League (South Korea)",
    "NWSL": "Non-UK product: NWSL (US women's league)",
    "COPA_AMERICA": "Non-UK product: Copa America / CONMEBOL",
    "PANINI_INSTANT": "Non-UK product: Panini Instant (US print-to-order)",
}
_ON = {"1", "true", "yes", "on"}


def enabled() -> bool:
    return os.getenv(FLAG, "false").strip().lower() in _ON


def _words(value: object) -> list[str]:
    return "".join(c if c.isalnum() else " " for c in str(value or "").casefold()).split()


def _has(words: list[str], phrase: str) -> bool:
    target = phrase.split()
    return any(words[i:i + len(target)] == target for i in range(len(words) - len(target) + 1))


def line_title(line: Mapping[str, Any]) -> str:
    """The product line name as the site wrote it (subset ``product_line``), else the slug."""
    for subset in line.get("subsets") or []:
        if isinstance(subset, Mapping) and subset.get("product_line"):
            return str(subset["product_line"])
    return str(line.get("line_slug") or "").replace("-", " ")


def category_for(name: str, slug: str = "") -> tuple[str | None, str | None]:
    """``(category, None)`` for an approved non-UK line, ``(None, why)`` when a category word
    appears in a way the rules do not cover (listed, never hidden), ``(None, None)`` otherwise."""
    words = _words(name) + ["|"] + _words(slug.replace("-", " "))
    if "mls" in words or _has(words, "major league soccer"):
        return "MLS", None
    if _has(words, "k league"):
        return "K_LEAGUE", None
    if "nwsl" in words:
        return "NWSL", None
    if _has(words, "copa america") or "conmebol" in words:
        return "COPA_AMERICA", None
    own = _words(name)
    if "instant" in own:
        # Only the plain "Panini Instant" line is approved; "Panini Instant FIFA World Cup" is a
        # World Cup product and is not in the owner's list.
        if own == ["panini", "instant"]:
            return "PANINI_INSTANT", None
        return None, "names 'Instant' with more words than the approved 'Panini Instant'"
    for word in ("korea", "korean", "usa", "us", "american", "america", "argentina", "brasileirao",
                 "libertadores"):
        if word in own:
            return None, f"names '{word}' but matches no approved category"
    return None, None


def dry_run(lines: Iterable[Mapping[str, Any]], seasons: Mapping[str, Mapping[str, Any]],
            hidden: Iterable[tuple[str, str]] = ()) -> dict:
    """Every staged line that matches an approved category, with its row count. Writes nothing.

    ``included``: lines in a PUBLISHED season (what users see today); these are what APPLY
    writes. ``held_season_matches``: the same rule's matches in seasons that are not published
    (listed for the lead, not included). ``ambiguous``: listed, never included.
    """
    hidden = set(hidden)
    included, held, ambiguous = [], [], []
    for line in lines:
        season, slug = str(line.get("season")), str(line.get("line_slug"))
        name = line_title(line)
        rows = sum(len(s.get("cards") or []) for s in line.get("subsets") or [] if isinstance(s, Mapping))
        category, doubt = category_for(name, slug)
        status = (seasons.get(season) or {}).get("status")
        item = {"season": season, "line_slug": slug, "name": name, "rows": rows, "season_status": status,
                "already_hidden": (season, slug) in hidden}
        if doubt:
            ambiguous.append({**item, "why": doubt})
        elif category:
            (included if status == "PUBLISHED" else held).append({**item, "category": category})
    order = lambda item: (item.get("category") or "", item["season"], item["line_slug"])  # noqa: E731
    by_category = {c: {"lines": 0, "rows": 0} for c in CATEGORIES}
    for item in included:
        by_category[item["category"]]["lines"] += 1
        by_category[item["category"]]["rows"] += item["rows"]
    return {"included": sorted(included, key=order), "held_season_matches": sorted(held, key=order),
            "ambiguous": sorted(ambiguous, key=order), "by_category": by_category,
            "lines": len(included), "rows": sum(item["rows"] for item in included)}


def hidden_digest(hidden: Iterable[tuple[str, str]]) -> str:
    """Short digest of the hidden set; written into the publication revision so a change republishes."""
    text = "\n".join(f"{season}/{slug}" for season, slug in sorted(set(hidden)))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# --- database (migration 20261220130000; security-definer functions only) -------------------------

READY_SQL = "select to_regprocedure('tcg_private.football_line_hides_active()') is not null"
ACTIVE_SQL = "select tcg_private.football_line_hides_active()"
PUT_SQL = "select tcg_private.football_line_hide_put($1,$2,$3,$4,$5)"
RESTORE_SQL = "select tcg_private.football_line_hide_restore($1,$2,$3)"
# A line with a seller's card linked to it, or live stock, is never hidden (0 on 20 Dec 2026).
HELD_SQL = "select tcg_private.football_line_holdings($1::jsonb)"


class MigrationMissing(RuntimeError):
    """The hide migration is not applied: nothing can be hidden or read."""


async def active(connection) -> dict[tuple[str, str], dict]:
    """``{(season, line_slug): hide}`` for hides not restored. Raises MigrationMissing."""
    if not await connection.fetchval(READY_SQL):
        raise MigrationMissing("migration 20261220130000 not applied")
    value = await connection.fetchval(ACTIVE_SQL)
    value = json.loads(value) if isinstance(value, str) else (value or [])
    return {(item["season"], item["line_slug"]): item for item in value}


async def apply(connection, plan: dict, *, confirm: str, row_counts: Mapping[tuple[str, str], int] | None = None) -> dict:
    """Write one hide row per included line (idempotent: an active hide is left as it is)."""
    if confirm != CONFIRM_WORD:
        raise PermissionError("confirm word missing")
    current = await active(connection)
    items = plan["included"]
    keys = [{"season": item["season"], "line_slug": item["line_slug"]} for item in items]
    held = await connection.fetchval(HELD_SQL, json.dumps(keys))
    held = json.loads(held) if isinstance(held, str) else (held or [])
    refused = {(item["season"], item["line_slug"]): item for item in held if int(item.get("holdings") or 0) > 0}
    written, unchanged, refused_items = [], [], []
    for item in items:
        key = (item["season"], item["line_slug"])
        if key in refused:
            refused_items.append({**item, "holdings": refused[key]["holdings"]})
            continue
        if key in current:
            unchanged.append(item)
            continue
        await connection.fetchval(PUT_SQL, item["season"], item["line_slug"], item["category"],
                                  REASONS[item["category"]], int(item["rows"]))
        written.append(item)
    return {"written": written, "unchanged": unchanged, "refused_held": refused_items}


async def restore(connection, season: str, line_slug: str, note: str) -> bool:
    return bool(await connection.fetchval(RESTORE_SQL, season, line_slug, note[:200]))
