from __future__ import annotations

from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder

from .auth import AuthenticatedUser, require_user
from .db import user_connection


router = APIRouter(prefix="/api/v1/access", tags=["access-control"])


async def current_access_context(connection: asyncpg.Connection) -> dict:
    rows = await connection.fetch(
        """
        select
            m.user_id,
            m.owner_id,
            m.role,
            m.active as membership_active,
            o.display_name,
            o.owner_type,
            o.active as owner_active,
            o.founder_slot,
            tcg.is_platform_admin() as founder_authorized
        from tcg.owner_memberships m
        join tcg.owners o on o.id=m.owner_id
        where m.user_id=tcg.current_user_id()
          and m.active
          and o.active
        order by m.created_at,m.id
        limit 2
        """
    )
    if not rows:
        raise HTTPException(status_code=403, detail="No active owner membership")
    if len(rows) > 1:
        raise HTTPException(
            status_code=409,
            detail="Multiple active owner memberships require administrator review",
        )

    row = rows[0]
    role = str(row["role"])
    if role not in {"PLATFORM_ADMIN", "OWNER"}:
        raise HTTPException(status_code=403, detail="Unsupported access role")
    if role == "PLATFORM_ADMIN" and not row["founder_authorized"]:
        raise HTTPException(status_code=403, detail="Founder account is not authorized")

    return {
        "user_id": row["user_id"],
        "owner_id": row["owner_id"],
        "access_role": role,
        "owner_type": row["owner_type"],
        "display_name": row["display_name"],
        "founder_slot": row["founder_slot"],
        "founder_hq_allowed": role == "PLATFORM_ADMIN",
        "business_allowed": (role == "PLATFORM_ADMIN" and row["owner_type"] == "FOUNDER"
                             and row["founder_slot"] in (1, 2, 3)),
        "portal": "FOUNDER_HQ" if role == "PLATFORM_ADMIN" else "OWNER_PORTAL",
    }


def is_founder(access: dict) -> bool:
    """The one founder test (plan 16 account fixes).

    True only for a roster-enrolled founder: PLATFORM_ADMIN membership (which
    current_access_context already refuses without the founder roster) on a
    FOUNDER owner in slot 1-3. Every "is this a founder?" decision in Python
    and in the screens (access.business_allowed) uses this.
    """

    return access.get("business_allowed") is True


async def require_platform_admin(connection: asyncpg.Connection) -> dict:
    context = await current_access_context(connection)
    if context["access_role"] != "PLATFORM_ADMIN":
        raise HTTPException(status_code=403, detail="Platform administrator access required")
    return context


@router.get("/me")
async def get_access_context(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
):
    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        context = await current_access_context(connection)
    return jsonable_encoder({"access": context})


async def require_platform_admin_request(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """FastAPI dependency for routes that belong exclusively to Founder HQ admins."""

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        return await require_platform_admin(connection)


async def require_owner_portal(connection: asyncpg.Connection) -> dict:
    context = await current_access_context(connection)
    # Founders use the same personal workspace. The roster check above remains
    # authoritative; every owner endpoint still scopes data to context.owner_id.
    owner = context["access_role"] == "OWNER" and context["portal"] == "OWNER_PORTAL"
    if not owner and not context["business_allowed"]:
        raise HTTPException(status_code=403, detail="Owner portal access required")
    return context


async def require_owner_portal_request(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Personal workspace APIs for owners and verified, rostered founders."""

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        return await require_owner_portal(connection)


async def require_business_founder(connection: asyncpg.Connection) -> dict:
    """Only the existing three verified founder-roster accounts, never role claims.

    current_access_context calls the database roster predicate on every request.
    This adds no membership, service-role bypass or cross-owner write authority.
    """
    context = await require_platform_admin(connection)
    if not context["business_allowed"]:
        raise HTTPException(status_code=403, detail="Verified founder Business access required")
    return context
