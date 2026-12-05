"""Make each existing PSA/ACE slab's grader photo its listing picture (owner decision, 5 Dec 2026).

Run on Railway, where the PSA token lives (lead, 5 Dec 2026: tokens never leave Railway):
    POST /api/v1/founder/slab-grader-photos/backfill            dry run (changes nothing)
    POST /api/v1/founder/slab-grader-photos/backfill?apply=true save/promote and copy matching slabs
Founder (platform admin) only; the signed-in founder is the actor. Each slab is looked up on its
grader's official record; the result per slab (MATCH / RECORD_IS_ANOTHER_CARD / NO_RECORD /
NOT_CHECKED_NO_PSA_TOKEN / MATCH_NO_IMAGE) is returned and logged with the certificate and card name
only, never a token or image bytes. Apply saves or promotes the grader photos of MATCH slabs only
(tcg.save_slab_grader_photo), copies each to our object store and makes its Shopify file from that copy.
It publishes nothing: the normal listing sync picks the new pictures up.
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user

log = logging.getLogger(__name__)

SLABS_SQL = """
select i.id, i.inventory_code, upper(btrim(i.grading_company)) as grader,
       regexp_replace(btrim(i.certificate_number), '[[:space:]-]+', '', 'g') as certificate,
       i.grade, i.status, p.name, p.card_number,
       (select count(*) from tcg.media_assets m
         where m.inventory_id = i.id and m.scope = 'INVENTORY_ITEM' and m.source_type = 'OFFICIAL_PROVIDER'
           and m.capture_context = 'GRADED_SLAB' and m.revoked_at is null) as grader_rows,
       (select count(*) from tcg.media_assets m
         where m.inventory_id = i.id and m.scope = 'INVENTORY_ITEM' and m.source_type = 'OFFICIAL_PROVIDER'
           and m.capture_context = 'GRADED_SLAB' and m.revoked_at is null
           and m.rights_tier = 'STOREFRONT_ALLOWED') as listing_rows
from tcg.inventory_items i
join tcg.catalogue_products p on p.id = i.catalogue_id
where upper(btrim(i.grading_company)) in ('PSA', 'ACE')
  and p.product_type = 'CARD'
  and i.status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')
  and length(regexp_replace(btrim(coalesce(i.certificate_number, '')), '[[:space:]-]+', '', 'g')) >= 6
order by i.created_at, i.id
"""


def outcome(record: Any, agrees: bool, tried: list[str], grader: str, psa_configured: bool,
            failures: list[str] | None = None) -> str:
    if grader == "PSA" and not psa_configured:
        return "NOT_CHECKED_NO_PSA_TOKEN"
    # A refused token, PSA's daily limit or an invalid request is its own outcome, never "no record".
    if failures:
        return failures[0]
    if record is None:
        return "NO_RECORD"
    if not agrees:
        return "RECORD_IS_ANOTHER_CARD"
    if not getattr(record, "front_image_url", None):
        return "MATCH_NO_IMAGE"
    return "MATCH"


async def run_backfill(pool: Any, actor: UUID, *, apply: bool, settings: Any = None) -> dict[str, Any]:
    """Dry run (default) or apply; the per-slab result is logged with certificate and card name only."""
    from .access_control import require_platform_admin  # noqa: PLC0415
    from .db import user_connection  # noqa: PLC0415
    from .grading_certificates import lookup_certificate_by_number  # noqa: PLC0415
    from .settings import get_settings  # noqa: PLC0415
    from .slab_official_photo import photo_rows, prepare_listing_photo, save_grader_photos  # noqa: PLC0415

    settings = settings or get_settings()
    psa_configured = bool(settings.psa_public_api_token)
    request_id = f"backfill-slab-grader-photos-{uuid4()}"
    slabs: list[dict[str, Any]] = []
    async with user_connection(pool, actor, request_id, readonly_snapshot=not apply) as connection:
        await require_platform_admin(connection)
        rows = [dict(row) for row in await connection.fetch(SLABS_SQL)]
    for row in rows:
        record, agrees, tried, failures = (None, False, [], [])
        if row["grader"] == "ACE" or psa_configured:
            try:
                record, agrees, tried = await lookup_certificate_by_number(
                    row["certificate"], card_number=str(row["card_number"] or ""),
                    card_name=str(row["name"] or ""), grader=row["grader"], settings=settings, failures=failures)
            except ValueError:
                record, agrees = None, False
        result = outcome(record, agrees, tried, row["grader"], psa_configured, failures)
        images = photo_rows(record, card_name=str(row["name"] or ""), card_number=str(row["card_number"] or ""),
                            grade=str(row["grade"] or "")) if result == "MATCH" else []
        entry = {"inventory_code": row["inventory_code"], "grader": row["grader"], "certificate": row["certificate"],
                 "status": row["status"], "outcome": result, "images": [image["side"] for image in images],
                 "existing_grader_rows": int(row["grader_rows"]), "already_listing_rows": int(row["listing_rows"])}
        if apply and images:
            async with user_connection(pool, actor, request_id) as connection:
                await require_platform_admin(connection)
                errors: list[str] = []
                media_ids = await save_grader_photos(
                    connection, inventory_id=row["id"], record=record, card_name=str(row["name"] or ""),
                    card_number=str(row["card_number"] or ""), grade=str(row["grade"] or ""), errors=errors)
            entry["saved"] = len(media_ids)
            entry["errors"] = errors
            entry["prepared"] = [
                (await prepare_listing_photo(pool, media_id=media_id, actor_user_id=actor,
                                             request_id=request_id))["state"]
                for media_id in media_ids]
        log.warning("SLAB_GRADER_BACKFILL mode=%s grader=%s cert=%s card=%r outcome=%s images=%s existing=%s%s",
                 "APPLY" if apply else "DRY_RUN", entry["grader"], entry["certificate"], str(row["name"] or ""),
                 entry["outcome"], ",".join(entry["images"]) or "-", entry["existing_grader_rows"],
                 f" saved={entry['saved']} prepared={','.join(entry['prepared'])} errors={' | '.join(entry['errors']) or '-'}"
                 if "saved" in entry else "")
        entry["card_name"] = str(row["name"] or "")
        slabs.append(entry)
    counts = Counter(entry["outcome"] for entry in slabs)
    return {"mode": "APPLY" if apply else "DRY_RUN", "slabs": len(slabs), "outcomes": dict(counts),
            "would_save_or_promote": sum(len(entry["images"]) for entry in slabs),
            "psa_token_configured": psa_configured, "published_to_channels": 0, "items": slabs}


router = APIRouter(tags=["media"])


@router.post("/api/v1/founder/slab-grader-photos/backfill", dependencies=[Depends(require_platform_admin_request)])
async def slab_grader_photo_backfill(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                                     apply: bool = Query(default=False)) -> dict[str, Any]:
    return await run_backfill(request.app.state.db_pool, user.user_id, apply=apply)
