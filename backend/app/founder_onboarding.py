from __future__ import annotations

import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from .auth import AuthenticatedUser, require_user


router = APIRouter(tags=["founder-onboarding"])


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class FounderInviteCreate(BaseModel):
    invited_name: str = Field(min_length=1, max_length=120)
    invited_email: str | None = Field(default=None, max_length=320)
    founder_slot: int = Field(ge=1, le=3)
    expires_in_days: int = Field(default=7, ge=1, le=30)

    @field_validator("invited_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        return value.strip()

    @field_validator("invited_email")
    @classmethod
    def clean_optional_email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip().lower()
        if "@" not in clean or clean.startswith("@") or clean.endswith("@"):
            raise ValueError("Enter a valid email address")
        return clean


class FounderInviteRedeem(BaseModel):
    token: str = Field(min_length=20, max_length=500)
    display_name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=320)

    @field_validator("token", "display_name")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        clean = value.strip().lower()
        if "@" not in clean or clean.startswith("@") or clean.endswith("@"):
            raise ValueError("Enter a valid email address")
        return clean


# Plan 16 account fixes (29 Nov 2026): founder invites are retired. A redeemed
# invite created a PLATFORM_ADMIN membership but never the founder roster row
# (tcg.founder_app_accounts, writable only by an audited operator enrollment),
# so the new founder could never sign in. All three founder slots are filled;
# a new founder is enrolled by Drop Rate directly. Fail closed with one clear
# message instead of creating an account that cannot be used.
FOUNDER_INVITES_RETIRED = (
    "Founder invitations are no longer used. Drop Rate adds founders directly; "
    "if you were sent one of these links, contact Drop Rate."
)


def _retired() -> HTTPException:
    return HTTPException(status_code=410, detail=FOUNDER_INVITES_RETIRED)


@router.post("/api/v1/founder-invites")
async def create_founder_invite(
    payload: FounderInviteCreate,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    raise _retired()


@router.get("/api/v1/public/founder-invites/{token}")
async def preview_founder_invite(token: str, request: Request) -> dict:
    raise _retired()


@router.post("/api/v1/founder-invites/redeem")
async def redeem_founder_invite(
    payload: FounderInviteRedeem,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    raise _retired()
