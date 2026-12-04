"""Consent for keeping a collection on the device, and the collection changes feed
(plan 24-H part 3; owner decision 3 Dec 2026).

Keeping someone signed in is information-only. Keeping their collection and
card data on the device so the app opens faster is optional and off until
they say yes. Every yes, no and withdrawal is one append-only row in
``tcg.device_storage_consents`` (migration 20261204100000), written here under
the person's own sign-in and row-level security. The browser acts on a yes only
after this route has answered that it is recorded.

The changes feed lets a device that holds a saved copy ask "what changed since
I last looked?" instead of downloading the collection again. It answers only
for the caller's own owner account, with the same fields the collection list
already shows, and nothing about money.
"""
from __future__ import annotations

import base64
import binascii
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict

from .access_control import require_owner_portal_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .inventory_collection_filters import ACTIVE_COLLECTION_SQL

# Bump when the storage notice (static/storage-notice.html) changes what is
# kept or why; everyone is then asked again, and old rows keep their version.
STORAGE_NOTICE_VERSION = 1

CHANGES_LIMIT = 500
# A device that has not asked for this long starts again from a fresh copy.
CURSOR_MAX_AGE = timedelta(days=30)
# The next cursor is taken a little before "now", so a change committed while
# this request ran is delivered next time; items may repeat, never go missing.
CURSOR_OVERLAP = timedelta(seconds=10)

router = APIRouter(prefix="/api/v1/owner", tags=["device-storage"])


class DeviceStorageChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: Literal["GRANTED", "REFUSED", "WITHDRAWN"]
    notice_version: int
    source: Literal["SIGN_UP", "SIGN_IN_PROMPT", "PROFILE"]
    device_class: Literal["PHONE", "TABLET", "DESKTOP", "UNKNOWN"] = "UNKNOWN"


LATEST_CHOICE_SQL = """
select id, notice_version, choice, source, device_class, decided_at
from tcg.device_storage_consents
where user_id = tcg.current_user_id()
order by decided_at desc, id desc
limit 1
"""

RECORD_CHOICE_SQL = """
insert into tcg.device_storage_consents(user_id, owner_id, notice_version, choice, source, device_class)
values (tcg.current_user_id(), $1, $2, $3, $4, $5)
returning id, notice_version, choice, source, device_class, decided_at
"""


@router.post("/device-storage-consent", status_code=201)
async def record_device_storage_choice(
    payload: DeviceStorageChoice,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    if payload.notice_version != STORAGE_NOTICE_VERSION:
        # A page opened before the notice changed: it must show the current notice first.
        raise HTTPException(status_code=409, detail={
            "message": "The storage notice has changed. Please read it and choose again.",
            "notice_version": STORAGE_NOTICE_VERSION,
        })
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        latest = await connection.fetchrow(LATEST_CHOICE_SQL)
        # A retry of the same answer from the same kind of device is one decision, not two.
        if (latest is not None and latest["choice"] == payload.choice
                and latest["notice_version"] == payload.notice_version
                and latest["source"] == payload.source
                and latest["device_class"] == payload.device_class):
            return jsonable_encoder({"recorded": True, "replayed": True, "consent": dict(latest)})
        row = await connection.fetchrow(
            RECORD_CHOICE_SQL, access["owner_id"], payload.notice_version, payload.choice,
            payload.source, payload.device_class)
    return jsonable_encoder({"recorded": True, "replayed": False, "consent": dict(row)})


@router.get("/device-storage-consent")
async def read_device_storage_choice(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        latest = await connection.fetchrow(LATEST_CHOICE_SQL)
    return jsonable_encoder({"notice_version": STORAGE_NOTICE_VERSION,
                             "consent": dict(latest) if latest is not None else None})


def encode_cursor(moment: datetime) -> str:
    text = moment.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return base64.urlsafe_b64encode(text.encode("ascii")).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> datetime | None:
    """The moment a cursor stands for, or None if it is not one of ours."""
    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
        moment = datetime.fromisoformat(text)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    return moment if moment.tzinfo is not None else None


# The collection list's own display fields (owner_portal_api.owner_inventory):
# ids, names, picture link, values, status. No cost, no location, no money.
CHANGES_SQL = f"""
select
    i.id, i.inventory_code, i.catalogue_id, i.version, i.sale_intent, i.status,
    p.product_type, p.game, p.name, p.set_name, p.card_number, p.variant, p.rarity,
    coalesce(i.language, p.language) as language,
    i.condition, i.grading_company, i.grade,
    i.market_value_minor, i.store_price_minor, i.recommended_retail_minor,
    i.pricing_updated_at, i.created_at, i.updated_at,
    ({ACTIVE_COLLECTION_SQL}) as in_collection,
    greatest(i.updated_at, coalesce(i.pricing_updated_at, i.updated_at)) as changed_at
from tcg.inventory_items i
join tcg.catalogue_products p on p.id = i.catalogue_id
where i.owner_id = $1
  and greatest(i.updated_at, coalesce(i.pricing_updated_at, i.updated_at)) > $2
order by changed_at, i.id
limit $3
"""


@router.get("/inventory/changes")
async def owner_inventory_changes(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    since: str | None = Query(default=None, max_length=120),
) -> dict:
    """Items of the caller's collection changed or removed since ``since``.

    ``reset: true`` (no cursor, an unreadable or too-old one, or more changes
    than one answer holds) means "throw the saved copy away and load the
    collection again"; ``cursor`` is then where to continue from.
    """
    owner_id = access["owner_id"]
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        now = await connection.fetchval("select now()")
        next_cursor = encode_cursor(now - CURSOR_OVERLAP)
        moment = decode_cursor(since) if since else None
        if moment is None or moment > now or now - moment > CURSOR_MAX_AGE:
            return {"cursor": next_cursor, "reset": True, "changed": [], "removed": []}
        rows = await connection.fetch(CHANGES_SQL, owner_id, moment, CHANGES_LIMIT + 1)
    if len(rows) > CHANGES_LIMIT:
        return {"cursor": next_cursor, "reset": True, "changed": [], "removed": []}
    changed, removed = [], []
    for row in rows:
        item = dict(row)
        item.pop("changed_at")
        if item.pop("in_collection"):
            changed.append(item)
        else:
            # Sold or withdrawn: no longer in the collection the device shows.
            removed.append(item["id"])
    return jsonable_encoder({"cursor": next_cursor, "reset": False, "changed": changed, "removed": removed})
