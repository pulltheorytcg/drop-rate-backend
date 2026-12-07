"""A seller picks the finish of a card added from the library as "Unknown" (7 Dec 2026).

A library printing becomes a catalogue card whose variant is its finish when the library makes it
certain, otherwise "Unknown", which never prices (migration 20261207080000). The seller's one tap
calls this: the copy moves to that finish's catalogue card of the same printing (made if needed).
All rules live in tcg.set_inventory_finish:

* the card's owner (or a founder) only;
* refused while the copy is for sale, reserved, sold or linked to any channel;
* only a finish the game has (Pokemon: Normal, Holofoil, Reverse Holofoil; One Piece and Dragon
  Ball: Normal, Foil), and only from "Unknown";
* idempotent; owner, cost, price and history unchanged; identity_confirmed keeps its value;
  one audit event.

POST /api/v1/inventory/{inventory_id}/finish  {"finish": "Reverse Holofoil"}
"""
from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .auth import AuthenticatedUser, require_user
from .db import user_connection

FINISH_SQL = "select tcg.set_inventory_finish($1,$2)"
FINISHES = ("Normal", "Holofoil", "Reverse Holofoil", "Foil")

router = APIRouter(prefix="/api/v1/inventory", tags=["inventory"])


class FinishPick(BaseModel):
    model_config = ConfigDict(extra="forbid")
    finish: Literal["Normal", "Holofoil", "Reverse Holofoil", "Foil"]


@router.post("/{inventory_id}/finish")
async def pick_finish(inventory_id: UUID, payload: FinishPick, request: Request,
                      user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Move this copy to its printing's card in the chosen finish."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        try:
            catalogue_id = await connection.fetchval(FINISH_SQL, inventory_id, payload.finish)
        except asyncpg.InsufficientPrivilegeError as exc:
            raise HTTPException(403, "Only the card's owner can choose its finish") from exc
        except asyncpg.NoDataFoundError as exc:
            raise HTTPException(404, "Card not found") from exc
        except asyncpg.InvalidParameterValueError as exc:
            raise HTTPException(422, "That finish does not exist for this game") from exc
        except asyncpg.CheckViolationError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"inventory_id": str(inventory_id), "catalogue_id": str(catalogue_id), "finish": payload.finish}
