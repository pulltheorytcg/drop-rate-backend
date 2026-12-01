"""The storage-file catalogue (Magic, Yu-Gi-Oh!, Lorcana) as scan evidence.

Read-only and review-only. A printing found here is a candidate a person must
confirm: it can never produce EXACT_CANDIDATE, and nothing is written.

Bounded by construction (lesson of 29 Nov 2026): one game per lookup, exact
printed identifiers only, at most REFERENCE_LOOKUP_LIMIT rows, answered from
the index already in memory. A cold or broken index yields no candidates and
never fails the scan. No fingerprint index is built or stored: pictures are
compared for at most MAX_VISUAL_PRINTINGS candidates of this one scan.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import r2_first_service
from .recognition_images import hash_similarity, reference_image_hashes

log = logging.getLogger(__name__)

MAX_VISUAL_PRINTINGS = 8
# Details a photo cannot prove are asked, never guessed. Only "finish" is
# implemented; "edition" and "parallel" are reserved for the same mechanism.
CHOICE_KINDS = ("finish", "edition", "parallel")
STORAGE_PROVIDER_LABEL = "Storage catalogue"


def _printing_id(row) -> str:
    """Rows are grouped only when the source ID itself proves one printing."""
    finish, provider_id = row.get("finish"), row["provider_id"]
    if finish and provider_id.endswith(":" + finish):
        return provider_id[: -(len(finish) + 1)]
    return provider_id


def group_printings(rows, *, limit=r2_first_service.REFERENCE_LOOKUP_LIMIT) -> list[dict[str, Any]]:
    """One candidate per printing, carrying only that printing's own finishes."""
    groups: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        identity = (row["provider"], row["system_code"], row["language"], _printing_id(row),
                    row["set_id"], row["card_number"], row["name"])
        group = groups.get(identity)
        if group is None:
            group = groups[identity] = {
                "reference_candidate": True,
                "system_code": row["system_code"], "game": row.get("game"),
                "provider": row["provider"], "provider_id": identity[3],
                "language": row["language"], "name": row["name"],
                "set_id": row["set_id"], "set_name": row["set_name"],
                "card_number": row["card_number"], "rarity": row.get("rarity"),
                "release_date": row.get("release_date"),
                "source_manifest_sha256": row["source_manifest_sha256"],
                "source_attribution": row.get("source_attribution"),
                # Only an owner-approved picture source ever appears here
                # (Scryfall for Magic). Other games carry no picture.
                "image_url": row.get("image_url"), "image_source": row.get("image_source"),
                "options": [],
            }
        group["options"].append({"finish": row.get("finish"), "reference_key": row["key"],
                                 "provider_id": row["provider_id"], "catalogue_id": None})
    printings = list(groups.values())
    if len(rows) >= limit and len(printings) > 1:
        # The row cap may have cut the last printing's finish list short. A
        # partial list would hide a real finish, so that printing is left out.
        printings.pop()
    for printing in printings:
        printing["options"].sort(key=lambda option: (str(option["finish"] or ""), option["reference_key"]))
        printing["candidate_key"] = "r2:" + min(option["reference_key"] for option in printing["options"])
        finishes = [option["finish"] for option in printing["options"] if option["finish"]]
        printing["finishes"] = finishes
        printing["needs_choice"] = ["finish"] if len(printing["options"]) > 1 else []
    return printings


def storage_reference_available(system_code) -> bool:
    """Whether this game has a storage-file catalogue a scan may consult."""
    return system_code in r2_first_service.TCG_GAMES and r2_first_service.enabled()


async def r2_reference_candidates(connection, *, system_code, card_number="", set_code="",
                                  name="", errors: list | None = None) -> list[dict[str, Any]]:
    """Fifth evidence lookup: candidate printings from the storage-file catalogue.

    Returns [] for a game with no storage-file catalogue, when nothing printed
    was read, and on ANY storage problem (cold index, missing registry, corrupt
    file). A failure is reported in ``errors`` and never raised.
    """
    if not storage_reference_available(system_code):
        return []
    try:
        rows = await r2_first_service.reference_lookup(
            connection, system_code=system_code, card_number=card_number,
            set_code=set_code, name=name)
        return group_printings(rows)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # degrade: the scan continues on its other evidence
        log.warning("RECOGNITION_R2_REFERENCE_UNAVAILABLE type=%s system=%s",
                    type(exc).__name__, system_code)
        if errors is not None:
            errors.append({"provider": STORAGE_PROVIDER_LABEL, "reason": "STORAGE_CATALOGUE_UNAVAILABLE",
                           "retryable": True})
        return []


async def attach_catalogue_links(connection, printings) -> set:
    """Mark options a person already confirmed; returns their catalogue IDs.

    An exact primary-key read of at most REFERENCE_LOOKUP_LIMIT keys.
    """
    keys = sorted({option["reference_key"] for printing in printings for option in printing["options"]})
    if not keys:
        return set()
    rows = await connection.fetch(
        "select reference_key,catalogue_id from tcg_private.r2_first_catalogue_links "
        "where reference_key=any($1::text[])", keys[: r2_first_service.REFERENCE_LOOKUP_LIMIT])
    linked = {row["reference_key"]: row["catalogue_id"] for row in rows}
    for printing in printings:
        for option in printing["options"]:
            option["catalogue_id"] = linked.get(option["reference_key"])
    return set(linked.values())


async def attach_reference_visual_evidence(source_hashes, printings, *, max_candidates=MAX_VISUAL_PRINTINGS,
                                           errors: list | None = None) -> None:
    """Compare this scan with at most ``max_candidates`` approved pictures.

    Same dHash path as attach_provider_visual_evidence. The result only orders
    look-alike printings for the reviewer; it can never clear an identity gate.
    A picture host failure leaves the text candidate in place.
    """
    semaphore = asyncio.Semaphore(4)
    selected = [printing for printing in printings if printing.get("image_url")][:max(0, max_candidates)]
    selected_ids = {id(printing) for printing in selected}
    failed = 0

    async def one(printing):
        nonlocal failed
        try:
            async with semaphore:
                reference = await reference_image_hashes(str(printing["image_url"]))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("RECOGNITION_R2_REFERENCE_IMAGE_FAILED type=%s", type(exc).__name__)
            reference = None
        similarity = hash_similarity(source_hashes, reference) if reference else None
        if similarity is None:
            failed += 1
        printing["visual_similarity"] = similarity
        printing["visual_similarity_source"] = "remote_reference_image" if similarity is not None else None

    await asyncio.gather(*[one(printing) for printing in selected])
    for printing in printings:
        if id(printing) not in selected_ids:
            printing["visual_similarity"] = None
            printing["visual_similarity_source"] = None
    if failed and errors is not None:
        errors.append({"provider": "Scryfall", "reason": "REFERENCE_IMAGE_UNAVAILABLE",
                       "retryable": True, "count": failed})
