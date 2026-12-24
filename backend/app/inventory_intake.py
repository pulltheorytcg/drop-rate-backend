from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from typing import Annotated, Any
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder

from . import comic_scope
from .ownership import current_owner as _owner
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .schemas import ManualCatalogueCreate, ManualInventoryCreate
from .physical_state import validate_physical_state
from .access_control import current_access_context, require_platform_admin_request
from .allowed_sports import NOT_ALLOWED as SPORT_NOT_ALLOWED, sport_allowed
from .owner_portal_api import OwnerGradedCertificateIntakeRequest, owner_graded_certificate_intake


router = APIRouter(prefix="/api/v1")


@router.post("/inventory/graded-intake", status_code=201)
async def founder_graded_intake(
    payload: OwnerGradedCertificateIntakeRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    access: Annotated[dict, Depends(require_platform_admin_request)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
) -> dict:
    """Use the same certificate checks and owner-bound Draft intake for founders."""
    return await owner_graded_certificate_intake(payload, request, user, access, idempotency_key)


def _catalogue_search_terms(query: str) -> list[str]:
    """Split a human catalogue query into literal terms.

    Every term must match at least one searchable catalogue field. This makes
    searches such as "Absol 063/094" work without turning spaces into an
    accidental exact-phrase requirement.
    """

    return [term for term in query.split() if term]



def _manual_identity_key(product: ManualCatalogueCreate) -> str:
    payload = {
        "product_type": product.product_type,
        "game": product.game.casefold(),
        "name": product.name.casefold(),
        "set_name": product.set_name.casefold(),
        "card_number": (product.card_number or "").casefold(),
        "variant": product.variant.casefold(),
        "rarity": product.rarity.casefold(),
        "language": (product.language or "").casefold(),
    }
    if product.comic_printing is not None:
        payload["comic_printing"] = product.comic_printing.identity()
    if product.sports_card is not None:
        payload["sports_card"] = product.sports_card.identity()
    if product.figure_details is not None:
        payload["figure_details"] = product.figure_details.identity()
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"manual:v1:{digest}"


def _manual_intake_payload_hash(payload: ManualInventoryCreate) -> str:
    canonical = payload.model_dump(mode="json")
    # Preserve earlier receipt hashes when new optional identity models are added.
    if canonical.get("new_catalogue"):
        for field in ("comic_printing", "sports_card", "figure_details"):
            if canonical["new_catalogue"].get(field) is None:
                canonical["new_catalogue"].pop(field, None)
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


async def _existing_receipt(
    connection: asyncpg.Connection,
    owner_id: UUID,
    request_key: UUID,
) -> asyncpg.Record | None:
    return await connection.fetchrow(
        """
        select payload_hash, response
        from tcg.request_receipts
        where owner_id = $1 and request_key = $2
        """,
        owner_id,
        request_key,
    )


def _receipt_response(receipt: Any, payload_hash: str) -> dict:
    if receipt["payload_hash"] != payload_hash:
        raise HTTPException(
            status_code=409,
            detail="Idempotency-Key was already used with a different inventory intake payload",
        )

    stored = receipt["response"]
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Stored intake receipt JSON is invalid") from exc
    if not isinstance(stored, dict):
        raise RuntimeError("Stored intake receipt has an invalid response shape")

    replay = dict(stored)
    replay["replayed"] = True
    return replay


async def _find_exact_catalogue(
    connection: asyncpg.Connection,
    product: ManualCatalogueCreate,
) -> asyncpg.Record | None:
    if product.comic_printing is not None:
        return await connection.fetchrow(
            "select * from tcg.catalogue_products where identity_key=$1 and product_type='COMIC'",
            _manual_identity_key(product),
        )
    if product.sports_card is not None or product.figure_details is not None:
        # Display fields alone cannot distinguish a parallel, team, figure
        # franchise, scale or edition. Match the entire structured identity.
        return await connection.fetchrow(
            "select * from tcg.catalogue_products where identity_key=$1 and product_type=$2",
            _manual_identity_key(product), product.product_type,
        )
    rows = await connection.fetch(
        """
        select *
        from tcg.catalogue_products
        where product_type = $1
          and lower(btrim(game)) = lower(btrim($2))
          and lower(btrim(name)) = lower(btrim($3))
          and lower(btrim(set_name)) = lower(btrim($4))
          and lower(btrim(coalesce(card_number, ''))) = lower(btrim(coalesce($5, '')))
          and lower(btrim(variant)) = lower(btrim($6))
          and lower(btrim(rarity)) = lower(btrim($7))
          and lower(btrim(coalesce(language, ''))) = lower(btrim(coalesce($8, '')))
        order by created_at, id
        limit 2
        """,
        product.product_type,
        product.game,
        product.name,
        product.set_name,
        product.card_number,
        product.variant,
        product.rarity,
        product.language,
    )
    if len(rows) > 1:
        raise HTTPException(
            status_code=409,
            detail="Multiple catalogue products match this identity. Review catalogue data before adding inventory.",
        )
    return rows[0] if rows else None


async def _existing_intake(
    connection: asyncpg.Connection,
    owner_id: UUID,
    request_key: UUID,
) -> asyncpg.Record | None:
    return await connection.fetchrow(
        """
        select
            i.*,
            p.product_type as catalogue_product_type,
            p.game as catalogue_game,
            p.name as catalogue_name,
            p.set_name as catalogue_set_name,
            p.card_number as catalogue_card_number,
            p.variant as catalogue_variant,
            p.rarity as catalogue_rarity,
            p.language as catalogue_language
        from tcg.inventory_items i
        join tcg.catalogue_products p on p.id = i.catalogue_id
        where i.owner_id = $1 and i.intake_request_key = $2
        """,
        owner_id,
        request_key,
    )


def _existing_response(row: asyncpg.Record) -> dict:
    catalogue = {
        "id": row["catalogue_id"],
        "product_type": row["catalogue_product_type"],
        "game": row["catalogue_game"],
        "name": row["catalogue_name"],
        "set_name": row["catalogue_set_name"],
        "card_number": row["catalogue_card_number"],
        "variant": row["catalogue_variant"],
        "rarity": row["catalogue_rarity"],
        "language": row["catalogue_language"],
    }
    inventory = {
        key: row[key]
        for key in (
            "id",
            "inventory_code",
            "catalogue_id",
            "owner_id",
            "acquisition_cost_minor",
            "acquisition_date",
            "currency",
            "condition",
            "seal_status",
            "grading_company",
            "grade",
            "certificate_number",
            "language",
            "location",
            "storage_location_id",
            "store_price_minor",
            "identity_confirmed",
            "status",
            "notes",
            "version",
            "created_at",
            "updated_at",
            "intake_request_key",
        )
    }
    return {
        "inventory": inventory,
        "catalogue": catalogue,
        "catalogue_created": False,
        "catalogue_reused": False,
        "replayed": True,
    }


def _validate_physical_state(product_type: str, payload: ManualInventoryCreate) -> None:
    try:
        validate_physical_state(
            product_type=product_type,
            condition=payload.condition,
            seal_status=payload.seal_status,
            grading_company=payload.grading_company,
            grade=payload.grade,
            certificate_number=payload.certificate_number,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/catalogue/search")
async def search_catalogue(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    q: str = Query(min_length=2, max_length=200),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict:
    query = q.strip()
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="Search needs at least 2 characters")

    async with user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    ) as connection:
        await _owner(connection)
        terms = _catalogue_search_terms(query)
        # English names find Japanese cards too (19 Dec 2026; english_display, switch off by default).
        from . import english_display
        english_ids, english_exact = await english_display.catalogue_search_ids(connection, query)
        # Comics outside Marvel and DC (comic_scope, default off). Founders still find them.
        comics_clause, comics_params = "", []
        if comic_scope.enabled():
            access = await current_access_context(connection)
            if access["access_role"] != "PLATFORM_ADMIN":
                comics_clause, comics_params = " and " + comic_scope.search_clause(7), [access["owner_id"]]
        rows = await connection.fetch(
            """
            select
                id, product_type, game, name, set_name, card_number,
                variant, rarity, language
            from tcg.catalogue_products p
            where (
                not exists(select 1 from tcg.catalogue_product_profiles cp
                    where cp.catalogue_id=p.id and cp.system_code in ('SPORTS_CARDS','FIGURES')
                      and cp.identity_status='NEEDS_REVIEW'
                      and cp.attributes->>'identity_source'='SELLER_ENTERED')
                or exists(select 1 from tcg.inventory_items own where own.catalogue_id=p.id)
            ) and (p.id = any($5::uuid[]) or not exists (
                select 1
                from unnest($1::text[]) as search(term)
                where not (
                    strpos(lower(p.name), lower(search.term)) > 0
                    or strpos(lower(p.set_name), lower(search.term)) > 0
                    or strpos(lower(coalesce(p.card_number, '')), lower(search.term)) > 0
                    or strpos(lower(p.game), lower(search.term)) > 0
                    or strpos(lower(coalesce(p.variant, '')), lower(search.term)) > 0
                    or strpos(lower(coalesce(p.rarity, '')), lower(search.term)) > 0
                    or strpos(lower(coalesce(p.language, '')), lower(search.term)) > 0
                )
            ))""" + comics_clause + """
            order by
                case
                    when lower(coalesce(p.card_number, '')) = any($2::text[]) then 0
                    else 1
                end,
                case when lower(p.name) = lower($3) or p.id = any($6::uuid[]) then 0 else 1 end,
                p.name, p.set_name, p.card_number nulls last, p.variant
            limit $4
            """,
            terms,
            [term.casefold() for term in terms],
            query,
            limit,
            english_ids,
            english_exact,
            *comics_params,
        )
        rows = await english_display.overlay(connection, [dict(row) for row in rows], catalogue_field="id")
        return jsonable_encoder({"items": [dict(row) for row in rows]})


@router.post("/inventory/intake", status_code=201)
async def create_inventory_intake(
    payload: ManualInventoryCreate,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
) -> dict:
    return await _create_inventory_intake(payload, request, user, idempotency_key)


async def _create_inventory_intake(
    payload: ManualInventoryCreate,
    request: Request,
    user: AuthenticatedUser,
    idempotency_key: str,
    *,
    connection: asyncpg.Connection | None = None,
) -> dict:
    """Use the same receipt engine inside a caller's authenticated transaction.

    Book intake also records an owner-bound reference choice. Both writes must
    commit together so a rejected reference cannot hide an already-saved copy.
    Public callers continue to acquire their own authenticated connection.
    """
    try:
        request_key = UUID(idempotency_key.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be a UUID") from exc

    payload_hash = _manual_intake_payload_hash(payload)

    connection_scope = nullcontext(connection) if connection is not None else user_connection(
        request.app.state.db_pool,
        user.user_id,
        request.state.request_id,
    )
    async with connection_scope as connection:
        owner = await _owner(connection)

        receipt = await _existing_receipt(connection, owner["id"], request_key)
        if receipt is not None:
            return jsonable_encoder(_receipt_response(receipt, payload_hash))

        # There are no legacy manual intakes in production at rollout time. If an
        # inventory row ever exists without its matching receipt, fail closed: we
        # cannot prove that a reused key represents the same original request.
        existing = await _existing_intake(connection, owner["id"], request_key)
        if existing is not None:
            # READ COMMITTED can observe the other request's atomic commit
            # between the receipt lookup and this inventory lookup. Re-read
            # its receipt before treating the row as an unverifiable legacy key.
            receipt = await _existing_receipt(connection, owner["id"], request_key)
            if receipt is not None:
                return jsonable_encoder(_receipt_response(receipt, payload_hash))
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key already exists without a verifiable intake receipt",
            )

        catalogue_created = False
        catalogue_reused = False

        if payload.catalogue_id is not None:
            catalogue = await connection.fetchrow(
                "select * from tcg.catalogue_products where id = $1",
                payload.catalogue_id,
            )
            if catalogue is None:
                raise HTTPException(status_code=404, detail="Catalogue product not found")
        else:
            assert payload.new_catalogue is not None
            if payload.new_catalogue.sports_card is not None and not sport_allowed(payload.new_catalogue.sports_card.sport):
                raise HTTPException(status_code=422, detail=SPORT_NOT_ALLOWED)
            if payload.new_catalogue.product_type == "COMIC" and payload.new_catalogue.comic_printing is None:
                raise HTTPException(422, "Comic printing details are required when adding a book")
            catalogue = await _find_exact_catalogue(connection, payload.new_catalogue)
            if catalogue is not None:
                catalogue_reused = True
            else:
                catalogue = await connection.fetchrow(
                    """
                    insert into tcg.catalogue_products(
                        identity_key, product_type, game, name, set_name,
                        card_number, variant, rarity, language
                    ) values ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    on conflict (identity_key) do nothing
                    returning *
                    """,
                    _manual_identity_key(payload.new_catalogue),
                    payload.new_catalogue.product_type,
                    payload.new_catalogue.game,
                    payload.new_catalogue.name,
                    payload.new_catalogue.set_name,
                    payload.new_catalogue.card_number,
                    payload.new_catalogue.variant,
                    payload.new_catalogue.rarity,
                    payload.new_catalogue.language,
                )
                if catalogue is None:
                    catalogue = await _find_exact_catalogue(connection, payload.new_catalogue)
                    if catalogue is None:
                        raise HTTPException(
                            status_code=409,
                            detail="Catalogue identity was created concurrently. Search the catalogue and retry.",
                        )
                    catalogue_reused = True
                else:
                    catalogue_created = True

            if catalogue_created and (payload.new_catalogue.sports_card is not None or payload.new_catalogue.figure_details is not None):
                product = payload.new_catalogue
                identity = product.sports_card or product.figure_details
                field = "sports_card" if product.sports_card is not None else "figure_details"
                attributes = json.dumps({field: identity.model_dump(mode="json"),
                                         "identity_source": "SELLER_ENTERED",
                                         "submitted_by_user_id": str(user.user_id)})
                await connection.execute("""
                    insert into tcg.catalogue_product_profiles
                      (catalogue_id,system_code,collectible_type,identity_status,attributes)
                    values ($1,$2,$3,'NEEDS_REVIEW',$4::jsonb)
                    """, catalogue["id"], identity.system_code, product.product_type, attributes)

            if catalogue_created and payload.new_catalogue.comic_printing is not None:
                book = payload.new_catalogue.comic_printing
                attributes = json.dumps({"publisher": book.publisher, "book_format": book.book_format,
                                         "identity_source": "SELLER_ENTERED",
                                         "submitted_by_user_id": str(user.user_id)})
                await connection.execute("""
                    insert into tcg.catalogue_product_profiles
                      (catalogue_id,system_code,collectible_type,identity_status,attributes)
                    values ($1,$2,'COMIC','NEEDS_REVIEW',$3::jsonb)
                    """, catalogue["id"], book.system_code, attributes)
                await connection.execute("""
                    insert into tcg.comic_printing_details
                      (catalogue_id,system_code,series_title,volume_identifier,issue_number,
                       printing_number,release_year,cover_code,cover_artist,barcode_gtin,identity_status,attributes)
                    values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'NEEDS_REVIEW',$11::jsonb)
                    """, catalogue["id"], book.system_code, book.series_title, book.volume_identifier,
                    book.issue_number, book.printing_number, book.release_year, book.cover_code,
                    book.cover_artist, book.barcode_gtin, attributes)

        _validate_physical_state(catalogue["product_type"], payload)

        if payload.storage_location_id is not None:
            location = await connection.fetchrow(
                """
                select id, code, active
                from tcg.storage_locations
                where id = $1 and owner_id = $2
                """,
                payload.storage_location_id,
                owner["id"],
            )
            if location is None:
                raise HTTPException(status_code=404, detail="Storage location not found")
            if not location["active"]:
                raise HTTPException(status_code=422, detail="Cannot assign inventory to an inactive location")

        inventory_id = uuid4()
        inventory_code = f"INV-{inventory_id.hex.upper()}"
        physical_language = payload.language or catalogue["language"]

        inventory = await connection.fetchrow(
            """
            insert into tcg.inventory_items(
                id, inventory_code, catalogue_id, owner_id,
                acquisition_cost_minor, acquisition_date, currency,
                condition, seal_status, grading_company, grade,
                certificate_number, language, storage_location_id,
                store_price_minor, identity_confirmed, status, notes,
                intake_request_key, sale_intent
            ) values (
                $1, $2, $3, $4,
                $5, $6, 'GBP',
                $7, $8, $9, $10,
                $11, $12, $13,
                $14, $15, 'DRAFT', $16,
                $17, 'PERSONAL_COLLECTION'
            )
            on conflict (intake_request_key) do nothing
            returning *
            """,
            inventory_id,
            inventory_code,
            catalogue["id"],
            owner["id"],
            payload.acquisition_cost_minor,
            payload.acquisition_date,
            payload.condition,
            payload.seal_status,
            payload.grading_company,
            payload.grade,
            payload.certificate_number,
            physical_language,
            payload.storage_location_id,
            payload.store_price_minor,
            payload.identity_confirmed,
            payload.notes,
            request_key,
        )

        if inventory is None:
            receipt = await _existing_receipt(connection, owner["id"], request_key)
            if receipt is not None:
                return jsonable_encoder(_receipt_response(receipt, payload_hash))
            raise HTTPException(
                status_code=409,
                detail="Inventory intake conflicted without a verifiable receipt; retry with a new Idempotency-Key",
            )

        response = jsonable_encoder(
            {
                "inventory": dict(inventory),
                "catalogue": dict(catalogue),
                "catalogue_created": catalogue_created,
                "catalogue_reused": catalogue_reused,
                "replayed": False,
            }
        )

        receipt_insert = await connection.fetchrow(
            """
            insert into tcg.request_receipts(owner_id, request_key, payload_hash, response)
            values ($1, $2, $3, $4::jsonb)
            on conflict (owner_id, request_key) do nothing
            returning id
            """,
            owner["id"],
            request_key,
            payload_hash,
            json.dumps(response),
        )
        if receipt_insert is None:
            receipt = await _existing_receipt(connection, owner["id"], request_key)
            if receipt is None:
                raise HTTPException(status_code=409, detail="Inventory intake receipt conflicted; retry")
            return jsonable_encoder(_receipt_response(receipt, payload_hash))

        return response
