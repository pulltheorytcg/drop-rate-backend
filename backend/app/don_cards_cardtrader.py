"""One Piece DON!! cards in the card library, from CardTrader (handover item 5, 6 Dec 2026).

Scans of DON!! cards are only offered DON!! rows (#1335), but the library held none, so every
DON!! scan ended with "nothing matched". This adds CardTrader's One Piece DON!! blueprints (each
printing with its picture) to tcg.reference_cards as provider 'CardTrader', rarity 'DON!!', through
the same save every library feed uses (reference_library.save_reference_set).

Founder only:
    GET  /api/v1/founder/library/don-cards/report   dry run: DON!! blueprints per CardTrader set and
                                                     how many are already in the library. Changes nothing.
    POST /api/v1/founder/library/don-cards/apply    {"confirm": "ADD_DON_CARDS"}: saves them.
Uses the existing TCG_CARDTRADER_API_TOKEN (CardTrader's free API; no new spend): one call for the
games, one for the expansions, one per One Piece expansion, a quarter of a second apart.
"""
from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from datetime import date
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .cardtrader_recognition import _cardtrader_image_url, _property_value
from .db import user_connection

SYSTEM = "ONE_PIECE_CARD_GAME"
PROVIDER = "CardTrader"
DON_RARITY = "DON!!"
MAX_EXPANSIONS = 400
MAX_BLUEPRINTS = 10000
PAUSE_S = 0.25
CONFIRMATION = "ADD_DON_CARDS"
LANGUAGES = {"en": "English", "ja": "Japanese", "jp": "Japanese", "zh": "Chinese", "ko": "Korean",
             "fr": "French", "de": "German", "it": "Italian", "es": "Spanish"}
_DON_NAME = re.compile(r"^\s*don\s*!!", re.IGNORECASE)
EXISTING_SQL = """
select provider_id from tcg.reference_cards
where provider = 'CardTrader' and system_code = 'ONE_PIECE_CARD_GAME' and provider_id = any($1::text[])
"""


def is_one_piece(game: dict[str, Any]) -> bool:
    text = " ".join(str(game.get(key) or "") for key in ("name", "display_name")).casefold()
    return "one piece" in text


# CardTrader's One Piece blueprints carry no language: on CardTrader the language is chosen per
# copy for sale, so one blueprint (one DON!! design) stands for every language it was printed in.
# Such rows are saved as language 'Unknown', which the scanner already offers for any scan language
# (reference_library.reference_candidates: language in (scan language, 'Unknown')) and which a
# seller's stock never takes over (one-tap selling asks for the card's language). A set CardTrader
# names as one language's own release (for example "Chinese Exclusives") gets that language, so its
# DON!! cards are only offered to scans read in that language.
SET_LANGUAGE_WORDS = (("chinese", "Chinese"), ("japanese", "Japanese"), ("korean", "Korean"))


def set_language(expansion: dict[str, Any]) -> str:
    """The language a CardTrader set's own name gives it, or 'Unknown'."""
    words = " " + re.sub(r"[^a-z]+", " ", str(expansion.get("name") or "").casefold()) + " "
    found = {language for word, language in SET_LANGUAGE_WORDS if f" {word} " in words}
    return next(iter(found)) if len(found) == 1 else "Unknown"


def don_row(blueprint: dict[str, Any], expansion: dict[str, Any]) -> dict[str, Any] | None:
    """A library row for one DON!! blueprint, or None when the blueprint is not a DON!! card."""
    name = " ".join(str(blueprint.get("name") or "").split())
    provider_id = str(blueprint.get("id") or "")
    if not _DON_NAME.match(name) or not provider_id.isdecimal() or len(name) > 200:
        return None
    if str(blueprint.get("expansion_id", expansion["id"])) != str(expansion["id"]):
        return None
    version = " ".join(str(blueprint.get("version") or "").split())
    if version and version.casefold() not in name.casefold():
        name = f"{name} ({version})"
    language = LANGUAGES.get(str(_property_value(blueprint, "one_piece_language", "language") or "").casefold(),
                             "Unknown") or "Unknown"
    if language == "Unknown":
        language = set_language(expansion)
    return {"provider_id": provider_id, "language": language, "name": name[:300], "card_number": "",
            "rarity": DON_RARITY, "finish": version or None,
            "image_url": _cardtrader_image_url(blueprint.get("image_url")),
            "source_url": f"https://api.cardtrader.com/api/v2/blueprints/export?expansion_id={expansion['id']}",
            "evidence": {"card_type": "DON!!", "expansion_id": expansion["id"], "provider_version": version,
                         "category_id": blueprint.get("category_id"), "retrieval_only": True,
                         "exact_printing_verified": False}}


async def don_feed(client: Any):
    """(set record, rows) per CardTrader One Piece expansion and language that has DON!! cards."""
    games = await client.list_games()
    game_ids = {str(g["id"]) for g in games if is_one_piece(g) and str(g.get("id", "")).isdecimal()}
    if not game_ids:
        raise ValueError("CardTrader returned no One Piece game")
    expansions = [e for e in await client.list_expansions()
                  if str(e.get("game_id")) in game_ids and str(e.get("id", "")).isdecimal()]
    if len(expansions) > MAX_EXPANSIONS:
        raise ValueError("One Piece expansion list exceeds limit")
    for expansion in sorted(expansions, key=lambda e: int(e["id"])):
        await asyncio.sleep(PAUSE_S)
        blueprints = await client.list_blueprints(expansion_id=int(expansion["id"]))
        if len(blueprints) > MAX_BLUEPRINTS:
            raise ValueError("Blueprint list exceeds limit")
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for blueprint in blueprints:
            row = don_row(blueprint, expansion)
            if row:
                groups[row["language"]].append(row)
        released = expansion.get("released_at") or expansion.get("release_date")
        try:
            released = date.fromisoformat(str(released)[:10]).isoformat() if released else None
        except ValueError:
            released = None
        for language, rows in sorted(groups.items()):
            yield {"provider": PROVIDER, "system_code": SYSTEM, "language": language,
                   "set_id": str(expansion["id"]), "name": str(expansion.get("name") or expansion["id"]),
                   "release_date": released, "source_url": rows[0]["source_url"]}, rows


def _client() -> Any:
    from .cardtrader_client import CardTraderClient  # noqa: PLC0415
    from .settings import get_settings  # noqa: PLC0415
    token = get_settings().cardtrader_api_token
    if not token:
        raise HTTPException(status_code=503, detail="CardTrader is not configured (TCG_CARDTRADER_API_TOKEN)")
    return CardTraderClient(api_token=token)


async def collect(client: Any) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    return [(record, rows) async for record, rows in don_feed(client)]


async def report(connection: Any, groups: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> dict[str, Any]:
    ids = [row["provider_id"] for _, rows in groups for row in rows]
    existing = {str(r["provider_id"]) for r in await connection.fetch(EXISTING_SQL, ids)} if ids else set()
    sets = []
    for record, rows in groups:
        already = sum(1 for row in rows if row["provider_id"] in existing)
        sets.append({"set_id": record["set_id"], "set": record["name"], "language": record["language"],
                     "release_date": record["release_date"], "don_cards": len(rows), "already_in_library": already,
                     "new": len(rows) - already, "with_picture": sum(1 for row in rows if row["image_url"]),
                     "examples": [row["name"] for row in rows[:3]]})
    by_language = Counter()
    for entry in sets:
        by_language[entry["language"]] += entry["don_cards"]
    return {"don_cards": len(ids), "already_in_library": len(existing), "new": len(ids) - len(existing),
            "sets": len(sets), "by_language": dict(by_language), "per_set": sets}


router = APIRouter(prefix="/api/v1/founder/library/don-cards", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/report")
async def don_cards_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: CardTrader's One Piece DON!! cards per set, and how many the library already has."""
    groups = await collect(_client())
    request_id = getattr(request.state, "request_id", None) or f"don-cards:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        counts = await report(connection, groups)
    return {"mode": "DRY_RUN", **counts, "apply": {"confirm": CONFIRMATION},
            "note": "Nothing was changed. Apply adds or refreshes these rows as provider CardTrader, rarity DON!!."}


class DonApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["ADD_DON_CARDS"]


@router.post("/apply")
async def don_cards_apply(payload: DonApply, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Save the DON!! cards (one set at a time, each in its own transaction). Library rows only."""
    del payload
    from .reference_library import save_reference_set  # noqa: PLC0415
    groups = await collect(_client())
    request_id = getattr(request.state, "request_id", None) or f"don-cards-apply:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        before = await report(connection, groups)
        for record, rows in groups:
            await save_reference_set(connection, record, rows)
        after = await report(connection, groups)
    return {"mode": "APPLIED", "saved": before["don_cards"], "added": before["new"],
            "now_in_library": after["already_in_library"], "per_set": after["per_set"]}
