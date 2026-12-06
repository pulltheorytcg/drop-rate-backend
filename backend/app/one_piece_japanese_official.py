"""Japanese One Piece printings from Bandai's Japanese card list, for what Punk Records lacks (6 Dec 2026).

The library's Japanese One Piece printings come from Punk Records, which stops at OP-15, and some
Japanese promos are missing (for example P-159). Stock held 21 Japanese OP-16 cards and a P-159
with no library printing at their number. Bandai's Japanese card list
(www.onepiece-cardgame.com/cardlist/) has OP-16 onwards and the promotion cards, in the same page
layout as the English list the "Bandai Official" English source already reads
(reference_one_piece.official_cards).

This source adds, as provider "Bandai Official", language Japanese:
* booster series 550116 and later (OP-16 onwards) once released (the release date is read from each
  booster's own product page, "2026年11月21日[土]発売"; an unreleased booster is skipped);
* the promotion-card series 550901;
* only printings Punk Records does not already have. Punk Records uses Bandai's own printing ids
  (OP16-001, P-001_p2), so a printing it holds is skipped here: two providers for one printing
  would turn a single library match into two and stop that card linking by itself.

Pictures are Bandai's card-list pictures (SAMPLE-marked, like every One Piece picture we hold).
Names are Japanese, as on the card.

Founder only:
    GET  /api/v1/founder/library/one-piece-japanese/report   dry run: per series, printings read,
                                                              skipped as Punk Records', new, already here.
    POST /api/v1/founder/library/one-piece-japanese/apply    {"confirm": "ADD_ONE_PIECE_JAPANESE"}
"""
from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal
from urllib.parse import urljoin, urlparse
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .reference_feeds import ReferenceFeedError, ReferenceFeeds
from .reference_public import Document

HOST = "www.onepiece-cardgame.com"
INDEX = f"https://{HOST}/cardlist/"
PRODUCTS = f"https://{HOST}/products/"
PROVIDER = "Bandai Official"
SYSTEM = "ONE_PIECE_CARD_GAME"
LANGUAGE = "Japanese"
FIRST_BOOSTER = 550116  # OP-16: Punk Records' Japanese checklists stop at OP-15.
LAST_BOOSTER = 550199
PROMOTION_SERIES = "550901"
KNOWN_SERIES = f"{INDEX}?series={FIRST_BOOSTER}"
CONFIRMATION = "ADD_ONE_PIECE_JAPANESE"
MAX_CARDS = 2000
# "2026年5月30日[土]発売" in the page text, or "2026年8月22日 土 発売" in the alt text of the newer
# pages' date picture: read from the raw page so both are found.
_RELEASE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日[^<>\n\"]{0,8}?発売")
_NUMBER = re.compile(r"(?:[A-Z]+\d{2}|P)-\d{3}")
PUNK_SQL = """select provider_id from tcg.reference_cards
where provider='Punk Records' and system_code='ONE_PIECE_CARD_GAME' and language='Japanese'
  and provider_id = any($1::text[])"""
HERE_SQL = """select provider_id from tcg.reference_cards
where provider='Bandai Official' and system_code='ONE_PIECE_CARD_GAME' and language='Japanese'
  and provider_id = any($1::text[])"""


def release_code(label: str) -> str:
    codes = re.findall(r"【([A-Z0-9 -]+)】", label.upper())
    return re.sub(r"[ -]", "", codes[-1]) if codes else ""


def series_options(content: str) -> list[dict[str, str]]:
    """Booster series from OP-16 on, and the promotion cards, as listed in the series selector."""
    found: dict[str, dict[str, str]] = {}
    for option in Document(content).root.all("option"):
        sid = option.attrs.get("value") or ""
        if not sid.isdecimal():
            continue
        label = " ".join(Document(option.text()).root.text().split())
        if FIRST_BOOSTER <= int(sid) <= LAST_BOOSTER:
            code = release_code(label)
            if not re.fullmatch(r"OP\d{2}", code):
                raise ReferenceFeedError("Japanese booster series has no OP code: " + sid)
            found[sid] = {"set_id": sid, "name": label, "code": code}
        elif sid == PROMOTION_SERIES:
            found[sid] = {"set_id": sid, "name": label, "code": ""}
    if not any(int(sid) >= FIRST_BOOSTER and sid != PROMOTION_SERIES for sid in found):
        raise ReferenceFeedError("Japanese card list has no booster from OP-16 on")
    return [found[sid] for sid in sorted(found)]


def release_date(content: str) -> date:
    match = _RELEASE.search(content)
    if not match:
        raise ReferenceFeedError("Japanese product page has no release date")
    return date(int(match[1]), int(match[2]), int(match[3]))


_REFRESH = re.compile(r"""<meta[^>]+http-equiv=["']refresh["'][^>]*content=["'][^"']*url=([^"'>\s]+)""", re.IGNORECASE)


async def product_page(feeds: Any, url: str) -> str:
    """A booster's product page. Newer pages are a meta refresh to products/boosters/opNN/: follow
    one such refresh, on the same site under /products/ only."""
    content = await feeds.get_text(url)
    match = _REFRESH.search(content)
    if match and not _RELEASE.search(content):
        target = urlparse(urljoin(url, match[1]))
        if target.scheme != "https" or target.hostname != HOST or not target.path.startswith("/products/"):
            raise ReferenceFeedError("Japanese product page redirects off the product pages")
        content = await feeds.get_text(target.geturl())
    return content


def japanese_cards(content: str, record: dict[str, Any]) -> list[dict[str, Any]]:
    """Every printing on one Japanese checklist page; the page's own count must match."""
    root = Document(content).root
    counts = [node.text().strip() for node in root.all("div", "countCol")]
    if len(counts) != 1 or not re.fullmatch(r"\d{1,4}件HIT", counts[0]):
        raise ReferenceFeedError("Japanese checklist result count is missing")
    declared = int(counts[0].removesuffix("件HIT"))
    if not 1 <= declared <= MAX_CARDS:
        raise ReferenceFeedError("Japanese checklist exceeds card limit")
    entries = list(root.all("dl", "modalCol"))
    if len(entries) != declared:
        raise ReferenceFeedError("Japanese checklist count does not match the cards on the page")
    cards, seen = [], set()
    for card in entries:
        info_node = next(card.all("div", "infoCol"), None)
        info = [part.strip() for part in (info_node.text() if info_node else "").split("|")]
        if len(info) != 3 or not _NUMBER.fullmatch(info[0]):
            raise ReferenceFeedError("Japanese checklist identity is incomplete")
        number, rarity, card_type = info
        front = next(card.all("div", "frontCol"), None)
        img = next(front.all("img"), None) if front else None
        image = urljoin(record["source_url"], (img.attrs.get("data-src") or img.attrs.get("src", "")) if img else "")
        parsed = urlparse(image)
        printing = parsed.path.rsplit("/", 1)[-1].removesuffix(".png")
        if parsed.hostname != HOST or not re.fullmatch(re.escape(number) + r"(?:_[a-z]\d+)?", printing):
            raise ReferenceFeedError("Japanese printing image does not match its number")
        name_node = next(card.all("div", "cardName"), None)
        name = " ".join((name_node.text() if name_node else "").split())
        if not name:
            raise ReferenceFeedError("Japanese card name is missing")
        if printing in seen:
            continue  # the same printing listed twice on one page
        seen.add(printing)
        cards.append({
            "provider_id": printing, "card_number": number, "name": name, "rarity": rarity,
            "image_url": f"https://{HOST}{parsed.path}", "source_url": record["source_url"] + "#" + printing,
            "evidence": {"card_type": card_type.title(), "detail_level": "OFFICIAL_CHECKLIST",
                         "art_treatment": "Parallel" if "_p" in printing else "Base",
                         "printing_id": printing, "physical_finish_unresolved": True,
                         "picture_sample_marked": True}})
    return cards


async def japanese_feed(feeds: Any, *, today: date) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """(set record, printings) per released series. Reads everything before returning anything."""
    prepared = []
    for series in series_options(await feeds.get_text(KNOWN_SERIES)):
        released = None
        if series["code"]:
            released = release_date(await product_page(feeds, f"{PRODUCTS}{series['code'].lower()}.html"))
            if released > today:
                continue
        record = {"provider": PROVIDER, "system_code": SYSTEM, "language": LANGUAGE, "set_id": series["set_id"],
                  "name": series["name"], "release_date": released.isoformat() if released else None,
                  "source_url": f"{INDEX}?series={series['set_id']}"}
        prepared.append((record, japanese_cards(await feeds.get_text(record["source_url"]), record)))
    return prepared


async def plan(connection: Any, groups: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> dict[str, Any]:
    """Per series: printings read, skipped because Punk Records has them, new, and already here."""
    ids = [card["provider_id"] for _, cards in groups for card in cards]
    punk = {str(r["provider_id"]) for r in await connection.fetch(PUNK_SQL, ids)} if ids else set()
    here = {str(r["provider_id"]) for r in await connection.fetch(HERE_SQL, ids)} if ids else set()
    per_set, keep = [], []
    for record, cards in groups:
        own = [card for card in cards if card["provider_id"] not in punk]
        keep.append((record, own))
        per_set.append({"set_id": record["set_id"], "set": record["name"], "release_date": record["release_date"],
                        "read": len(cards), "punk_records_has": len(cards) - len(own),
                        "to_save": len(own), "already_here": sum(1 for c in own if c["provider_id"] in here),
                        "new": sum(1 for c in own if c["provider_id"] not in here),
                        "examples": [f"{c['provider_id']} {c['name']}" for c in own[:3]]})
    return {"read": len(ids), "punk_records_has": len(punk), "to_save": sum(s["to_save"] for s in per_set),
            "new": sum(s["new"] for s in per_set), "series": len(per_set), "per_set": per_set, "keep": keep}


router = APIRouter(prefix="/api/v1/founder/library/one-piece-japanese", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


async def _read() -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    feeds = ReferenceFeeds()
    try:
        return await japanese_feed(feeds, today=date.today())
    finally:
        await feeds.close()


@router.get("/report")
async def one_piece_japanese_report(request: Request,
                                    user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run. Changes nothing."""
    groups = await _read()
    request_id = getattr(request.state, "request_id", None) or f"op-japanese:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        counts = await plan(connection, groups)
    counts.pop("keep")
    return {"mode": "DRY_RUN", **counts, "apply": {"confirm": CONFIRMATION},
            "note": "Nothing was changed. Apply saves the printings Punk Records lacks as provider Bandai Official, "
                    "language Japanese (Japanese names, SAMPLE-marked Bandai pictures)."}


class JapaneseApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["ADD_ONE_PIECE_JAPANESE"]


@router.post("/apply")
async def one_piece_japanese_apply(payload: JapaneseApply, request: Request,
                                   user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Save each series (only the printings Punk Records lacks), one set at a time."""
    del payload
    from .reference_library import save_reference_set  # noqa: PLC0415
    groups = await _read()
    request_id = getattr(request.state, "request_id", None) or f"op-japanese-apply:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        before = await plan(connection, groups)
        for record, cards in before["keep"]:
            if cards:
                await save_reference_set(connection, record, cards)
        after = await plan(connection, groups)
    after.pop("keep")
    return {"mode": "APPLIED", "saved": before["to_save"], "added": before["new"], **{"after": after}}
