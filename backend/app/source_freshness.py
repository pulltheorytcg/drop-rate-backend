"""A founder alert when a catalogue or price source goes quiet (plan 25, R6 item 3).

Cardmarket's public price files were last regenerated on 2 Dec 2026 02:41 (UK).
The daily runs kept marking prices "checked", so nothing showed it for two
days. This module reads only what the existing jobs already store and raises
one Action Required item per quiet source:

* every daily reference source (``catalogue_maintenance.SOURCES``): no
  COMPLETE run in ``tcg.reference_sync_runs`` for ``SYNC_MAX_AGE`` (48 hours);
* the Cardmarket price files, by the file date the importers store
  (``pricing_updated_at`` for One Piece and both Dragon Ball games, and
  ``observed_at`` for the Magic, Yu-Gi-Oh! and Lorcana guides): older than
  ``PRICE_FILE_MAX_AGE`` (36 hours; the files are published once a day).

The item closes by itself once the source is fresh again. It is written as
the configured maintenance actor (a platform admin) on that admin's own
owner, like the other automation alerts. Read-only otherwise: no provider is
called, nothing is retried and no price is changed. Called once an hour from
the existing daily catalogue pass; never raises into it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from .action_required import resolve_action_required, upsert_action_required

log = logging.getLogger(__name__)

SYNC_MAX_AGE = timedelta(hours=48)
PRICE_FILE_MAX_AGE = timedelta(hours=36)
SOURCE_STALE = "CATALOGUE_SOURCE_STALE"
PRICE_FILE_STALE = "PRICE_FILE_STALE"

# (key, label, SQL returning the file date as last_at)
PRICE_FILES: tuple[tuple[str, str, str], ...] = (
    ("cardmarket:ONE_PIECE_CARD_GAME", "Cardmarket price file, One Piece",
     "select max(pricing_updated_at) as last_at from tcg.reference_market_prices "
     "where system_code='ONE_PIECE_CARD_GAME'"),
    ("cardmarket:DRAGON_BALL_SUPER_MASTERS", "Cardmarket price file, Dragon Ball Super Masters",
     "select max(pricing_updated_at) as last_at from tcg.reference_market_prices "
     "where system_code='DRAGON_BALL_SUPER_MASTERS'"),
    ("cardmarket:DRAGON_BALL_SUPER_FUSION_WORLD", "Cardmarket price file, Dragon Ball Fusion World",
     "select max(pricing_updated_at) as last_at from tcg.reference_market_prices "
     "where system_code='DRAGON_BALL_SUPER_FUSION_WORLD'"),
    ("cardmarket:r2_first", "Cardmarket price files, Magic, Yu-Gi-Oh! and Lorcana",
     "select max(observed_at) as last_at from tcg.r2_first_cardmarket_guides"),
)

LAST_COMPLETE_SQL = """
select s.source, (select max(r.finished_at) from tcg.reference_sync_runs r
                  where r.source=s.source and r.status='COMPLETE') as last_at
from unnest($1::text[]) s(source)
"""

ADMIN_OWNER_SQL = """
select owner_id from tcg.owner_memberships
where user_id=tcg.current_user_id() and active and role='PLATFORM_ADMIN' and tcg.is_platform_admin()
order by created_at limit 1
"""

OPEN_SQL = "select 1 from tcg.action_required_items where owner_id=$1 and dedupe_key=$2 and status='OPEN'"


def dedupe_key(code: str, key: str) -> str:
    return f"{code.lower()}:{key}"


def _age_hours(last_at: datetime | None, now: datetime) -> float | None:
    return None if last_at is None else round((now - last_at).total_seconds() / 3600, 1)


async def findings(connection, *, now: datetime, sources: list[str]) -> list[dict[str, Any]]:
    """One entry per watched source: stale or not, with its last date. Read-only."""
    out: list[dict[str, Any]] = []
    for row in await connection.fetch(LAST_COMPLETE_SQL, list(sources)):
        last_at = row["last_at"]
        out.append({"code": SOURCE_STALE, "key": f"sync:{row['source']}",
                    "label": f"Daily catalogue source {row['source']}",
                    "last_at": last_at, "max_age_hours": SYNC_MAX_AGE.total_seconds() / 3600,
                    "stale": last_at is None or now - last_at > SYNC_MAX_AGE})
    for key, label, sql in PRICE_FILES:
        last_at = (await connection.fetchrow(sql))["last_at"]
        # A file never loaded is not "gone quiet": the coverage reports show it.
        out.append({"code": PRICE_FILE_STALE, "key": key, "label": label, "last_at": last_at,
                    "max_age_hours": PRICE_FILE_MAX_AGE.total_seconds() / 3600,
                    "stale": last_at is not None and now - last_at > PRICE_FILE_MAX_AGE})
    for item in out:
        item["age_hours"] = _age_hours(item["last_at"], now)
    return out


def _texts(item: dict[str, Any]) -> tuple[str, str, str]:
    when = item["last_at"].strftime("%d %b %H:%M UTC") if item["last_at"] else "never"
    if item["code"] == PRICE_FILE_STALE:
        return (f"{item['label']} has not changed since {when}",
                f"The newest file date is {item['age_hours']} hours old; the file is normally published "
                "every day. Prices from it are no longer current, and the importer refuses a file older "
                "than 3 days, after which these guide prices expire.",
                "Check whether the provider has stopped publishing (its file date) or our download is "
                "failing (the daily price run receipt). Nothing is changed automatically.")
    return (f"{item['label']} has not completed since {when}",
            f"No complete run for {item['age_hours'] if item['age_hours'] is not None else 'over 48'} hours. "
            "New cards, sets and pictures from this source are not reaching the catalogue or the scanner.",
            "Open the latest run in tcg.reference_sync_runs for its failure reason. This closes by itself "
            "after the next complete run.")


async def check_and_alert(connection, *, now: datetime | None = None, sources: list[str],
                          actor_user_id: UUID) -> dict[str, Any]:
    """Open an item for each quiet source and close it once fresh. Inside the caller's admin transaction."""
    now = now or datetime.now(timezone.utc)
    owner_id = await connection.fetchval(ADMIN_OWNER_SQL)
    if owner_id is None:
        raise PermissionError("Source freshness alerts need a platform-admin actor")
    report = {"checked": 0, "stale": [], "opened": 0, "closed": 0}
    for item in await findings(connection, now=now, sources=sources):
        report["checked"] += 1
        key = dedupe_key(item["code"], item["key"])
        if item["stale"]:
            report["stale"].append(item["key"])
            log.warning("SOURCE_FRESHNESS_STALE key=%s last_at=%s age_hours=%s", item["key"],
                        item["last_at"].isoformat() if item["last_at"] else None, item["age_hours"])
            if await connection.fetchval(OPEN_SQL, owner_id, key):
                continue  # already open: no write every hour
            title, detail, action = _texts(item)
            await upsert_action_required(
                connection, owner_id=owner_id, category="AUTOMATION", code=item["code"],
                entity_type="IMPORT_BATCH", entity_id=uuid5(NAMESPACE_URL, f"source-freshness:{item['key']}"),
                dedupe_key=key, title=title, detail=detail, recommended_action=action, severity="HIGH",
                metadata={"source_key": item["key"], "age_hours": item["age_hours"],
                          "max_age_hours": item["max_age_hours"],
                          "last_at": item["last_at"].isoformat() if item["last_at"] else None})
            report["opened"] += 1
        elif await resolve_action_required(connection, owner_id=owner_id, dedupe_key=key,
                                           actor_user_id=actor_user_id) is not None:
            report["closed"] += 1
    return report
