"""Printings a scan read but the reference library does not have (plan 25, R6 item 1).

A scan that reads a card number confidently, for a game we sync daily, and
finds no printing with that number in ``tcg.reference_cards`` (for example
One Piece ST30-007 before its source listed it) left no trace except inside
the scan's own observation. This module turns those scans into a queue:

* **fed by scans**: computed from ``tcg.recognition_runs.ai_observation`` of
  the last ``WINDOW_DAYS`` days (number read with confidence of at least
  ``MIN_NUMBER_CONFIDENCE``). Nothing is written by the scan path, so scan
  speed is untouched; no migration.
* **retried first**: the daily catalogue pass runs the sources of games with
  open entries before the others (``sources_first``). An entry leaves the
  queue by itself once the library has a printing with that number.
* **visible to founders**: ``GET /api/v1/founder/recognition/missing-printings``.

The same number rule as the scan's own library lookup
(``reference_library.reference_candidates``): exact number key, or for a
Pokemon number read without its "/total" the part before it; language as read
or 'Unknown'. Partial reads ("FB05-0") are not entries. Read-only.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .recognition_games import SYSTEM_BY_GAME, set_number_prefix
from .reference_library import number_key

WINDOW_DAYS = 30
MIN_NUMBER_CONFIDENCE = 0.85
# Games with a daily reference sync (catalogue_maintenance.SOURCES), and their sources.
SOURCES_BY_SYSTEM: dict[str, tuple[str, ...]] = {
    "POKEMON_TCG": ("tcgdex",),
    "ONE_PIECE_CARD_GAME": ("punk", "one_piece_official"),
    "DRAGON_BALL_SUPER_MASTERS": ("dragon_ball_masters",),
    "DRAGON_BALL_SUPER_FUSION_WORLD": ("dragon_ball_fusion",),
    "NARUTO_KAYOU": ("naruto_kayou",),
    "NARUTO_BANDAI_LEGACY": ("naruto_bandai",),
}

RECENT_READS_SQL = """
select r.id, r.created_at,
       r.ai_observation->>'game' as game,
       coalesce(nullif(r.ai_observation->>'language',''),'Unknown') as language,
       btrim(r.ai_observation->>'card_number') as card_number,
       nullif(btrim(r.ai_observation->>'set_code'),'') as set_code
from tcg.recognition_runs r
where r.created_at > now() - make_interval(days => $1)
  and coalesce(btrim(r.ai_observation->>'card_number'),'') <> ''
  and (r.ai_observation->>'card_number_confidence') ~ '^[0-9.]+$'
  and (r.ai_observation->>'card_number_confidence')::numeric >= $2
order by r.created_at
"""

# $1 systems, $2 languages, $3 number keys, $4 "Pokemon read without /total".
IN_LIBRARY_SQL = """
select k.i
from unnest($1::text[],$2::text[],$3::text[],$4::boolean[]) with ordinality k(system_code,language,number_key,partial,i)
where exists(
  select 1 from tcg.reference_cards c
  where c.system_code=k.system_code and c.language in (k.language,'Unknown')
    and (c.number_key=k.number_key or (k.partial and split_part(c.number_key,':/:',1)=k.number_key)))
"""


async def open_entries(connection, *, days: int = WINDOW_DAYS) -> list[dict[str, Any]]:
    """The queue: one entry per (game, language, number) read but not in the library."""
    reads = []
    for row in await connection.fetch(RECENT_READS_SQL, days, MIN_NUMBER_CONFIDENCE):
        system = SYSTEM_BY_GAME.get(row["game"])
        number = str(row["card_number"]).upper()
        if system not in SOURCES_BY_SYSTEM or set_number_prefix(number):
            continue
        key = number_key(number)
        if not key:
            continue
        reads.append({**dict(row), "system_code": system, "card_number": number, "number_key": key,
                      "partial": system == "POKEMON_TCG" and "/" not in number})
    if not reads:
        return []
    found = {int(r["i"]) for r in await connection.fetch(
        IN_LIBRARY_SQL, [r["system_code"] for r in reads], [r["language"] for r in reads],
        [r["number_key"] for r in reads], [r["partial"] for r in reads])}
    grouped: dict[tuple, dict[str, Any]] = defaultdict(lambda: {"scan_count": 0, "run_ids": [], "set_codes": set()})
    for index, read in enumerate(reads, start=1):
        if index in found:
            continue
        entry = grouped[(read["system_code"], read["language"], read["card_number"])]
        entry.update(system_code=read["system_code"], language=read["language"], card_number=read["card_number"])
        entry["scan_count"] += 1
        entry.setdefault("first_seen", read["created_at"])
        entry["last_seen"] = read["created_at"]
        if read["set_code"]:
            entry["set_codes"].add(read["set_code"])
        if len(entry["run_ids"]) < 5:
            entry["run_ids"].append(str(read["id"]))
    out = []
    for entry in grouped.values():
        entry["set_codes"] = sorted(entry["set_codes"])
        entry["sources"] = list(SOURCES_BY_SYSTEM[entry["system_code"]])
        out.append(entry)
    out.sort(key=lambda e: (-e["scan_count"], e["system_code"], e["card_number"]))
    return out


def sources_first(sources: tuple[str, ...] | list[str], entries: list[dict[str, Any]]) -> list[str]:
    """The daily source order with the sources of games that have open entries moved to the front."""
    wanted = {source for entry in entries for source in entry.get("sources", ())}
    return [s for s in sources if s in wanted] + [s for s in sources if s not in wanted]


router = APIRouter(tags=["recognition"])


@router.get("/api/v1/founder/recognition/missing-printings",
            dependencies=[Depends(require_platform_admin_request)])
async def missing_printings(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                            days: int = Query(default=WINDOW_DAYS, ge=1, le=90)) -> dict:
    """Founder list: numbers scans read that the library does not have, most scanned first."""
    request_id = getattr(request.state, "request_id", None) or f"missing-printings:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        entries = await open_entries(connection, days=days)
    for entry in entries:
        entry["first_seen"] = entry["first_seen"].isoformat()
        entry["last_seen"] = entry["last_seen"].isoformat()
    return {"days": days, "min_number_confidence": MIN_NUMBER_CONFIDENCE, "open": len(entries),
            "items": entries}
