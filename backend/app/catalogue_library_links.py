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
* A row the database would refuse is predicted, not attempted: no catalogue
  product profile (the mapping trigger needs one: SQLSTATE 23503, seen on
  4 Dec as a 409 that failed a whole batch) or a profile in another game
  system than the printing (23514). So "linkable" means it will link.
* Apply puts each row in its own savepoint: a row the database still refuses
  is reported with its own status and reason, and the others still link.
* Nothing is deleted or changed except new link rows on apply.

``GET .../language-report`` (report only) takes the LANGUAGE_UNKNOWN rows and
counts how many have exactly one candidate printing in exactly one language,
split by whether a seller holds the card (and in which recorded language) and
whether its Shopify stock names a language in the product title or tags.

Founder routes (platform admin): ``GET .../report`` (dry run, per game:
exactly one / several / none / language unknown / blocked / duplicates, and how
many of the linkable would gain a current value) and ``POST .../apply``
(confirm word, named catalogue ids, at most 50; inserts VERIFIED
DETERMINISTIC_EXACT links only for rows still proposed).
"""
from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Mapping
from uuid import UUID, uuid4

import asyncpg
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .inventory_catalogue_reference import (
    CACHE_SQL, PRODUCTS_SQL, catalogue_guide, catalogue_number_key, catalogue_system, reference_candidates,
)
from .language import clean_language
from .settings import get_settings
from .shopify_client import ShopifyAdminClient, ShopifyApiError

logger = logging.getLogger(__name__)

CONFIRMATION = "LINK_LIBRARY_PRINTINGS"
MAX_APPLY = 50
RULE = "LEGACY_LIBRARY_LINK_20261204"

UNLINKED_SQL = """select p.id from tcg.catalogue_products p
where p.product_type='CARD'
  and not exists(select 1 from tcg.provider_catalogue_mappings m
                 where m.catalogue_id=p.id and m.match_status='VERIFIED')
order by p.id"""
LINKED_PRINTINGS_SQL = """select source_provider,provider_id,provider_language,provider_variant_key,catalogue_id
from tcg.provider_catalogue_mappings
where provider_entity_type='CARD_PRINTING' and match_status<>'RETIRED'"""
# Pokemon finishes priced apart (inventory_catalogue_reference picks the finish's own Cardmarket
# price). In finish mode, rows that differ only in one of these link to the same printing under
# their own finish as provider_variant_key, never as duplicates (4 Dec 2026).
FINISH_KEYED = {"POKEMON_TCG": frozenset({"Normal", "Holofoil", "Reverse Holofoil"})}
CURRENT_VALUE_SQL = """select distinct s.catalogue_id from tcg.catalogue_market_snapshots s
where s.catalogue_id=any($1::uuid[]) and s.grading_company is null and s.grade is null
  and s.market_value_minor>0 and s.evidence_checked_at>=now()-interval '7 days'"""
INSERT_SQL = """insert into tcg.provider_catalogue_mappings(
    catalogue_id,system_code,source_provider,provider_entity_type,provider_id,provider_variant_key,
    provider_language,source_reference,match_status,verification_basis,confidence,verified_by_user_id,
    verified_at,metadata)
values($1,$2,$3,'CARD_PRINTING',$4,coalesce($9,''),$5,$6,'VERIFIED','DETERMINISTIC_EXACT',1,$7,clock_timestamp(),$8::jsonb)
on conflict (source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language) do nothing
returning id"""
PRINTING_OWNER_SQL = """select catalogue_id from tcg.provider_catalogue_mappings
where source_provider=$1 and provider_entity_type='CARD_PRINTING' and provider_id=$2
  and provider_variant_key=coalesce($4,'') and provider_language=$3"""
# The database's own refusals, by SQLSTATE, named for a person.
REFUSALS = {"23503": "NO_CATALOGUE_PROFILE", "23514": "PROFILE_SYSTEM_MISMATCH",
            "23505": "PRINTING_LINKED_MEANWHILE"}


def _key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(row["provider"]), str(row["provider_id"]), str(row["language"]))


def plan_links(products: list[Mapping[str, Any]], references: Mapping[str, list[Mapping[str, Any]]],
               linked: Mapping[tuple[str, ...], str], *, now: datetime,
               finish_keys: bool = False) -> list[dict[str, Any]]:
    """One proposal per legacy catalogue row. Pure: decides nothing from price.

    ``linked`` is keyed (provider, provider_id, language[, variant_key]); a
    three-part key means variant key ''. With ``finish_keys`` a Pokemon row whose
    variant is a finish priced apart targets (printing, its finish).
    """
    linked = {(key if len(key) == 4 else (*key, "")): owner for key, owner in linked.items()}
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
            # What a person would pick from (the rule's own candidates, per language).
            entry["candidates_by_language"] = {
                lang: [{"provider": r["provider"], "provider_id": r["provider_id"], "language": r["language"],
                        "name": r.get("name"), "set_name": r.get("set_name"), "rarity": r.get("rarity"),
                        "image_url": r.get("image_url")}
                       for r in {_key(r): r for r in reference_candidates(product, refs, lang)}.values()]
                for lang in entry["matches_by_language"]}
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
                                   "source_url": row.get("source_url"), "variant_key": ""}
                if finish_keys and str(product.get("variant") or "") in FINISH_KEYED.get(row["system_code"], ()):
                    entry["target"]["variant_key"] = str(product["variant"])
                # Reported, never used to choose: would a current guide apply?
                entry["gains_current_value"] = catalogue_guide(product, refs, language, now=now) is not None
        proposals.append(entry)
    # One printing for two legacy rows: duplicates, linked to neither.
    by_target: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for entry in proposals:
        if entry["status"] == "EXACTLY_ONE":
            target = entry["target"]
            by_target[(target["provider"], target["provider_id"], target["language"],
                       target.get("variant_key", ""))].append(entry)
    for key, entries in by_target.items():
        owner = linked.get(key)
        for entry in entries:
            if len(entries) > 1:
                entry.update(status="DUPLICATE_OF_ANOTHER_ROW",
                             duplicates=sorted(e["catalogue_id"] for e in entries if e is not entry))
            elif owner and owner != entry["catalogue_id"]:
                entry.update(status="PRINTING_LINKED_TO_ANOTHER_ROW", linked_row=owner)
    # A printing already linked under a finish (e.g. Normal) is priced apart per finish: a row
    # of the same printing must never take the plain '' link; it is a finish twin (4 Dec 2026).
    finish_linked = {key[:3]: owner for key, owner in linked.items() if key[3]}
    for entry in proposals:
        target = entry["target"] or {}
        if entry["status"] == "EXACTLY_ONE" and not target.get("variant_key"):
            owner = finish_linked.get((target["provider"], target["provider_id"], target["language"]))
            if owner and owner != entry["catalogue_id"]:
                entry.update(status="PRINTING_LINKED_UNDER_A_FINISH", linked_row=owner)
    # What the mapping trigger would refuse, predicted so "linkable" means it will link.
    profiles = {str(p["id"]): p.get("profile_system_code") for p in products}
    for entry in proposals:
        if entry["status"] != "EXACTLY_ONE":
            continue
        profile_system = profiles.get(entry["catalogue_id"])
        if not profile_system:
            entry.update(status="NO_CATALOGUE_PROFILE")
        elif profile_system != entry["target"]["system_code"]:
            entry.update(status="PROFILE_SYSTEM_MISMATCH", profile_system_code=profile_system)
    return proposals


def printing_pairs(proposals: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Two catalogue rows for one printing, listed for a person (never merged or deleted)."""
    pairs, seen = [], set()
    for entry in proposals:
        target = entry.get("target") or {}
        printing = ":".join(str(target.get(k)) for k in ("provider", "language", "provider_id")) if target else None
        others = ([entry["linked_row"]] if entry["status"] in ("PRINTING_LINKED_TO_ANOTHER_ROW",
                                                                "PRINTING_LINKED_UNDER_A_FINISH")
                  else entry.get("duplicates") or [] if entry["status"] == "DUPLICATE_OF_ANOTHER_ROW" else [])
        for other in others:
            key = tuple(sorted((entry["catalogue_id"], other)))
            if key in seen:
                continue
            seen.add(key)
            pairs.append({"printing": printing, "catalogue_ids": list(key), "kind": entry["status"],
                          "name": entry.get("name"), "card_number": entry.get("card_number")})
    return pairs


def summarise(proposals: list[Mapping[str, Any]]) -> dict[str, Any]:
    per_game: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for entry in proposals:
        game = str(entry.get("game") or "Unknown")
        per_game[game][entry["status"]] += 1
        if entry["status"] == "EXACTLY_ONE" and entry["gains_current_value"]:
            per_game[game]["EXACTLY_ONE_GAINS_CURRENT_VALUE"] += 1
    return {game: dict(counts) for game, counts in sorted(per_game.items())}


async def load_inputs(connection: Any) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]],
                                                dict[tuple[str, str, str], str], list[Any]]:
    """Unlinked legacy card rows, their library references and the printings already linked."""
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
    linked = {(str(r["source_provider"]), str(r["provider_id"]), str(r["provider_language"]),
               str(r["provider_variant_key"] or "")): str(r["catalogue_id"])
              for r in await connection.fetch(LINKED_PRINTINGS_SQL)}
    return products, references, linked, ids


async def load_plan(connection: Any, *, now: datetime) -> list[dict[str, Any]]:
    products, references, linked, ids = await load_inputs(connection)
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
            "printing_pairs": printing_pairs(proposals),
            "for_a_person": [e for e in proposals if e["status"] in {
                "LANGUAGE_UNKNOWN", "SEVERAL", "DUPLICATE_OF_ANOTHER_ROW", "PRINTING_LINKED_TO_ANOTHER_ROW",
                "PRINTING_LINKED_UNDER_A_FINISH",
                "NO_CATALOGUE_PROFILE", "PROFILE_SYSTEM_MISMATCH"}][:200],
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
                try:
                    # One savepoint per row: a refusal undoes this row only.
                    async with connection.transaction():
                        inserted = await connection.fetchval(
                            INSERT_SQL, UUID(cid), target["system_code"], target["provider"], target["provider_id"],
                            target["language"], source, user.user_id,
                            json.dumps({"source": RULE, "rule": "inventory_catalogue_reference.reference_candidates"}),
                            target.get("variant_key", ""))
                except asyncpg.PostgresError as exc:
                    reason = REFUSALS.get(str(exc.sqlstate), f"DATABASE_REFUSED_{exc.sqlstate}")
                    results.append({"catalogue_id": cid, "status": "REFUSED", "reason": reason,
                                    "sqlstate": exc.sqlstate, "target": target})
                    logger.warning("LIBRARY_LINK_REFUSED catalogue=%s sqlstate=%s", cid, exc.sqlstate)
                    continue
                status = "LINKED" if inserted else "SKIPPED"
                extra: dict[str, Any] = {}
                if not inserted:
                    owner = await connection.fetchval(PRINTING_OWNER_SQL, target["provider"], target["provider_id"],
                                                      target["language"], target.get("variant_key", ""))
                    extra = {"reason": "PRINTING_LINKED_MEANWHILE",
                             "linked_row": str(owner) if owner else None}
                results.append({"catalogue_id": cid, "status": status, "target": target, **extra})
                logger.info("LIBRARY_LINK catalogue=%s printing=%s:%s:%s status=%s actor=%s", cid,
                            target["provider"], target["language"], target["provider_id"], status, user.user_id)
    counts: dict[str, int] = defaultdict(int)
    for row in results:
        counts[row["status"]] += 1
    return {"mode": "APPLY", "results": results, "counts": dict(counts)}


# --- Language-unknown rows: which are safely resolvable from our own records? ---

STOCK_SQL = """select i.catalogue_id,i.owner_id,i.language,i.import_batch_id is not null as imported,
       l.shopify_inventory_item_gid
from tcg.inventory_items i
left join tcg.shopify_inventory_links l on l.inventory_id=i.id and l.owner_id=i.owner_id
where i.catalogue_id=any($1::uuid[])"""
SHOPIFY_TITLES_QUERY = """query LibraryLinkLanguageEvidence($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on InventoryItem {
      id
      variants(first: 5) { nodes { title product { title tags featuredMedia { preview { image { url } } } } } }
    }
  }
}"""
SHOPIFY_BATCH = 100
# Languages a title or tag can name, with the words that name them.
LANGUAGE_WORDS = {
    "English": ("english", "eng", "en"), "Japanese": ("japanese", "jpn", "jp", "japan"),
    "Chinese": ("chinese", "simplified chinese", "traditional chinese"), "Korean": ("korean", "kor", "kr"),
    "French": ("french", "francais", "français"), "German": ("german", "deutsch"),
    "Italian": ("italian", "italiano"), "Spanish": ("spanish", "espanol", "español"),
    "Portuguese": ("portuguese", "portugues", "português"),
}


def languages_named(texts: list[str]) -> set[str]:
    """Languages named as whole words in product titles or tags (e.g. "Japanese", "JP", "lang:English")."""
    found = set()
    for text in texts:
        words = " " + re.sub(r"[^0-9a-zà-ÿ]+", " ", str(text or "").casefold()) + " "
        for language, names in LANGUAGE_WORDS.items():
            if any(f" {name} " in words for name in names):
                found.add(language)
    return found


def resolvability(entry: Mapping[str, Any], stock: list[Mapping[str, Any]],
                  shopify_languages: set[str] | None) -> dict[str, Any]:
    """One LANGUAGE_UNKNOWN row, judged only on our own records. Decides nothing."""
    by_language = {lang: n for lang, n in (entry.get("matches_by_language") or {}).items() if n}
    single = len(by_language) == 1 and next(iter(by_language.values())) == 1
    candidate = next(iter(by_language)) if single else None
    held = [row for row in stock]
    seller_languages = {clean_language(row.get("language")) for row in held} - {None, ""}
    # Which question a person would answer: the language, the printing, or both.
    if single:
        question = None
    elif len(by_language) > 1 and all(n == 1 for n in by_language.values()):
        question = "LANGUAGE"
    elif len(by_language) == 1:
        question = "PRINTING"
    else:
        question = "LANGUAGE_AND_PRINTING" if by_language else "NO_CANDIDATE"
    picked = None
    if not single:
        verdict = "NOT_SINGLE_CANDIDATE"
        # Report only: several languages, but Shopify names exactly one, which has exactly one candidate.
        if shopify_languages and len(shopify_languages) == 1:
            named = next(iter(shopify_languages))
            if by_language.get(named) == 1 and (not seller_languages or seller_languages == {named}):
                verdict, picked = "RESOLVABLE_SHOPIFY_PICKS_LANGUAGE", named
    elif shopify_languages is None:
        verdict = "SHOPIFY_NOT_READ"
    elif shopify_languages == {candidate} and (not seller_languages or seller_languages == {candidate}):
        verdict = "RESOLVABLE_SHOPIFY_AGREES"
    elif shopify_languages and candidate not in shopify_languages:
        verdict = "SHOPIFY_CONTRADICTS"
    elif seller_languages and candidate not in seller_languages:
        verdict = "SELLER_LANGUAGE_CONTRADICTS"
    elif seller_languages == {candidate}:
        verdict = "SELLER_LANGUAGE_ONLY"
    else:
        verdict = "NO_LANGUAGE_EVIDENCE"
    # 7 Dec 2026: every held language-unknown card is in the owner's one-tap list, so a card the
    # Shopify words already agree on is shown too, its language pre-selected (still a suggestion).
    suggested = picked or (candidate if verdict == "RESOLVABLE_SHOPIFY_AGREES" else None)
    return {
        "catalogue_id": entry["catalogue_id"], "game": entry.get("game"), "name": entry.get("name"),
        "card_number": entry.get("card_number"), "matches_by_language": by_language,
        "single_candidate_language": candidate, "seller_holds": bool(held),
        "seller_languages": sorted(seller_languages),
        "seller_language_from_import_only": bool(held) and all(row.get("imported") for row in held),
        "on_shopify": any(row.get("shopify_inventory_item_gid") for row in held),
        "shopify_languages": sorted(shopify_languages) if shopify_languages is not None else None,
        "question": question, "shopify_picked_language": picked,
        # Pre-selected in the owner's one-tap list, never applied: on September bootstrap products the
        # shop title's language word came from our own records and may be an import default.
        "suggestion": ({"language": suggested, "source": "SHOP_TITLE_UNCONFIRMED",
                        "label": "from the shop title, unconfirmed"} if suggested else None),
        "verdict": verdict,
    }


def shopify_client() -> ShopifyAdminClient | None:
    """The store's Admin API client, or None if it is not configured. Tests replace this."""
    settings = get_settings()
    if not (settings.shopify_shop_domain and settings.shopify_client_id and settings.shopify_client_secret):
        return None
    return ShopifyAdminClient(shop_domain=settings.shopify_shop_domain, client_id=settings.shopify_client_id,
                              client_secret=settings.shopify_client_secret, api_version=settings.shopify_api_version)


async def shopify_texts(gids: list[str]) -> dict[str, dict[str, Any]] | None:
    """Per inventory item (read only): the words to read (product title, variant title, tags), the
    product title and its main picture. None if Shopify is not readable."""
    client = shopify_client()
    if client is None:
        return None
    texts: dict[str, dict[str, Any]] = {}
    try:
        for start in range(0, len(gids), SHOPIFY_BATCH):
            data = await client.graphql(query=SHOPIFY_TITLES_QUERY, variables={"ids": gids[start:start + SHOPIFY_BATCH]})
            for node in (data or {}).get("nodes") or []:
                if not node or not node.get("id"):
                    continue
                found: list[str] = []
                title = image = None
                for variant in ((node.get("variants") or {}).get("nodes") or []):
                    product = (variant or {}).get("product") or {}
                    found += [str(product.get("title") or ""), str(variant.get("title") or ""),
                              *[str(tag) for tag in product.get("tags") or []]]
                    title = title or product.get("title")
                    media = (product.get("featuredMedia") or {}).get("preview") or {}
                    image = image or ((media.get("image") or {}).get("url"))
                texts[node["id"]] = {"texts": found, "title": title, "image_url": image}
    except (ShopifyApiError, ValueError, httpx.HTTPError) as exc:
        logger.warning("LIBRARY_LINK_LANGUAGE_SHOPIFY_UNREADABLE type=%s", type(exc).__name__)
        return None
    return texts


def summarise_language(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    by_game: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        game = str(row.get("game") or "Unknown")
        by_game[game]["rows"] += 1
        by_game[game][row["verdict"]] += 1
        if row["single_candidate_language"]:
            by_game[game]["single_candidate"] += 1
            by_game[game]["single_candidate_seller_holds"] += int(row["seller_holds"])
            by_game[game]["single_candidate_on_shopify"] += int(row["on_shopify"])
    return {game: dict(counts) for game, counts in sorted(by_game.items())}


async def language_rows(request: Request, user: AuthenticatedUser) -> tuple[list[dict[str, Any]], Any, bool]:
    """The LANGUAGE_UNKNOWN rows judged on our own records, the plan inputs, and whether Shopify was read."""
    request_id = getattr(request.state, "request_id", None) or f"library-links-language:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        inputs = await load_inputs(connection)
        proposals = plan_links(inputs[0], inputs[1], inputs[2], now=datetime.now(timezone.utc))
        unknown = [e for e in proposals if e["status"] == "LANGUAGE_UNKNOWN"]
        stock_rows = [dict(r) for r in await connection.fetch(
            STOCK_SQL, [UUID(e["catalogue_id"]) for e in unknown])] if unknown else []
    stock: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in stock_rows:
        stock[str(row["catalogue_id"])].append(row)
    gids = sorted({str(r["shopify_inventory_item_gid"]) for r in stock_rows if r.get("shopify_inventory_item_gid")})
    texts = await shopify_texts(gids) if gids else {}
    rows = []
    for entry in unknown:
        held = stock.get(entry["catalogue_id"], [])
        listings = [] if texts is None else [texts[str(r["shopify_inventory_item_gid"])] for r in held
                                             if str(r.get("shopify_inventory_item_gid")) in texts]
        named = None if texts is None else set().union(*[languages_named(item["texts"]) for item in listings])
        row = resolvability(entry, held, named)
        row["shopify_title"] = next((item["title"] for item in listings if item.get("title")), None)
        row["shopify_image_url"] = next((item["image_url"] for item in listings if item.get("image_url")), None)
        row["candidates_by_language"] = entry.get("candidates_by_language") or {}
        rows.append(row)
    return rows, inputs, texts is not None


VERDICT_MEANING = {
    "RESOLVABLE_SHOPIFY_AGREES": "one candidate in one language; the Shopify title or tags name only that "
                                 "language; any seller-recorded language agrees (the language-apply set)",
    "RESOLVABLE_SHOPIFY_PICKS_LANGUAGE": "several languages, but Shopify names exactly one and it has exactly one "
                                         "candidate; report only, never applied: shown to the owner as a "
                                         "pre-selected suggestion 'from the shop title, unconfirmed'",
    "SELLER_LANGUAGE_ONLY": "one candidate; only the seller's recorded language agrees (no Shopify word)",
    "SHOPIFY_CONTRADICTS": "Shopify names a different language: a person should look",
    "SELLER_LANGUAGE_CONTRADICTS": "the seller's recorded language differs: a person should look",
    "NO_LANGUAGE_EVIDENCE": "one candidate, but nothing in our records names a language",
    "NOT_SINGLE_CANDIDATE": "several candidates or several languages: a person picks (see 'question')",
    "SHOPIFY_NOT_READ": "Shopify could not be read this time",
}


@router.get("/language-report")
async def library_links_language_report(request: Request,
                                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Report only: how many LANGUAGE_UNKNOWN rows our own records could resolve. Writes nothing."""
    rows, _, shopify_read = await language_rows(request, user)
    counts: dict[str, int] = defaultdict(int)
    questions: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        counts[row["verdict"]] += 1
        if row["question"]:
            questions[str(row.get("game") or "Unknown")][row["question"]] += 1
    return {"mode": "REPORT_ONLY", "language_unknown_rows": len(rows),
            "single_candidate_in_one_language": sum(1 for r in rows if r["single_candidate_language"]),
            "verdicts": dict(counts), "per_game": summarise_language(rows),
            "questions_for_a_person": {game: dict(c) for game, c in sorted(questions.items())},
            "shopify_read": shopify_read,
            # Every language-unknown card (7 Dec 2026): ones the bulk apply could set are listed too.
            "for_the_owner": rows,
            "rows": rows,
            "verdict_meaning": VERDICT_MEANING,
            "note": "Nothing was changed. Seller languages from September imports may be an import default; "
                    "'seller_language_from_import_only' marks them."}


# --- Set the language of the RESOLVABLE_SHOPIFY_AGREES rows, then link (dry run / confirm) ---

LANGUAGE_RULE = "LEGACY_LANGUAGE_FROM_SHOPIFY_20261204"
LANGUAGE_CONFIRMATION = "SET_LANGUAGE_AND_LINK"
SET_LANGUAGE_SQL = "select tcg.set_legacy_card_language($1,$2,$3::jsonb)"


class _RowSkipped(Exception):
    """Undo this row's savepoint and report it as skipped."""


def predict_language_links(rows: list[Mapping[str, Any]], inputs: Any, *,
                           finish_keys: bool = False,
                           chosen: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """For each RESOLVABLE_SHOPIFY_AGREES row: the link the plan would make once its language is set.

    All agreed languages are put in at once, so two rows that would take the
    same printing show as duplicates here, before anything is written.
    """
    products, references, linked, _ = inputs
    # chosen (12 Dec 2026, held-copies mode): the rows to predict, each with the language to set.
    if chosen is None:
        agreed = {r["catalogue_id"]: r for r in rows if r["verdict"] == "RESOLVABLE_SHOPIFY_AGREES"}
        language_of = {cid: row["single_candidate_language"] for cid, row in agreed.items()}
    else:
        agreed = {r["catalogue_id"]: r for r in rows if r["catalogue_id"] in chosen}
        language_of = {cid: chosen[cid] for cid in agreed}
    patched = [{**p, "language": language_of[str(p["id"])]} if str(p["id"]) in agreed else p
               for p in products]
    proposals = plan_links(patched, references, linked, now=datetime.now(timezone.utc), finish_keys=finish_keys)
    out = {}
    for entry in proposals:
        row = agreed.get(entry["catalogue_id"])
        if row is None:
            continue
        out[entry["catalogue_id"]] = {
            "catalogue_id": entry["catalogue_id"], "game": entry.get("game"), "name": entry.get("name"),
            "card_number": entry.get("card_number"), "language": language_of[entry["catalogue_id"]],
            "link_status": entry["status"], "target": entry.get("target"),
            "variant": next((p.get("variant") for p in products if str(p["id"]) == entry["catalogue_id"]), None),
            "gains_current_value": bool(entry.get("gains_current_value")),
            "evidence": {"rule": LANGUAGE_RULE, "link_rule": "inventory_catalogue_reference.reference_candidates",
                         "shopify_languages": row["shopify_languages"], "shopify_title": row.get("shopify_title"),
                         "seller_languages": row["seller_languages"],
                         "seller_language_from_import_only": row["seller_language_from_import_only"],
                         "matches_by_language": row["matches_by_language"]},
        }
    return out


@router.get("/language-apply/report")
async def library_links_language_apply_report(request: Request,
                                              user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: the rows whose language would be set and the link each would get. Writes nothing."""
    rows, inputs, shopify_read = await language_rows(request, user)
    if not shopify_read:
        return {"mode": "DRY_RUN", "shopify_read": False, "note": "Shopify could not be read; nothing to propose."}
    predicted = predict_language_links(rows, inputs)
    ready = [p for p in predicted.values() if p["link_status"] == "EXACTLY_ONE"]
    counts: dict[str, int] = defaultdict(int)
    for item in predicted.values():
        counts[item["link_status"]] += 1
    return {"mode": "DRY_RUN", "shopify_read": True, "rows": len(predicted), "link_status": dict(counts),
            "ready_total": len(ready), "ready_ids": [p["catalogue_id"] for p in ready][:MAX_APPLY],
            "not_ready": [p for p in predicted.values() if p["link_status"] != "EXACTLY_ONE"],
            "apply": {"confirm": LANGUAGE_CONFIRMATION, "max_per_call": MAX_APPLY},
            "note": "Nothing was changed. Apply sets the language and adds the link together, per row, only for "
                    "rows still in this set; a row that cannot link keeps no language."}


class LanguageApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["SET_LANGUAGE_AND_LINK"]
    catalogue_ids: list[UUID] = Field(min_length=1, max_length=MAX_APPLY)


async def _apply_language_links(request: Request, user: AuthenticatedUser, catalogue_ids: list[UUID],
                                predicted: Mapping[str, Mapping[str, Any]], verdicts: Mapping[str, str], *,
                                rule: str, only: set[str] | None = None) -> dict:
    """Set each row's language and add its link in one savepoint per row (shared by both applies)."""
    request_id = getattr(request.state, "request_id", None) or f"library-links-language-apply:{uuid4()}"
    results = []
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        async with connection.transaction():
            for cid in sorted({str(value) for value in catalogue_ids}):
                item = predicted.get(cid)
                if item is None or (only is not None and cid not in only):
                    results.append({"catalogue_id": cid, "status": "SKIPPED",
                                    "reason": verdicts.get(cid, "NOT_LANGUAGE_UNKNOWN_OR_ALREADY_LINKED")
                                    if item is None else "NOT_A_FINISH_TWIN"})
                    continue
                if item["link_status"] != "EXACTLY_ONE":
                    results.append({"catalogue_id": cid, "status": "SKIPPED", "reason": item["link_status"]})
                    continue
                target = item["target"]
                source = target.get("source_url") if str(target.get("source_url") or "").startswith("https://") else None
                evidence = {**item["evidence"], "rule": rule, "printing": ":".join(
                    str(target[k]) for k in ("provider", "language", "provider_id"))}
                if target.get("variant_key"):
                    evidence["finish"] = target["variant_key"]
                try:
                    async with connection.transaction():
                        if not await connection.fetchval(SET_LANGUAGE_SQL, UUID(cid), item["language"],
                                                         json.dumps(evidence)):
                            raise _RowSkipped("LANGUAGE_SET_MEANWHILE")
                        inserted = await connection.fetchval(
                            INSERT_SQL, UUID(cid), target["system_code"], target["provider"], target["provider_id"],
                            target["language"], source, user.user_id,
                            json.dumps({"source": rule, **evidence}), target.get("variant_key", ""))
                        if not inserted:
                            raise _RowSkipped("PRINTING_LINKED_MEANWHILE")
                except _RowSkipped as skipped:
                    results.append({"catalogue_id": cid, "status": "SKIPPED", "reason": str(skipped)})
                    continue
                except asyncpg.PostgresError as exc:
                    results.append({"catalogue_id": cid, "status": "REFUSED", "sqlstate": exc.sqlstate,
                                    "reason": REFUSALS.get(str(exc.sqlstate), f"DATABASE_REFUSED_{exc.sqlstate}")})
                    logger.warning("LIBRARY_LANGUAGE_REFUSED catalogue=%s sqlstate=%s", cid, exc.sqlstate)
                    continue
                results.append({"catalogue_id": cid, "status": "LANGUAGE_SET_AND_LINKED",
                                "language": item["language"], "target": target})
                logger.info("LIBRARY_LANGUAGE_LINK catalogue=%s language=%s printing=%s finish=%s actor=%s", cid,
                            item["language"], evidence["printing"], target.get("variant_key", ""), user.user_id)
    counts: dict[str, int] = defaultdict(int)
    for row in results:
        counts[row["status"]] += 1
    return {"mode": "APPLY", "results": results, "counts": dict(counts)}


@router.post("/language-apply")
async def library_links_language_apply(payload: LanguageApply, request: Request,
                                       user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Set the language (from our own Shopify listing words) and link, in one savepoint per row."""
    rows, inputs, shopify_read = await language_rows(request, user)
    if not shopify_read:
        raise HTTPException(503, "Shopify could not be read, so no language evidence is available. Try again.")
    predicted = predict_language_links(rows, inputs)
    verdicts = {r["catalogue_id"]: r["verdict"] for r in rows}
    return await _apply_language_links(request, user, payload.catalogue_ids, predicted, verdicts, rule=LANGUAGE_RULE)


# --- Held copies agree (12 Dec 2026, owner's delegation via the lead; Plan 28's "ready" One Piece cards) ---
#
# A One Piece row with no language whose held copies all record the same language, and whose own Shopify words
# are silent or name that same language; it is linked only when the link planner finds exactly one printing in
# that language. The existing apply
# needs the Shopify words to name it (RESOLVABLE_SHOPIFY_AGREES), which these rows do not; Plan 28 counted 63.
# Same per-row savepoint, the same audited language setter, its own rule and confirm word. Never Korean.

HELD_RULE = "LEGACY_LANGUAGE_FROM_HELD_COPIES_20261212"
HELD_CONFIRMATION = "SET_LANGUAGE_FROM_HELD_COPIES_AND_LINK"


def held_copies_language(row: Mapping[str, Any]) -> str | None:
    """The language every held copy records, when it is the safe one to set; else None."""
    if "one piece" not in str(row.get("game") or "").casefold():
        return None
    held = list(row.get("seller_languages") or [])
    if len(held) != 1 or not row.get("seller_holds"):
        return None
    language = held[0]
    if str(language).casefold() in {"korean", "unknown"}:
        return None
    # The printing is NOT taken from this report's own candidate count: the link planner (plan_links, the same one
    # the apply uses) decides, and only EXACTLY_ONE printing in this language is ever linked (live 12 Dec: the
    # report counted no candidates for 93 rows the planner links to one printing each).
    shopify = row.get("shopify_languages")
    if shopify is None or (shopify and set(shopify) != {language}):
        return None                    # Shopify not read, or its words name another language
    return language


def held_copies_chosen(rows: list[Mapping[str, Any]]) -> dict[str, str]:
    return {r["catalogue_id"]: lang for r in rows if (lang := held_copies_language(r))}


@router.get("/held-language/report")
async def library_links_held_language_report(request: Request,
                                             user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: rows whose held copies agree on one language with one printing, and the link each would get."""
    rows, inputs, shopify_read = await language_rows(request, user)
    if not shopify_read:
        return {"mode": "DRY_RUN", "shopify_read": False, "note": "Shopify could not be read; nothing to propose."}
    predicted = predict_language_links(rows, inputs, chosen=held_copies_chosen(rows))
    counts: dict[str, int] = defaultdict(int)
    for item in predicted.values():
        counts[item["link_status"]] += 1
    ready = [p for p in predicted.values() if p["link_status"] == "EXACTLY_ONE"]
    return {"mode": "DRY_RUN", "shopify_read": True, "rows": len(predicted), "link_status": dict(counts),
            "ready_total": len(ready), "ready_ids": [p["catalogue_id"] for p in ready],
            "gains_current_value": sum(1 for p in ready if p["gains_current_value"]),
            "not_ready": [p for p in predicted.values() if p["link_status"] != "EXACTLY_ONE"],
            "apply": {"confirm": HELD_CONFIRMATION, "max_per_call": MAX_APPLY},
            "note": "Nothing was changed. Apply sets the language and adds the link together, per row."}


class HeldLanguageApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["SET_LANGUAGE_FROM_HELD_COPIES_AND_LINK"]
    catalogue_ids: list[UUID] = Field(min_length=1, max_length=MAX_APPLY)


@router.post("/held-language/apply")
async def library_links_held_language_apply(payload: HeldLanguageApply, request: Request,
                                            user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Set the held copies' language and link, one savepoint per row; rows no longer in the set are skipped."""
    rows, inputs, shopify_read = await language_rows(request, user)
    if not shopify_read:
        raise HTTPException(503, "Shopify could not be read, so its words cannot be checked. Try again.")
    chosen = held_copies_chosen(rows)
    predicted = predict_language_links(rows, inputs, chosen=chosen)
    verdicts = {r["catalogue_id"]: r["verdict"] for r in rows}
    return await _apply_language_links(request, user, payload.catalogue_ids, predicted, verdicts, rule=HELD_RULE,
                                       only=set(chosen))


# --- Finish twins: rows that differ only in a finish priced apart (4 Dec 2026) ---

FINISH_RULE = "LEGACY_FINISH_LINK_20261204"
FINISH_CONFIRMATION = "SET_LANGUAGE_AND_LINK_FINISHES"
TWIN_STATUSES = {"DUPLICATE_OF_ANOTHER_ROW", "PRINTING_LINKED_TO_ANOTHER_ROW", "PRINTING_LINKED_UNDER_A_FINISH"}


def finish_twins(rows: list[Mapping[str, Any]], inputs: Any) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Finish-mode predictions and the rows that are finish twins: duplicates without finish keys,
    linkable to their own (printing, finish) with them."""
    plain = predict_language_links(rows, inputs)
    finished = predict_language_links(rows, inputs, finish_keys=True)
    twins = {cid for cid, item in plain.items()
             if item["link_status"] in TWIN_STATUSES and (finished[cid].get("target") or {}).get("variant_key")}
    return finished, twins


@router.get("/finish-links/report")
async def library_links_finish_report(request: Request,
                                      user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: finish twins, the (printing, finish) link each would get, and whether it gains a current value."""
    rows, inputs, shopify_read = await language_rows(request, user)
    if not shopify_read:
        return {"mode": "DRY_RUN", "shopify_read": False, "note": "Shopify could not be read; nothing to propose."}
    finished, twins = finish_twins(rows, inputs)
    items = [finished[cid] for cid in sorted(twins)]
    request_id = getattr(request.state, "request_id", None) or f"library-links-finish:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        with_value = {str(r["catalogue_id"]) for r in await connection.fetch(
            CURRENT_VALUE_SQL, [UUID(i["catalogue_id"]) for i in items])} if items else set()
    by_variant: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for item in items:
        item["has_current_value_today"] = item["catalogue_id"] in with_value
        variant = str(item.get("variant") or "Unknown")
        by_variant[variant]["rows"] += 1
        by_variant[variant][item["link_status"]] += 1
        by_variant[variant]["would_have_a_library_guide"] += int(item["gains_current_value"])
        by_variant[variant]["gains_a_current_value"] += int(item["gains_current_value"]
                                                            and not item["has_current_value_today"])
    ready = [i["catalogue_id"] for i in items if i["link_status"] == "EXACTLY_ONE"]
    return {"mode": "DRY_RUN", "shopify_read": True, "finish_twins": len(items),
            "by_variant": {k: dict(v) for k, v in sorted(by_variant.items())},
            "ready_total": len(ready), "ready_ids": ready[:MAX_APPLY], "rows": items,
            "apply": {"confirm": FINISH_CONFIRMATION, "max_per_call": MAX_APPLY},
            "note": "Nothing was changed. Each twin would get its language set and a VERIFIED link to the same "
                    "library printing under its own finish (provider_variant_key); nothing is merged or deleted."}


class FinishApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["SET_LANGUAGE_AND_LINK_FINISHES"]
    catalogue_ids: list[UUID] = Field(min_length=1, max_length=MAX_APPLY)


@router.post("/finish-links/apply")
async def library_links_finish_apply(payload: FinishApply, request: Request,
                                     user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Set the language and link each named finish twin under its own finish, one savepoint per row."""
    rows, inputs, shopify_read = await language_rows(request, user)
    if not shopify_read:
        raise HTTPException(503, "Shopify could not be read, so no language evidence is available. Try again.")
    finished, twins = finish_twins(rows, inputs)
    verdicts = {r["catalogue_id"]: r["verdict"] for r in rows}
    return await _apply_language_links(request, user, payload.catalogue_ids, finished, verdicts,
                                       rule=FINISH_RULE, only=twins)


# --- The owner's one-tap answers for the rows our records cannot settle (6 Dec 2026) ---
#
# The founder list shows each LANGUAGE_UNKNOWN stock card (the language report's "for_the_owner"
# rows) with its shop picture and the library printings it could be, per language. One tap answers
# one card: either a printing (sets the card's language and links that printing, as the language
# apply does, one savepoint) or a language alone (sets the language, links nothing; the normal link
# tool can link it later). The answer is the owner's own: the rule names it, and the chosen printing
# must be one of the row's own candidates in that language, checked again on the server.

OWNER_RULE = "LEGACY_LANGUAGE_FROM_OWNER_20261206"


class LanguageAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    catalogue_id: UUID
    language: Literal["English", "Japanese", "Chinese", "Korean", "French", "German", "Italian", "Spanish",
                      "Portuguese"]
    provider: str | None = Field(default=None, min_length=1, max_length=80)
    provider_id: str | None = Field(default=None, min_length=1, max_length=200)


def predict_owner_answer(inputs: Any, catalogue_id: str, language: str, provider: str | None,
                         provider_id: str | None) -> dict[str, Any]:
    """The owner's answer for one row, judged on the current plan. Pure: decides nothing else.

    Returns {"status": ...}. LINK means the chosen printing will link (the plan, run with only that
    printing as the row's reference, says EXACTLY_ONE, so duplicates, a printing linked elsewhere and
    the database's own refusals are predicted as for every other link). LANGUAGE_ONLY means the
    language is set and nothing is linked.
    """
    products, references, linked, _ = inputs
    plan = {e["catalogue_id"]: e for e in plan_links(products, references, linked, now=datetime.now(timezone.utc))}
    entry = plan.get(catalogue_id)
    if entry is None or entry["status"] != "LANGUAGE_UNKNOWN":
        return {"status": "NOT_LANGUAGE_UNKNOWN_OR_ALREADY_LINKED"}
    evidence = {"answered_by": "OWNER_ONE_TAP", "matches_by_language": entry.get("matches_by_language") or {}}
    if provider_id is None:
        return {"status": "LANGUAGE_ONLY", "evidence": evidence}
    choices = entry.get("candidates_by_language", {}).get(language) or []
    if not any(c["provider"] == provider and c["provider_id"] == provider_id for c in choices):
        return {"status": "NOT_A_CANDIDATE"}
    chosen = [r for r in references.get(catalogue_id, []) if str(r["provider"]) == provider
              and str(r["provider_id"]) == provider_id and str(r["language"]) == language]
    patched_products = [{**p, "language": language} if str(p["id"]) == catalogue_id else p for p in products]
    patched_refs = {**references, catalogue_id: chosen}
    [one] = [e for e in plan_links(patched_products, patched_refs, linked, now=datetime.now(timezone.utc))
             if e["catalogue_id"] == catalogue_id]
    if one["status"] != "EXACTLY_ONE":
        return {"status": one["status"]}
    return {"status": "LINK", "item": {
        "catalogue_id": catalogue_id, "language": language, "link_status": "EXACTLY_ONE", "target": one["target"],
        "evidence": {**evidence, "link_rule": "inventory_catalogue_reference.reference_candidates"}}}


@router.post("/language-answer")
async def library_links_language_answer(payload: LanguageAnswer, request: Request,
                                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The owner's one-tap answer for one card: a printing (language + link) or a language alone."""
    cid = str(payload.catalogue_id)
    if (payload.provider is None) != (payload.provider_id is None):
        raise HTTPException(422, "Name both the printing's provider and its id, or neither.")
    request_id = getattr(request.state, "request_id", None) or f"library-links-language-answer:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        inputs = await load_inputs(connection)
    answer = predict_owner_answer(inputs, cid, payload.language, payload.provider, payload.provider_id)
    if answer["status"] == "LINK":
        result = await _apply_language_links(request, user, [payload.catalogue_id], {cid: answer["item"]}, {},
                                             rule=OWNER_RULE)
        return {**result["results"][0], "mode": "APPLY"}
    if answer["status"] != "LANGUAGE_ONLY":
        return {"mode": "APPLY", "catalogue_id": cid, "status": "SKIPPED", "reason": answer["status"]}
    evidence = {**answer["evidence"], "rule": OWNER_RULE}
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        done = await connection.fetchval(SET_LANGUAGE_SQL, payload.catalogue_id, payload.language,
                                         json.dumps(evidence))
    if not done:
        return {"mode": "APPLY", "catalogue_id": cid, "status": "SKIPPED", "reason": "LANGUAGE_SET_MEANWHILE"}
    logger.info("LIBRARY_LANGUAGE_ANSWER catalogue=%s language=%s link=none actor=%s", cid, payload.language,
                user.user_id)
    return {"mode": "APPLY", "catalogue_id": cid, "status": "LANGUAGE_SET", "language": payload.language}


# --- The owner's one-tap printing answers for rows with a language but no single match (6 Dec 2026) ---
#
# A legacy stock card with a language links automatically only when exactly one library printing
# passes the identity rule (number, name, set, rarity). Rows with several such printings (SEVERAL),
# or none because a name, set or rarity is written differently (NONE), are shown to the owner with
# every library printing at the card's own number in the card's own language. One tap links one.
# The server checks the tapped printing is one of those, in that language and game, and keeps the
# other link rules: a printing linked to another row or under a finish is refused, and a row the
# mapping trigger would refuse (no catalogue profile, another game) is predicted, not attempted.
# Rows with no library printing at that number are counted for the missing-printings work.

PRINTING_RULE = "LEGACY_PRINTING_FROM_OWNER_20261206"
PRINTING_QUESTION_STATUSES = {"SEVERAL", "NONE"}

# Cards with no collector number (One Piece DON!! cards: "DON!! Card (Gol.D.Roger) (Gold)") cannot be
# found by number. For a stock card with no number, the choices are the library rows of the same game
# that also have no number, the same rarity when the card names one, in the card's language or
# 'Unknown' (CardTrader's DON!! rows: the language is set per copy), and whose name contains every
# word of three or more letters in the card's name except the generic ones (6 Dec 2026).
NAME_STOP_WORDS = frozenset({"don", "card", "cards", "the", "and", "foil"})
NAMELESS_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.set_id,r.name,r.card_number,
       r.rarity,r.image_url,r.source_url,s.name as set_name
from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id)
where r.system_code=$1 and r.language=any($2::text[]) and coalesce(btrim(r.card_number),'')=''
  and ($3::text is null or r.rarity=$3) and lower(r.name) like all($4::text[])
order by s.name, r.name, r.provider_id limit 40"""
HELD_SQL = "select distinct catalogue_id from tcg.inventory_items where catalogue_id=any($1::uuid[])"


def name_words(name: object) -> list[str]:
    """The words a number-less card's library row must contain (letters and digits, 3+ long)."""
    return sorted({w for w in re.findall(r"[a-z0-9]+", str(name or "").casefold())
                   if len(w) >= 3 and w not in NAME_STOP_WORDS})


async def add_name_references(connection: Any, inputs: Any, only: set[str] | None = None) -> None:
    """Add name-matched library rows (marked by_name) for the held stock cards that have no number."""
    products, references, _, _ = inputs
    numberless = [p for p in products if not catalogue_number_key(p) and clean_language(p.get("language"))
                  and catalogue_system(p) and name_words(p.get("name"))
                  and (only is None or str(p["id"]) in only)]
    if not numberless:
        return
    held = {str(r["catalogue_id"]) for r in await connection.fetch(HELD_SQL, [p["id"] for p in numberless])}
    for product in numberless:
        cid = str(product["id"])
        if cid not in held:
            continue
        rarity = str(product.get("rarity") or "").strip() or None
        rows = await connection.fetch(NAMELESS_SQL, catalogue_system(product),
                                      [clean_language(product.get("language")), "Unknown"],
                                      rarity if rarity == "DON!!" else None,
                                      [f"%{w}%" for w in name_words(product.get("name"))])
        references.setdefault(cid, []).extend({**dict(r), "by_name": True} for r in rows)


def printing_questions(inputs: Any) -> list[dict[str, Any]]:
    """Rows with a language whose printing a person must pick, with the printings at their number."""
    products, references, linked, _ = inputs
    by_id = {str(p["id"]): p for p in products}
    rows = []
    for entry in plan_links(products, references, linked, now=datetime.now(timezone.utc)):
        if entry["status"] not in PRINTING_QUESTION_STATUSES:
            continue
        product = by_id[entry["catalogue_id"]]
        language, system = clean_language(product.get("language")), catalogue_system(product)
        exact = {_key(r) for r in reference_candidates(product, references.get(entry["catalogue_id"], []), language)}
        choices = {}
        for r in references.get(entry["catalogue_id"], []):
            by_name = bool(r.get("by_name"))
            if r["system_code"] == system and (str(r["language"]) == language
                                               or (by_name and str(r["language"]) == "Unknown")):
                choices.setdefault(_key(r), {
                    "provider": r["provider"], "provider_id": r["provider_id"], "language": r["language"],
                    "name": r.get("name"), "set_name": r.get("set_name"), "card_number": r.get("card_number"),
                    "rarity": r.get("rarity"), "image_url": r.get("image_url"), "exact_match": _key(r) in exact,
                    "by_name": by_name})
        rows.append({"catalogue_id": entry["catalogue_id"], "game": entry.get("game"), "name": entry.get("name"),
                     "set_name": entry.get("set_name"), "card_number": entry.get("card_number"),
                     "rarity": product.get("rarity"), "variant": product.get("variant"), "language": language,
                     "status": entry["status"],
                     "candidates": sorted(choices.values(), key=lambda c: (not c["exact_match"],
                                                                           str(c["set_name"]), str(c["provider_id"])))})
    return rows


def predict_printing_answer(inputs: Any, catalogue_id: str, provider: str, provider_id: str) -> dict[str, Any]:
    """The owner's printing for one row, checked against the row's own choices and every link rule."""
    products, references, linked, _ = inputs
    row = next((r for r in printing_questions(inputs) if r["catalogue_id"] == catalogue_id), None)
    if row is None:
        return {"status": "NOT_A_PRINTING_QUESTION"}
    choice = next((c for c in row["candidates"] if c["provider"] == provider and c["provider_id"] == provider_id),
                  None)
    if choice is None:
        return {"status": "NOT_A_CANDIDATE"}
    product = next(p for p in products if str(p["id"]) == catalogue_id)
    ref = next(r for r in references.get(catalogue_id, []) if str(r["provider"]) == provider
               and str(r["provider_id"]) == provider_id and str(r["language"]) == str(choice["language"]))
    key = (str(ref["provider"]), str(ref["provider_id"]), str(ref["language"]))
    linked4 = {(k if len(k) == 4 else (*k, "")): owner for k, owner in linked.items()}
    owner = linked4.get((*key, ""))
    if owner and owner != catalogue_id:
        return {"status": "PRINTING_LINKED_TO_ANOTHER_ROW", "linked_row": owner}
    under_finish = next((o for k, o in linked4.items() if k[:3] == key and k[3] and o != catalogue_id), None)
    if under_finish:
        return {"status": "PRINTING_LINKED_UNDER_A_FINISH", "linked_row": under_finish}
    if not product.get("profile_system_code"):
        return {"status": "NO_CATALOGUE_PROFILE"}
    if product["profile_system_code"] != ref["system_code"]:
        return {"status": "PROFILE_SYSTEM_MISMATCH"}
    return {"status": "LINK", "target": {"provider": ref["provider"], "system_code": ref["system_code"],
                                         "language": ref["language"], "provider_id": ref["provider_id"],
                                         "source_url": ref.get("source_url"), "variant_key": ""},
            "evidence": {"answered_by": "OWNER_ONE_TAP", "question": row["status"],
                         "exact_match": choice["exact_match"], "matched_by": "NAME_WORDS" if choice.get("by_name")
                         else "NUMBER", "choices": len(row["candidates"])}}


@router.get("/printing-report")
async def library_links_printing_report(request: Request,
                                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Report only: stock cards with a language whose printing a person picks, with the choices."""
    request_id = getattr(request.state, "request_id", None) or f"library-links-printing:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        inputs = await load_inputs(connection)
        await add_name_references(connection, inputs)
        rows = printing_questions(inputs)
        stock_rows = [dict(r) for r in await connection.fetch(
            STOCK_SQL, [UUID(r["catalogue_id"]) for r in rows])] if rows else []
    held: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in stock_rows:
        held[str(row["catalogue_id"])].append(row)
    rows = [r for r in rows if held.get(r["catalogue_id"])]
    gids = sorted({str(s["shopify_inventory_item_gid"]) for s in stock_rows if s.get("shopify_inventory_item_gid")})
    texts = await shopify_texts(gids) if gids else {}
    for row in rows:
        listings = [texts[str(s["shopify_inventory_item_gid"])] for s in held[row["catalogue_id"]]
                    if texts and str(s.get("shopify_inventory_item_gid")) in texts]
        row["shopify_title"] = next((i["title"] for i in listings if i.get("title")), None)
        row["shopify_image_url"] = next((i["image_url"] for i in listings if i.get("image_url")), None)
    to_pick = [r for r in rows if r["candidates"]]
    missing = [r for r in rows if not r["candidates"]]
    per_game: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        per_game[str(row.get("game") or "Unknown")]["to_pick" if row["candidates"] else "no_library_printing"] += 1
    return {"mode": "REPORT_ONLY", "stock_rows": len(rows), "to_pick": len(to_pick),
            "no_library_printing": len(missing), "per_game": {k: dict(v) for k, v in sorted(per_game.items())},
            "rows": to_pick, "missing": missing, "shopify_read": texts is not None,
            "note": "Nothing was changed. Choices are the library printings at the card's own number in its own "
                    "language; exact_match marks the ones that also pass the name, set and rarity rule."}


class PrintingAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    catalogue_id: UUID
    provider: str = Field(min_length=1, max_length=80)
    provider_id: str = Field(min_length=1, max_length=200)


@router.post("/printing-answer")
async def library_links_printing_answer(payload: PrintingAnswer, request: Request,
                                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The owner's one-tap printing for one card: one VERIFIED link, in its own savepoint."""
    cid = str(payload.catalogue_id)
    request_id = getattr(request.state, "request_id", None) or f"library-links-printing-answer:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        inputs = await load_inputs(connection)
        await add_name_references(connection, inputs, only={cid})
    answer = predict_printing_answer(inputs, cid, payload.provider, payload.provider_id)
    if answer["status"] != "LINK":
        return {"mode": "APPLY", "catalogue_id": cid, "status": "SKIPPED", "reason": answer["status"]}
    target = answer["target"]
    source = target["source_url"] if str(target.get("source_url") or "").startswith("https://") else None
    printing = ":".join(str(target[k]) for k in ("provider", "language", "provider_id"))
    evidence = {**answer["evidence"], "rule": PRINTING_RULE, "printing": printing}
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        try:
            async with connection.transaction():
                inserted = await connection.fetchval(
                    INSERT_SQL, payload.catalogue_id, target["system_code"], target["provider"], target["provider_id"],
                    target["language"], source, user.user_id, json.dumps({"source": PRINTING_RULE, **evidence}), "")
        except asyncpg.PostgresError as exc:
            logger.warning("LIBRARY_PRINTING_REFUSED catalogue=%s sqlstate=%s", cid, exc.sqlstate)
            return {"mode": "APPLY", "catalogue_id": cid, "status": "REFUSED", "sqlstate": exc.sqlstate,
                    "reason": REFUSALS.get(str(exc.sqlstate), f"DATABASE_REFUSED_{exc.sqlstate}")}
    if not inserted:
        return {"mode": "APPLY", "catalogue_id": cid, "status": "SKIPPED", "reason": "PRINTING_LINKED_MEANWHILE"}
    logger.info("LIBRARY_PRINTING_ANSWER catalogue=%s printing=%s actor=%s", cid, printing, user.user_id)
    return {"mode": "APPLY", "catalogue_id": cid, "status": "LINKED", "target": target}
