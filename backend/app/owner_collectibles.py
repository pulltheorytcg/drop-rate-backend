"""Owner-bound sports card and figure intake through the shared copy engine.

Plan 18 WP-C adds two more hand-entered kinds, for items the scanner read but
the catalogue does not hold yet (owner's 29 Nov test: a PSA slab with its
grader, grade and certificate all read could not be added; a sealed tin had
no entry at all):

* GRADED_CARD: a graded trading card recorded from its slab label.
* SEALED: a sealed product recorded by name.

Both record what the owner states and nothing more. No printing is guessed
(CLAUDE.md §9): the entry is a new hand-entered catalogue record, the copy is
saved unconfirmed in the personal collection, and its note says the exact
catalogue match is still to be linked.
"""
from __future__ import annotations

import json
from typing import Annotated, Literal

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import ConfigDict, Field, model_validator

from .access_control import require_owner_portal_request, require_platform_admin_request
from .allowed_sports import NOT_ALLOWED as SPORT_NOT_ALLOWED, sport_allowed
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .inventory_intake import create_inventory_intake
from .recognition_games import SYSTEM_BY_GAME
from .schemas import ManualCatalogueCreate, ManualInventoryCreate
from .unlinked_items import LABEL_VARIANT, SEALED_VARIANT

LABEL_NOTE = "Added from the slab label. Exact catalogue printing not linked yet."
SEALED_NOTE = "Added by name. Not in the Drop Rate catalogue yet."


router = APIRouter(tags=["owner-collectibles"])


class CollectibleCatalogueCreate(ManualCatalogueCreate):
    model_config = ConfigDict(extra="forbid")


class CollectibleIntakeRequest(ManualInventoryCreate):
    model_config = ConfigDict(extra="forbid")

    category: Literal["SPORTS", "FIGURES", "GRADED_CARD", "SEALED"]
    new_catalogue: CollectibleCatalogueCreate | None = None
    # Listing price belongs to the later sale flow, not collection admission.
    store_price_minor: None = None
    copy_serial_number: str | None = Field(default=None, max_length=80)
    # Football checklist reference the seller picked (football_checklist_api.after_seller_add).
    # Not part of the edition identity; only links it and copies that one card's picture.
    reference_key: str | None = Field(default=None, pattern=r"^x:[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_category(self):
        product = self.new_catalogue
        if self.category in {"GRADED_CARD", "SEALED"}:
            # These kinds exist only for items with no catalogue entry; an
            # existing entry is added through the normal scan or search.
            if product is None or self.catalogue_id is not None:
                raise ValueError("Enter the item's details, or choose it from the catalogue instead")
            if product.sports_card is not None or product.figure_details is not None or product.comic_printing is not None:
                raise ValueError("Use the matching category for this item")
            if product.game not in SYSTEM_BY_GAME:
                raise ValueError("Choose the game this item belongs to")
            if not (self.language or product.language):
                raise ValueError("Choose the item's language")
            # The variant says plainly that this is not a checked catalogue
            # entry; it also keeps the record private (unlinked_items.py).
            product.variant = LABEL_VARIANT if self.category == "GRADED_CARD" else SEALED_VARIANT
            product.rarity = ""
            if self.category == "GRADED_CARD":
                if product.product_type != "CARD" or not (product.card_number or "").strip():
                    raise ValueError("Enter the card number shown on the slab label")
                if not (self.grading_company and self.grade and self.certificate_number):
                    raise ValueError("Enter the grading company, grade and certificate number from the label")
                if self.condition or self.seal_status:
                    raise ValueError("A graded card uses its grade, not a raw condition")
            else:
                if product.product_type != "SEALED":
                    raise ValueError("Sealed products must be saved as sealed products")
                if self.seal_status != "SEALED":
                    raise ValueError("Only factory-sealed products can be added here")
                if self.grading_company or self.grade or self.certificate_number or self.condition:
                    raise ValueError("Sealed products do not use a card condition or grade")
        if product is not None:
            if self.category == "SPORTS" and (product.product_type != "CARD" or product.sports_card is None):
                raise ValueError("Complete the sports card's exact printing details")
            if self.category == "FIGURES" and (product.product_type != "FIGURE" or product.figure_details is None):
                raise ValueError("Complete the figure's exact edition details")
            if self.language and product.language and self.language.casefold() != product.language.casefold():
                raise ValueError("The copy and reference must use the same language")
        if self.category == "FIGURES" and (self.grading_company or self.grade or self.certificate_number):
            raise ValueError("Figures do not use card or comic grading fields")
        if self.reference_key and (self.category != "SPORTS" or product is None or product.sports_card is None):
            raise ValueError("A checklist reference can only be linked to a new sports card")
        if self.category == "SPORTS" and self.grading_company and not self.certificate_number:
            raise ValueError("Enter the graded sports card's certificate number")
        self.copy_serial_number = self.copy_serial_number.strip() if self.copy_serial_number else None
        if self.copy_serial_number and len(self.notes) + len(self.copy_serial_number) + 16 > 2000:
            raise ValueError("Shorten the copy notes to include the serial number")
        return self


async def _add_collectible(payload, request, user, access, idempotency_key):
    if payload.catalogue_id is not None and payload.category in {"SPORTS", "FIGURES"}:
        system, kind = ("SPORTS_CARDS", "CARD") if payload.category == "SPORTS" else ("FIGURES", "FIGURE")
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as db:
            row = await db.fetchrow("""
                select p.product_type,p.language,cp.system_code,cp.identity_status,cp.attributes,
                       exists(select 1 from tcg.inventory_items i
                              where i.catalogue_id=p.id and i.owner_id=$2) as own_copy
                from tcg.catalogue_products p
                join tcg.catalogue_product_profiles cp on cp.catalogue_id=p.id
                where p.id=$1 and p.product_type=$3 and cp.system_code=$4
                """, payload.catalogue_id, access["owner_id"], kind, system)
        if row is None:
            raise HTTPException(404, "Matching collectible reference not found")
        attributes = row["attributes"]
        if isinstance(attributes, str):
            attributes = json.loads(attributes)
        if not isinstance(attributes, dict):
            attributes = {}
        if (row["identity_status"] == "NEEDS_REVIEW" and attributes.get("identity_source") == "SELLER_ENTERED"
                and not row["own_copy"] and access["access_role"] != "PLATFORM_ADMIN"):
            raise HTTPException(404, "Matching collectible reference not found")
        if payload.language and row["language"] and payload.language.casefold() != row["language"].casefold():
            raise HTTPException(422, "The copy and reference must use the same language")
        sports = attributes.get("sports_card") if isinstance(attributes.get("sports_card"), dict) else {}
        if system == "SPORTS_CARDS" and not sport_allowed(sports.get("sport")):
            raise HTTPException(422, SPORT_NOT_ALLOWED)

    values = payload.model_dump(exclude={"category", "copy_serial_number", "reference_key"})
    if payload.category in {"GRADED_CARD", "SEALED"}:
        marker = LABEL_NOTE if payload.category == "GRADED_CARD" else SEALED_NOTE
        values["notes"] = "\n".join(filter(None, (marker, payload.notes)))[:2000]
    if payload.copy_serial_number:
        # The serial belongs to one physical copy, never the shared edition key.
        values["notes"] = "\n".join(filter(None, (f"Serial number: {payload.copy_serial_number}", payload.notes)))
    intake = ManualInventoryCreate.model_validate(values)
    try:
        result = await create_inventory_intake(intake, request, user, idempotency_key)
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(409, "This certificate is already recorded. Check your collection or contact Drop Rate.") from exc
    catalogue_id = (result.get("catalogue") or {}).get("id") if isinstance(result, dict) else None
    if payload.reference_key and catalogue_id and payload.new_catalogue is not None:
        from .football_checklist_api import after_seller_add
        await after_seller_add(request.app.state.db_pool, user.user_id, request.state.request_id,
                               catalogue_id=catalogue_id, reference_key=payload.reference_key,
                               sports_card=payload.new_catalogue.sports_card.model_dump())
    return result


@router.post("/api/v1/owner/collectibles/intake", status_code=201)
async def add_owner_collectible(
    payload: CollectibleIntakeRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_owner_portal_request)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
):
    return await _add_collectible(payload, request, user, access, idempotency_key)


@router.post("/api/v1/inventory/collectibles/intake", status_code=201)
async def add_founder_collectible(
    payload: CollectibleIntakeRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_platform_admin_request)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
):
    return await _add_collectible(payload, request, user, access, idempotency_key)
