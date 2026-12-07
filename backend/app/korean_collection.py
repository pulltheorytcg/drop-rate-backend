"""Korean cards: kept in a collection, never sold, never priced (owner decision, 7 Dec 2026).

"Korean cards CAN be added to a collection; selling stays off." With TCG_KOREAN_COLLECTION_ENABLED on:
  - a card read as Korean is added as its own collection item, owned by whoever scans it (the normal
    rule), pointing at the Korean twin of the printing the seller confirmed: the same game, set, number,
    variant and rarity, language Korean. The catalogue has no Korean printings, so the twin is made on
    first use, like catalogue_browser.select makes a canonical row; it has no provider mapping and no
    profile, so it has no picture and no price by construction;
  - every sell door refuses a Korean item with KOREAN_KEEP_NOT_SELL, and the database refuses it too
    (migration 20261207140000: a Korean item can never be FOR_SALE and never carries a price).
With the setting off, Korean stays recognise-only (6 Dec 2026): named, never added.
"""
from __future__ import annotations

import hashlib
from typing import Annotated, Any, Mapping
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

KOREAN_KEEP_NOT_SELL = "Korean cards can be kept in your collection but not sold on Drop Rate yet"
KOREAN_COLLECTION_ONLY = "KOREAN_COLLECTION_ONLY"
KOREAN_LANGUAGES = frozenset({"korean", "ko", "kr", "kor"})
TWIN_PREFIX = "korean-twin:"

# Founders, 7 Dec 2026: how many Korean rows scans have made, to spot junk from misread numbers. A row
# a later scan corrected is left alone (never deleted automatically).
FOUNDER_COUNT_SQL = """
select count(*)::int as rows,
       count(*) filter (where exists(select 1 from tcg.inventory_items i where i.catalogue_id=p.id))::int as rows_kept,
       coalesce((select count(*) from tcg.inventory_items i join tcg.catalogue_products k on k.id=i.catalogue_id
                 where k.identity_key like 'korean-twin:%'), 0)::int as items,
       coalesce(jsonb_agg(jsonb_build_object('name', p.name, 'card_number', p.card_number, 'game', p.game,
                'set_name', p.set_name, 'created_at', p.created_at) order by p.created_at desc)
                filter (where p.id is not null), '[]'::jsonb) as recent
from (select * from tcg.catalogue_products where identity_key like 'korean-twin:%' order by created_at desc) p
"""

# Plain SQL (no database function), the same languages as tcg.is_korean_language in the migration.
KOREAN_ITEM_SQL = """
select lower(btrim(coalesce(i.language,''))) in ('korean','ko','kr','kor')
    or lower(btrim(coalesce(p.language,''))) in ('korean','ko','kr','kor')
from tcg.inventory_items i join tcg.catalogue_products p on p.id=i.catalogue_id
where i.id=$1
"""


def is_korean(value: object) -> bool:
    return str(value or "").strip().casefold() in KOREAN_LANGUAGES


def enabled(settings: Any = None) -> bool:
    """TCG_KOREAN_COLLECTION_ENABLED. With no settings object, read from the environment directly (the
    intake must not need every other API setting to answer this one question)."""
    if settings is not None:
        return bool(getattr(settings, "korean_collection_enabled", False))
    import os  # noqa: PLC0415
    return os.environ.get("TCG_KOREAN_COLLECTION_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def twin_identity_key(printing: Mapping[str, Any]) -> str:
    """One Korean twin per printing: the printing's own identity, language Korean."""
    parts = [str(printing.get(k) or "") for k in ("product_type", "game", "set_name", "card_number", "variant", "rarity")]
    return TWIN_PREFIX + hashlib.sha256("\x1f".join([*parts, "Korean"]).encode("utf-8")).hexdigest()[:40]


def twin_name(printing: Mapping[str, Any], english_name: object = None) -> str:
    """The English name the scan read, else the printing's own name (a Japanese printing's may be kana)."""
    name = " ".join(str(english_name or "").split())
    return (name or str(printing.get("name") or "Korean card"))[:300]


async def korean_twin(connection: Any, printing: Mapping[str, Any], english_name: object = None) -> dict[str, Any]:
    """The Korean twin of a confirmed printing: found, or made once (concurrent intakes share it)."""
    if is_korean(printing.get("language")):
        return dict(printing)
    key = twin_identity_key(printing)
    row = await connection.fetchrow("select * from tcg.catalogue_products where identity_key=$1", key)
    if row is None:
        row = await connection.fetchrow(
            """
            insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name,card_number,variant,rarity,language)
            values($1,$2,$3,$4,$5,$6,$7,$8,'Korean') on conflict(identity_key) do nothing returning *
            """,
            key, printing["product_type"], printing["game"], twin_name(printing, english_name),
            printing["set_name"], printing.get("card_number"), printing["variant"], printing["rarity"])
        if row is None:
            row = await connection.fetchrow("select * from tcg.catalogue_products where identity_key=$1", key)
    if row is None:
        raise HTTPException(status_code=409, detail="The Korean card could not be recorded. Try again.")
    return dict(row)


async def refuse_korean_sale(connection: Any, inventory_id: Any) -> None:
    """Every sell door calls this first: a Korean item is refused with the plain message (409)."""
    if await connection.fetchval(KOREAN_ITEM_SQL, inventory_id):
        raise HTTPException(status_code=409, detail=KOREAN_KEEP_NOT_SELL)


def refuse_korean_item(item: Mapping[str, Any]) -> None:
    """The same refusal from a row the door already holds: a Korean item always carries language
    Korean (the intake sets it); the database also checks the printing's language."""
    if is_korean(item.get("language")):
        raise HTTPException(status_code=409, detail=KOREAN_KEEP_NOT_SELL)


def korean_sale_refused(exc: BaseException) -> bool:
    """The database's own refusal (migration 20261207140000), to answer it with the same message."""
    return getattr(exc, "constraint_name", None) == "korean_items_never_for_sale" or \
        "not sold on Drop Rate yet" in str(exc)


router = APIRouter(prefix="/api/v1/founder/korean-scan-rows", tags=["recognition"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("")
async def korean_scan_rows(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: Korean rows made from scans, how many hold an item, and the newest 50 (to spot misreads)."""
    request_id = getattr(request.state, "request_id", None) or f"korean-scan-rows:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id, readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        row = await connection.fetchrow(FOUNDER_COUNT_SQL)
    recent = row["recent"] if isinstance(row["recent"], list) else __import__("json").loads(row["recent"] or "[]")
    return {"rows": row["rows"], "rows_with_items": row["rows_kept"], "items": row["items"], "recent": recent[:50],
            "note": "Rows a later scan corrected are left in place, never deleted automatically."}
