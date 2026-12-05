"""Make each existing PSA/ACE slab's grader photo its listing picture (owner decision, 5 Dec 2026).

Dry run (default, changes nothing anywhere): looks every active PSA/ACE slab up on its grader's
official record and reports, per slab, whether the record matches the card (number and name), what
images it gives and which grader-photo rows already exist.
    PYTHONPATH=backend python backend/scripts/backfill_slab_grader_photos.py --actor-user-id <founder uuid>

Apply (only after the lead has read the dry-run counts):
    PYTHONPATH=backend python backend/scripts/backfill_slab_grader_photos.py --actor-user-id <founder uuid> --apply

Apply saves or promotes the grader photos of matching slabs only (tcg.save_slab_grader_photo), copies
each to our object store and makes its Shopify file from that copy. It publishes nothing: the normal
listing sync picks the new pictures up. A slab whose record does not match, or cannot be read (PSA
without its API token), is left exactly as it is.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from typing import Any
from uuid import UUID, uuid4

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


def outcome(record: Any, agrees: bool, tried: list[str], grader: str, psa_configured: bool) -> str:
    if grader == "PSA" and not psa_configured:
        return "NOT_CHECKED_NO_PSA_TOKEN"
    if record is None:
        return "NO_RECORD"
    if not agrees:
        return "RECORD_IS_ANOTHER_CARD"
    if not getattr(record, "front_image_url", None):
        return "MATCH_NO_IMAGE"
    return "MATCH"


async def run(actor: UUID, *, apply: bool) -> dict[str, Any]:
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.grading_certificates import lookup_certificate_by_number  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    from app.slab_official_photo import photo_rows, prepare_listing_photo, save_grader_photos  # noqa: PLC0415

    settings = get_settings()
    psa_configured = bool(settings.psa_public_api_token)
    pool = await create_pool(settings, min_size=1, max_size=2, application_name="backfill_slab_grader_photos",
                             context="script")
    request_id = f"backfill-slab-grader-photos-{uuid4()}"
    slabs: list[dict[str, Any]] = []
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=not apply) as connection:
            await require_platform_admin(connection)
            rows = [dict(row) for row in await connection.fetch(SLABS_SQL)]
        for row in rows:
            record, agrees, tried = (None, False, [])
            if row["grader"] == "ACE" or psa_configured:
                try:
                    record, agrees, tried = await lookup_certificate_by_number(
                        row["certificate"], card_number=str(row["card_number"] or ""),
                        card_name=str(row["name"] or ""), grader=row["grader"], settings=settings)
                except ValueError:
                    record, agrees = None, False
            result = outcome(record, agrees, tried, row["grader"], psa_configured)
            images = photo_rows(record, card_name=str(row["name"] or ""), card_number=str(row["card_number"] or ""),
                                grade=str(row["grade"] or "")) if result == "MATCH" else []
            entry = {"inventory_code": row["inventory_code"], "grader": row["grader"], "certificate": row["certificate"],
                     "status": row["status"], "outcome": result, "images": [image["side"] for image in images],
                     "existing_grader_rows": int(row["grader_rows"]), "already_listing_rows": int(row["listing_rows"])}
            if apply and images:
                async with user_connection(pool, actor, request_id) as connection:
                    await require_platform_admin(connection)
                    media_ids = await save_grader_photos(
                        connection, inventory_id=row["id"], record=record, card_name=str(row["name"] or ""),
                        card_number=str(row["card_number"] or ""), grade=str(row["grade"] or ""))
                entry["saved"] = len(media_ids)
                entry["prepared"] = [
                    (await prepare_listing_photo(pool, media_id=media_id, actor_user_id=actor,
                                                 request_id=request_id))["state"]
                    for media_id in media_ids]
            slabs.append(entry)
    finally:
        await pool.close()
    counts = Counter(entry["outcome"] for entry in slabs)
    return {"mode": "APPLY" if apply else "DRY_RUN", "slabs": len(slabs), "outcomes": dict(counts),
            "would_save_or_promote": sum(len(entry["images"]) for entry in slabs),
            "psa_token_configured": psa_configured, "published_to_channels": 0, "items": slabs}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--actor-user-id", required=True, help="Founder user id (a platform admin)")
    parser.add_argument("--apply", action="store_true", help="Save the photos (default: dry run)")
    args = parser.parse_args(argv)
    try:
        actor = UUID(args.actor_user_id)
    except ValueError:
        raise SystemExit("--actor-user-id must be a UUID") from None
    print(json.dumps(asyncio.run(run(actor, apply=args.apply)), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
