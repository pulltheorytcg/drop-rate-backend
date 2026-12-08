"""English One Piece promotion cards from Bandai's English card list, for what Punk Records lacks (7 Dec 2026).

The English "Bandai Official" source (reference_one_piece.official_feed) reads booster checklists
only. Bandai's English list also has the promotion cards (series 569901, 375 printings on 7 Dec
2026), and 15 of its promo numbers were in no library source (P-096 to P-100, P-110 to P-113, P-115,
P-117, P-119, P-135, P-155, P-157), so an English card with one of those numbers could not be found.

This reads that one page with the same checks as the booster checklists
(reference_one_piece.official_cards: the page's own count must equal the cards read, each picture
belongs to its number) and adds, as provider "Bandai Official", language English, only the printings
Punk Records does not already have. Punk Records uses Bandai's own printing ids, so a printing it
holds is skipped: two providers for one printing would turn a single library match into two. The
Japanese promotion cards came in the same way (one_piece_japanese_official, #1384).

Pictures are Bandai's card-list pictures (SAMPLE-marked, like every One Piece picture we hold).

Founder only:
    GET  /api/v1/founder/library/one-piece-english-promos/report   dry run: read, Punk Records has,
                                                                    to save, new. Changes nothing.
    POST /api/v1/founder/library/one-piece-english-promos/apply    {"confirm": "ADD_ONE_PIECE_ENGLISH_PROMOS"}
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .html_text import decode_entities
from .reference_feeds import ReferenceFeedError, ReferenceFeeds
from .reference_one_piece import official_cards
from .reference_public import Document
from .reference_library import _reference_image_url

SERIES = "569901"
SOURCE_URL = f"https://en.onepiece-cardgame.com/cardlist/?series={SERIES}"
PROVIDER = "Bandai Official"
SYSTEM = "ONE_PIECE_CARD_GAME"
LANGUAGE = "English"
CONFIRMATION = "ADD_ONE_PIECE_ENGLISH_PROMOS"
MAX_CARDS = 2000
PUNK_SQL = """select provider_id from tcg.reference_cards
where provider='Punk Records' and system_code='ONE_PIECE_CARD_GAME' and language='English'
  and provider_id = any($1::text[])"""
HERE_SQL = """select provider_id, set_id, name, card_number, finish, rarity, image_url, source_url, evidence
from tcg.reference_cards
where provider='Bandai Official' and system_code='ONE_PIECE_CARD_GAME' and language='English'
  and provider_id = any($1::text[])"""
# A row from a reviewed source (migrations 20261207040000/050000: Bandai's official English picture for
# a promo the checklist leaves out) is stronger than a checklist row: the checklist never saves over it.
STRONGER_DETAIL_LEVELS = frozenset({"OFFICIAL_PICTURE_ONLY"})


def record() -> dict[str, Any]:
    return {"provider": PROVIDER, "system_code": SYSTEM, "language": LANGUAGE, "set_id": SERIES,
            "name": "Promotion card", "release_date": None, "source_url": SOURCE_URL}


def promo_cards(content: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The promotion page's printings, checked like a booster checklist."""
    counts = [node.text() for node in Document(content).root.all("div", "countCol")]
    if len(counts) != 1 or not re.fullmatch(r"\d{1,4} results", counts[0].strip(), re.IGNORECASE):
        raise ReferenceFeedError("English promotion card count is missing")
    rec = {**record(), "declared_card_count": int(counts[0].split()[0])}
    if not 1 <= rec["declared_card_count"] <= MAX_CARDS:
        raise ReferenceFeedError("English promotion list exceeds card limit")
    return rec, official_cards(content, rec)


def _evidence(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    value = dict(value) if isinstance(value, dict) else {}
    value.pop("image_reference", None)  # kept by the save itself when the picture is unchanged
    return value


def would_change(existing: Mapping[str, Any], card: Mapping[str, Any], rec: Mapping[str, Any]) -> bool:
    """True when saving this card would change the stored row (as save_reference_set writes it)."""
    if (existing["set_id"] != rec["set_id"] or existing["name"] != decode_entities(card["name"])
            or existing["card_number"] != str(card["card_number"]) or existing["finish"] != card.get("finish")
            or existing["source_url"] != card["source_url"]):
        return True
    if card.get("rarity") is not None and card.get("rarity") != existing["rarity"]:
        return True
    image = _reference_image_url(card.get("image_url"))
    if image is not None and image != existing["image_url"]:
        return True
    return _evidence(existing["evidence"]) != _evidence(card.get("evidence"))


def stronger(existing: Mapping[str, Any]) -> bool:
    return _evidence(existing["evidence"]).get("detail_level") in STRONGER_DETAIL_LEVELS


async def plan(connection: Any, rec: dict[str, Any], cards: list[dict[str, Any]]) -> dict[str, Any]:
    """What a save would do. Only rows that would actually change are saved; a stronger row never."""
    ids = [card["provider_id"] for card in cards]
    punk = {str(r["provider_id"]) for r in await connection.fetch(PUNK_SQL, ids)} if ids else set()
    here = {str(r["provider_id"]): dict(r) for r in await connection.fetch(HERE_SQL, ids)} if ids else {}
    lacking = [card for card in cards if card["provider_id"] not in punk]
    new = [card for card in lacking if card["provider_id"] not in here]
    protected = [card for card in lacking if card["provider_id"] in here and stronger(here[card["provider_id"]])]
    changed = [card for card in lacking if card["provider_id"] in here and not stronger(here[card["provider_id"]])
               and would_change(here[card["provider_id"]], card, rec)]
    keep = new + changed
    return {"read": len(cards), "punk_records_has": len(cards) - len(lacking), "to_save": len(keep),
            "already_here": len(lacking) - len(new), "new": len(new), "changed": len(changed),
            "unchanged": len(lacking) - len(new) - len(changed) - len(protected), "kept_stronger": len(protected),
            "new_numbers": sorted({card["card_number"] for card in new}),
            "examples": [f"{c['provider_id']} {c['name']}" for c in keep[:10]], "keep": keep, "record": rec}


async def _read() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    feeds = ReferenceFeeds()
    try:
        return promo_cards(await feeds.get_text(SOURCE_URL))
    finally:
        await feeds.close()


router = APIRouter(prefix="/api/v1/founder/library/one-piece-english-promos", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


def _public(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in {"keep", "record"}}


@router.get("/report")
async def english_promos_report(request: Request,
                                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run. Changes nothing."""
    rec, cards = await _read()
    request_id = getattr(request.state, "request_id", None) or f"op-english-promos:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        result = await plan(connection, rec, cards)
    return {"mode": "DRY_RUN", **_public(result), "apply": {"confirm": CONFIRMATION},
            "note": "Nothing was changed. Apply saves the English promotion printings Punk Records lacks as "
                    "provider Bandai Official, language English (SAMPLE-marked Bandai pictures)."}


class PromosApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["ADD_ONE_PIECE_ENGLISH_PROMOS"]


@router.post("/apply")
async def english_promos_apply(payload: PromosApply, request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Save the printings Punk Records lacks, as one library set."""
    del payload
    from .reference_library import save_reference_set  # noqa: PLC0415
    rec, cards = await _read()
    request_id = getattr(request.state, "request_id", None) or f"op-english-promos-apply:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        before = await plan(connection, rec, cards)
        if before["keep"]:
            await save_reference_set(connection, before["record"], before["keep"])
        after = await plan(connection, rec, cards)
    return {"mode": "APPLIED", "saved": before["to_save"], "added": before["new"], "after": _public(after)}
