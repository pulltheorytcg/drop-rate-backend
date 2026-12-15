"""Founder report: what the English-name rule (listing_names, 15 Dec 2026) would change. Read only.

Shopify's live titles are not stored in our database and this report never calls Shopify. For every
PUBLISHED, non-test listing it compares the text today's builders make from the catalogue row (the
text the Plan 30 listing re-sync wrote) with the text the English-name rule makes, so the owner sees
how many live listings a deliberate re-sync would rewrite before one is run. It also counts the
catalogue rows with held stock whose card name, set name or number reads differently under the rule.

GET /api/v1/founder/shopify/listing-names/report
"""
from __future__ import annotations

import json
from collections import Counter
from typing import Annotated, Any, Mapping
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.encoders import jsonable_encoder

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .listing_names import LIBRARY_COLUMN, english_names, legacy
from .shopify_completeness import product_description_html, product_handle, product_tags, product_title, seo_description, seo_title
from .shopify_seo_resync import CANDIDATES_SQL

FIRST = 50
HELD_ROWS_SQL = """select p.id, p.product_type, p.game, p.name, p.set_name, p.card_number, p.language,
  """ + LIBRARY_COLUMN + """
from tcg.catalogue_products p
where p.product_type = 'CARD'
  and exists(select 1 from tcg.inventory_items i where i.catalogue_id = p.id
             and i.status in ('APPROVED','DRAFT','INSPECTION'))
order by p.id"""
FIELDS = {"title": product_title, "handle": product_handle, "descriptionHtml": product_description_html,
          "tags": product_tags, "seoTitle": seo_title, "seoDescription": seo_description}


def _item(value: object) -> dict[str, Any]:
    parsed = json.loads(value) if isinstance(value, (str, bytes)) else value
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def compare_listing(item: Mapping[str, Any]) -> dict[str, Any]:
    """Today's text and the rule's text for one listed copy, and which fields differ."""
    old, new = legacy(item), dict(item)
    changed = [field for field, build in FIELDS.items() if build(old) != build(new)]
    return {"title_now": product_title(old), "title_under_rule": product_title(new), "changed": changed}


def summarise_listings(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    differing, fields = [], Counter()
    for row in rows:
        item = _item(row["item"])
        result = compare_listing(item)
        if result["changed"]:
            fields.update(result["changed"])
            differing.append({"inventory_code": item.get("inventory_code"),
                              "shopify_product_gid": row.get("shopify_product_gid"), **result,
                              "basis": {k: v for k, v in english_names(item).items() if k.endswith("_basis")}})
    return {"published_listings": len(rows), "would_change": len(differing), "by_field": dict(fields),
            "first": differing[:FIRST]}


def summarise_rows(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    changed, bases, kept = 0, Counter(), 0
    examples = []
    for row in rows:
        names = english_names(dict(row))
        differs = (names["name"], names["set_name"], names["card_number"]) != (
            " ".join(str(row.get("name") or "").split()), " ".join(str(row.get("set_name") or "").split()),
            " ".join(str(row.get("card_number") or "").split()))
        if "KEPT_NO_EXACT_ENGLISH" in (names["name_basis"], names["set_basis"]):
            kept += 1
        if differs:
            changed += 1
            bases.update(f'{k}:{v}' for k, v in names.items() if k.endswith("_basis") and v != "CATALOGUE_ROW")
            if len(examples) < FIRST:
                examples.append({"catalogue_id": str(row["id"]), "now": [row.get("name"), row.get("set_name"),
                                 row.get("card_number")], "under_rule": [names["name"], names["set_name"],
                                 names["card_number"]]})
    return {"catalogue_rows_with_stock": len(rows), "would_read_differently": changed,
            "japanese_text_kept_no_exact_english": kept, "by_basis": dict(bases), "first": examples}


router = APIRouter(prefix="/api/v1/founder/shopify/listing-names", tags=["shopify"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/report")
async def listing_names_report(request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Blast radius of the English-name rule. Writes nothing; calls no shop."""
    request_id = getattr(request.state, "request_id", None) or f"listing-names:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        listings = [dict(r) for r in await connection.fetch(CANDIDATES_SQL)]
        rows = [dict(r) for r in await connection.fetch(HELD_ROWS_SQL)]
    return jsonable_encoder({"mode": "REPORT", "listings": summarise_listings(listings),
                             "catalogue_rows": summarise_rows(rows),
                             "note": "Shopify's live titles are not stored here and Shopify was not called: "
                                     "'title_now' is what today's builders make (what the Plan 30 re-sync "
                                     "wrote). Nothing changes until a listing is relisted or re-synced."})
