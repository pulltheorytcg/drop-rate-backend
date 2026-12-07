"""Founder download of one private export by key (7 Dec 2026).

The benchmark job's measurement modes (OP_LOOK and others) put one zip of pictures and a report into the
private object store (category "exports", content-addressed). Founders view them without store
credentials through this route:

    GET /api/v1/founder/exports/{key}

Platform admins only. The key must be exactly "<prefix>/exports/<sha256>.zip"; the bytes read must hash
to that SHA-256 and be at most MAX_BYTES; every download is recorded in the app's audit table. Nothing is
listed, written or made public; no other category or file type can be read here.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .ownership import current_owner

MAX_BYTES = 50 * 1024 * 1024
AUDIT_ENTITY = "RECOGNITION_BENCHMARK"           # allowed by the audit table's check (no migration)
AUDIT_ACTION = "EXPORT_DOWNLOADED"
AUDIT_SQL = """
insert into tcg.marketplace_audit_events(
  owner_id,actor_user_id,action,entity_type,entity_id,old_values,new_values,notes
) values ($1,$2,$3,$4,$5,null,$6::jsonb,$7)
"""

router = APIRouter(prefix="/api/v1/founder/exports", tags=["founder"],
                   dependencies=[Depends(require_platform_admin_request)])


def digest_of(key: str, prefix: str) -> str | None:
    """The SHA-256 a valid export key names, or None."""
    found = re.fullmatch(re.escape(prefix) + r"/exports/([0-9a-f]{64})\.zip", str(key or ""))
    return found.group(1) if found else None


def read_export(storage: Any, key: str, digest: str) -> bytes:
    response = storage.client.get_object(Bucket=storage.config.bucket, Key=key)
    body = response["Body"]
    try:
        data = body.read(MAX_BYTES + 1)
    finally:
        body.close()
    if not data or len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != digest:
        raise HTTPException(status_code=409, detail="The export did not match its key")
    return data


@router.get("/{key:path}")
async def download_export(key: str, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    from .object_storage import configured_object_storage  # noqa: PLC0415
    storage = configured_object_storage()
    if storage is None:
        raise HTTPException(status_code=409, detail="The private object store is not configured")
    digest = digest_of(key, storage.config.prefix)
    if digest is None:
        raise HTTPException(status_code=404, detail="Not an export")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        try:
            data = read_export(storage, key, digest)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - a missing or unreadable object is just not found
            raise HTTPException(status_code=404, detail="Not found") from exc
        owner = await current_owner(connection)
        await connection.execute(AUDIT_SQL, owner["id"], user.user_id, AUDIT_ACTION, AUDIT_ENTITY,
                                 UUID(digest[:32]), json.dumps({"key": key, "size_bytes": len(data),
                                                                "request_id": str(request.state.request_id)}),
                                 "Founder downloaded a private measurement export")
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{digest[:12]}.zip"',
                             "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
