"""Catalogue rows without a catalogue product profile (library links, 4 Dec 2026).

The Collectr snapshot import (``imports._ensure_collectr_catalogue``) created
catalogue rows without the ``tcg.catalogue_product_profiles`` row every other
import path creates. On 4 Dec 2026 that left 38 One Piece card rows (29 Nov
import, one stock item each) that the provider-mapping trigger refuses to link
("Catalogue product profile is required", SQLSTATE 23503).

* ``ensure_profile`` gives a catalogue row the same profile the September
  legacy rows have (game's system, CARD or SEALED, ``LEGACY_UNREVIEWED``) when
  it has none; the import now calls it for every row it creates or reuses.
* ``GET  /api/v1/founder/catalogue/missing-profiles/report``: dry run, every
  row without a profile and the profile it would get (or why it gets none).
* ``POST /api/v1/founder/catalogue/missing-profiles/apply``: confirm word,
  named rows (at most 100), one savepoint per row, insert only
  (``on conflict do nothing``): nothing existing is changed or deleted.

Profiles are inserted by platform admins only (the table's ``api_insert``
policy); the import routes are platform-admin only too.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from typing import Annotated, Any, Literal, Mapping
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .recognition_games import SYSTEM_BY_GAME

logger = logging.getLogger(__name__)

CONFIRMATION = "CREATE_CATALOGUE_PROFILES"
MAX_APPLY = 100
SOURCE_IMPORT = "COLLECTR_IMPORT"
SOURCE_BACKFILL = "PROFILE_BACKFILL_20261204"
COLLECTIBLE_TYPE = {"CARD": "CARD", "SEALED": "SEALED", "COLLECTION": "SEALED"}

MISSING_SQL = """select p.id,p.game,p.product_type,p.name,p.card_number,p.language,p.identity_key,p.created_at,
       (select count(*) from tcg.inventory_items i where i.catalogue_id=p.id) as stock_items
from tcg.catalogue_products p
where not exists(select 1 from tcg.catalogue_product_profiles pr where pr.catalogue_id=p.id)
order by p.created_at,p.id"""
HAS_PROFILE_SQL = "select exists(select 1 from tcg.catalogue_product_profiles where catalogue_id=$1)"
INSERT_SQL = """insert into tcg.catalogue_product_profiles(catalogue_id,system_code,collectible_type,identity_status,attributes)
values($1,$2,$3,'LEGACY_UNREVIEWED',$4::jsonb)
on conflict (catalogue_id) do nothing
returning catalogue_id"""


def proposed_profile(product: Mapping[str, Any]) -> tuple[dict[str, str] | None, str | None]:
    """The profile a row would get, or (None, reason). Only games with exactly one system."""
    collectible = COLLECTIBLE_TYPE.get(str(product.get("product_type") or ""))
    if collectible is None:
        return None, "PRODUCT_TYPE_NOT_CARD_OR_SEALED"
    system = SYSTEM_BY_GAME.get(str(product.get("game") or ""))
    if system is None:
        # e.g. "Dragon Ball Super" (Masters or Fusion World?) or a game we do not list: a person decides.
        return None, "GAME_HAS_NO_SINGLE_SYSTEM"
    return {"system_code": system, "collectible_type": collectible}, None


async def ensure_profile(connection: Any, catalogue_id: UUID, product: Mapping[str, Any], *,
                         source: str) -> str:
    """Give a catalogue row its profile if it has none: 'CREATED', 'EXISTS' or the reason it gets none."""
    if await connection.fetchval(HAS_PROFILE_SQL, catalogue_id):
        return "EXISTS"
    profile, reason = proposed_profile(product)
    if profile is None:
        logger.warning("CATALOGUE_PROFILE_NOT_CREATED catalogue=%s reason=%s", catalogue_id, reason)
        return str(reason)
    inserted = await connection.fetchval(INSERT_SQL, catalogue_id, profile["system_code"], profile["collectible_type"],
                                         json.dumps({"identity_source": source}))
    return "CREATED" if inserted else "EXISTS"


router = APIRouter(prefix="/api/v1/founder/catalogue/missing-profiles", tags=["catalogue"],
                   dependencies=[Depends(require_platform_admin_request)])


def _entry(row: Mapping[str, Any]) -> dict[str, Any]:
    profile, reason = proposed_profile(row)
    return {"catalogue_id": str(row["id"]), "game": row.get("game"), "product_type": row.get("product_type"),
            "name": row.get("name"), "card_number": row.get("card_number"), "language": row.get("language"),
            "source": "COLLECTR_IMPORT" if str(row.get("identity_key") or "").startswith("collectr:") else "OTHER",
            "created_at": row.get("created_at"), "stock_items": row.get("stock_items"),
            "profile": profile, "reason": reason}


@router.get("/report")
async def missing_profiles_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: catalogue rows without a profile and the profile each would get. Changes nothing."""
    request_id = getattr(request.state, "request_id", None) or f"missing-profiles:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [_entry(dict(r)) for r in await connection.fetch(MISSING_SQL)]
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        counts[str(row["game"])]["READY" if row["profile"] else row["reason"]] += 1
    ready = [r["catalogue_id"] for r in rows if r["profile"]]
    return {"mode": "DRY_RUN", "rows_without_profile": len(rows),
            "per_game": {game: dict(c) for game, c in sorted(counts.items())},
            "ready_total": len(ready), "ready_ids": ready[:MAX_APPLY], "rows": rows,
            "apply": {"confirm": CONFIRMATION, "max_per_call": MAX_APPLY},
            "profile": {"identity_status": "LEGACY_UNREVIEWED", "attributes": {"identity_source": SOURCE_BACKFILL}},
            "note": "Nothing was changed. Apply only adds missing profiles; no existing row is changed or deleted."}


class ProfileApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["CREATE_CATALOGUE_PROFILES"]
    catalogue_ids: list[UUID] = Field(min_length=1, max_length=MAX_APPLY)


@router.post("/apply")
async def missing_profiles_apply(payload: ProfileApply, request: Request,
                                 user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Add the missing profile to each named row (insert only, one savepoint per row)."""
    request_id = getattr(request.state, "request_id", None) or f"missing-profiles-apply:{uuid4()}"
    results = []
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        async with connection.transaction():
            missing = {str(r["id"]): dict(r) for r in await connection.fetch(MISSING_SQL)}
            for cid in sorted({str(value) for value in payload.catalogue_ids}):
                row = missing.get(cid)
                if row is None:
                    results.append({"catalogue_id": cid, "status": "SKIPPED", "reason": "HAS_PROFILE_OR_NOT_FOUND"})
                    continue
                try:
                    async with connection.transaction():
                        status = await ensure_profile(connection, UUID(cid), row, source=SOURCE_BACKFILL)
                except asyncpg.PostgresError as exc:
                    results.append({"catalogue_id": cid, "status": "REFUSED", "sqlstate": exc.sqlstate})
                    logger.warning("CATALOGUE_PROFILE_REFUSED catalogue=%s sqlstate=%s", cid, exc.sqlstate)
                    continue
                if status == "CREATED":
                    results.append({"catalogue_id": cid, "status": "CREATED", "profile": proposed_profile(row)[0]})
                    logger.info("CATALOGUE_PROFILE_CREATED catalogue=%s actor=%s", cid, user.user_id)
                else:
                    results.append({"catalogue_id": cid, "status": "SKIPPED", "reason": status})
    counts: dict[str, int] = defaultdict(int)
    for row in results:
        counts[row["status"]] += 1
    return {"mode": "APPLY", "results": results, "counts": dict(counts)}
