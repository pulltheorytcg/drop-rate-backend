"""Today's card-pages pass progress, so a pass cut short by a deploy carries on where it stopped.

Stored in ``tcg.card_pages_progress`` (migration ``20261214190000_card_pages_progress.sql``) through
three fixed functions: the set addresses finished today, each set's price coverage (for the monthly
price index) and, once the pass ends, when it finished and its counts.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any, Iterable, Mapping
from uuid import UUID, uuid4

from .db import user_connection

GET_SQL = "select tcg_private.card_pages_progress_get($1::date)"
MARK_SQL = "select tcg_private.card_pages_progress_mark($1::date, $2::text[], $3::jsonb)"
FINISH_SQL = "select tcg_private.card_pages_progress_finish($1::date, $2::jsonb)"
SEPARATOR = "|"


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def coverage_out(coverage: Mapping[tuple[str, str], Any]) -> dict[str, Any]:
    """{(system, set title): ...} as JSON object keys."""
    return {f"{system}{SEPARATOR}{name}": value for (system, name), value in coverage.items()}


def coverage_in(stored: Mapping[str, Any] | None) -> dict[tuple[str, str], Any]:
    out = {}
    for key, value in (stored or {}).items():
        system, _, name = key.partition(SEPARATOR)
        out[(system, name)] = value
    return out


async def get(pool: Any, actor_user_id: UUID, on: date) -> dict[str, Any]:
    async with user_connection(pool, actor_user_id, f"card-pages-progress:{uuid4()}",
                               readonly_snapshot=True) as connection:
        data = _json(await connection.fetchval(GET_SQL, on)) or {}
    return {"done": set(data.get("done") or []), "coverage": coverage_in(data.get("coverage")),
            "finished_at": data.get("finished_at"), "started_at": data.get("started_at")}


async def mark(pool: Any, actor_user_id: UUID, on: date, handles: Iterable[str],
               coverage: Mapping[tuple[str, str], Any]) -> int:
    async with user_connection(pool, actor_user_id, f"card-pages-progress:{uuid4()}") as connection:
        return int(await connection.fetchval(MARK_SQL, on, list(handles),
                                             json.dumps(coverage_out(coverage), default=str)) or 0)


async def finish(pool: Any, actor_user_id: UUID, on: date, report: Mapping[str, Any]) -> None:
    async with user_connection(pool, actor_user_id, f"card-pages-progress:{uuid4()}") as connection:
        await connection.execute(FINISH_SQL, on, json.dumps(report, default=str))
