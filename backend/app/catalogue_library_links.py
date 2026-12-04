"""Link legacy catalogue cards to exactly one card-library printing (founder tool).

Video review 4 Dec 2026, item B: the scanner picked catalogue rows that show
"Value unavailable" while the same card number carried a current Cardmarket
guide in the card library. Cause: 524 of the 576 catalogue cards (all stock,
imported in September) have no VERIFIED link to a library printing, so the
catalogue pricing can only use their old eBay snapshot.

This module proposes one link per legacy row, using the identity rules the
display prices already trust (``inventory_catalogue_reference.
reference_candidates``: same game, card number, name, release, rarity; One
Piece base printing only, so a "(Parallel)" row never takes the base printing).
It never "prefers the priced row": a price is reported, never used to choose.

* A row with no language is never linked: it is listed for a person, with the
  languages in which it would match.
* Two legacy rows that resolve to the same printing are duplicates of one
  printing: both are listed, neither is linked.
* A printing already linked to another catalogue row is not linked again.
* Nothing is deleted or changed except new link rows on apply.

Founder routes (platform admin): ``GET .../report`` (dry run, per game:
exactly one / several / none / language unknown / blocked / duplicates, and how
many of the linkable would gain a current value) and ``POST .../apply``
(confirm word, named catalogue ids, at most 50; inserts VERIFIED
DETERMINISTIC_EXACT links only for rows still proposed).
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Mapping
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .inventory_catalogue_reference import (
    CACHE_SQL, PRODUCTS_SQL, catalogue_guide, catalogue_number_key, catalogue_system, reference_candidates,
)
from .language import clean_language

logger = logging.getLogger(__name__)

CONFIRMATION = "LINK_LIBRARY_PRINTINGS"
MAX_APPLY = 50
RULE = "LEGACY_LIBRARY_LINK_20261204"

UNLINKED_SQL = """select p.id from tcg.catalogue_products p
where p.product_type='CARD'
  and not exists(select 1 from tcg.provider_catalogue_mappings m
                 where m.catalogue_id=p.id and m.match_status='VERIFIED')
order by p.id"""
LINKED_PRINTINGS_SQL = """select source_provider,provider_id,provider_language,catalogue_id
from tcg.provider_catalogue_mappings
where provider_entity_type='CARD_PRINTING' and provider_variant_key='' and match_status<>'RETIRED'"""
CURRENT_VALUE_SQL = """select distinct s.catalogue_id from tcg.catalogue_market_snapshots s
where s.catalogue_id=any($1::uuid[]) and s.grading_company is null and s.grade is null
  and s.market_value_minor>0 and s.evidence_checked_at>=now()-interval '7 days'"""
INSERT_SQL = """insert into tcg.provider_catalogue_mappings(
    catalogue_id,system_code,source_provider,provider_entity_type,provider_id,provider_variant_key,
    provider_language,source_reference,match_status,verification_basis,confidence,verified_by_user_id,
    verified_at,metadata)
values($1,$2,$3,'CARD_PRINTING',$4,'',$5,$6,'VERIFIED','DETERMINISTIC_EXACT',1,$7,clock_timestamp(),$8::jsonb)
on conflict (source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language) do nothing
returning id"""


def _key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(row["provider"]), str(row["provider_id"]), str(row["language"]))


def plan_links(products: list[Mapping[str, Any]], references: Mapping[str, list[Mapping[str, Any]]],
               linked: Mapping[tuple[str, str, str], str], *, now: datetime) -> list[dict[str, Any]]:
    """One proposal per legacy catalogue row. Pure: decides nothing from price."""
    proposals = []
    for product in products:
        pid = str(product["id"])
        refs = references.get(pid, [])
        entry: dict[str, Any] = {"catalogue_id": pid, "game": product.get("game"), "name": product.get("name"),
                                 "set_name": product.get("set_name"), "card_number": product.get("card_number"),
                                 "language": product.get("language"), "target": None, "gains_current_value": False}
        language = clean_language(product.get("language"))
        if product.get("blocked"):
            entry["status"] = "BLOCKED_BY_REVIEW_MAPPING"
        elif not catalogue_system(product):
            entry["status"] = "GAME_NOT_SUPPORTED"
        elif not language:
            by_language = {lang: len({_key(r) for r in reference_candidates(product, refs, lang)})
                           for lang in sorted({str(r["language"]) for r in refs})}
            entry["status"] = "LANGUAGE_UNKNOWN"
            entry["matches_by_language"] = {lang: n for lang, n in by_language.items() if n}
        else:
            matches = {_key(r): r for r in reference_candidates(product, refs, language)}
            if not matches:
                entry["status"] = "NONE"
            elif len(matches) > 1:
                entry["status"] = "SEVERAL"
                entry["candidates"] = sorted(":".join(k) for k in matches)
            else:
                row = next(iter(matches.values()))
                entry["status"] = "EXACTLY_ONE"
                entry["target"] = {"provider": row["provider"], "system_code": row["system_code"],
                                   "language": row["language"], "provider_id": row["provider_id"],
                                   "source_url": row.get("source_url")}
                # Reported, never used to choose: would a current guide apply?
                entry["gains_current_value"] = catalogue_guide(product, refs, language, now=now) is not None
        proposals.append(entry)
    # One printing for two legacy rows: duplicates, linked to neither.
    by_target: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in proposals:
        if entry["status"] == "EXACTLY_ONE":
            target = entry["target"]
            by_target[(target["provider"], target["provider_id"], target["language"])].append(entry)
    for key, entries in by_target.items():
        owner = linked.get(key)
        for entry in entries:
            if len(entries) > 1:
                entry.update(status="DUPLICATE_OF_ANOTHER_ROW",
                             duplicates=sorted(e["catalogue_id"] for e in entries if e is not entry))
            elif owner and owner != entry["catalogue_id"]:
                entry.update(status="PRINTING_LINKED_TO_ANOTHER_ROW", linked_row=owner)
    return proposals


def summarise(proposals: list[Mapping[str, Any]]) -> dict[str, Any]:
    per_game: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for entry in proposals:
        game = str(entry.get("game") or "Unknown")
        per_game[game][entry["status"]] += 1
        if entry["status"] == "EXACTLY_ONE" and entry["gains_current_value"]:
            per_game[game]["EXACTLY_ONE_GAINS_CURRENT_VALUE"] += 1
    return {game: dict(counts) for game, counts in sorted(per_game.items())}


async def load_plan(connection: Any, *, now: datetime) -> list[dict[str, Any]]:
    ids = [row["id"] for row in await connection.fetch(UNLINKED_SQL)]
    products: list[dict[str, Any]] = []
    references: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for start in range(0, len(ids), 100):
        batch = [dict(r) for r in await connection.fetch(PRODUCTS_SQL, ids[start:start + 100])]
        products.extend(batch)
        lookups = [{"catalogue_id": str(p["id"]), "system_code": catalogue_system(p), "number_key": catalogue_number_key(p)}
                   for p in batch if catalogue_system(p) and catalogue_number_key(p) and not p.get("blocked")]
        if lookups:
            for row in await connection.fetch(CACHE_SQL, json.dumps(lookups)):
                references[str(row["catalogue_id"])].append(dict(row))
    linked = {(str(r["source_provider"]), str(r["provider_id"]), str(r["provider_language"])): str(r["catalogue_id"])
              for r in await connection.fetch(LINKED_PRINTINGS_SQL)}
    proposals = plan_links(products, references, linked, now=now)
    with_value = {str(r["catalogue_id"]) for r in await connection.fetch(CURRENT_VALUE_SQL, ids)} if ids else set()
    for entry in proposals:
        entry["has_current_value_today"] = entry["catalogue_id"] in with_value
        if entry["has_current_value_today"]:
            entry["gains_current_value"] = False  # it has one already
    return proposals


router = APIRouter(prefix="/api/v1/founder/catalogue/library-links", tags=["catalogue"],
                   dependencies=[Depends(require_platform_admin_request)])


class LinkApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["LINK_LIBRARY_PRINTINGS"]
    catalogue_ids: list[UUID] = Field(min_length=1, max_length=MAX_APPLY)


@router.get("/report")
async def library_links_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: what would be linked, per game. Changes nothing."""
    request_id = getattr(request.state, "request_id", None) or f"library-links:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        proposals = await load_plan(connection, now=datetime.now(timezone.utc))
    linkable = [e for e in proposals if e["status"] == "EXACTLY_ONE"]
    return {"mode": "DRY_RUN", "rows_without_link": len(proposals), "per_game": summarise(proposals),
            "linkable_ids": [e["catalogue_id"] for e in linkable][:MAX_APPLY],
            "linkable_total": len(linkable),
            "for_a_person": [e for e in proposals if e["status"] in {
                "LANGUAGE_UNKNOWN", "SEVERAL", "DUPLICATE_OF_ANOTHER_ROW", "PRINTING_LINKED_TO_ANOTHER_ROW"}][:200],
            "apply": {"confirm": CONFIRMATION, "max_per_call": MAX_APPLY},
            "note": "Nothing was changed. Apply adds links only for named rows still linkable to exactly one printing."}


@router.post("/apply")
async def library_links_apply(payload: LinkApply, request: Request,
                              user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Add one VERIFIED link per named row that is still linkable to exactly one printing."""
    request_id = getattr(request.state, "request_id", None) or f"library-links-apply:{uuid4()}"
    wanted = {str(cid) for cid in payload.catalogue_ids}
    results = []
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        async with connection.transaction():
            proposals = {e["catalogue_id"]: e for e in await load_plan(connection, now=datetime.now(timezone.utc))}
            for cid in sorted(wanted):
                entry = proposals.get(cid)
                if entry is None:
                    results.append({"catalogue_id": cid, "status": "SKIPPED", "reason": "ALREADY_LINKED_OR_NOT_A_CARD"})
                    continue
                if entry["status"] != "EXACTLY_ONE":
                    results.append({"catalogue_id": cid, "status": "SKIPPED", "reason": entry["status"]})
                    continue
                target = entry["target"]
                source = target.get("source_url") if str(target.get("source_url") or "").startswith("https://") else None
                inserted = await connection.fetchval(
                    INSERT_SQL, UUID(cid), target["system_code"], target["provider"], target["provider_id"],
                    target["language"], source, user.user_id,
                    json.dumps({"source": RULE, "rule": "inventory_catalogue_reference.reference_candidates"}))
                status = "LINKED" if inserted else "SKIPPED"
                results.append({"catalogue_id": cid, "status": status, "target": target,
                                **({} if inserted else {"reason": "PRINTING_LINKED_MEANWHILE"})})
                logger.info("LIBRARY_LINK catalogue=%s printing=%s:%s:%s status=%s actor=%s", cid,
                            target["provider"], target["language"], target["provider_id"], status, user.user_id)
    counts: dict[str, int] = defaultdict(int)
    for row in results:
        counts[row["status"]] += 1
    return {"mode": "APPLY", "results": results, "counts": dict(counts)}
