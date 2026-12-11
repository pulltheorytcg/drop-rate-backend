"""Held One Piece cards waiting for a version pick, with labelled choices (Plan 28 stage 1, A1; 11 Dec 2026).

About 56 One Piece cards that sellers hold have no checked printing link because several library
printings share their number (base, parallel, reprint, promo). A founder links them with the
existing tools (``catalogue_library_links.py``: printing questions). This report lists them, each
with every candidate printing and the label ``printing_labels`` works out on read (TEXT, PICTURE,
SAME_ART or UNCLEAR, with its evidence), so the pick is quick and the look-alikes are named.

Read only: nothing is linked, set or stored. The language is the catalogue's; where that is blank,
the held copies' single recorded language is used and said so (setting it needs the owner's yes,
Plan 28 one-page summary). Both library providers (Punk Records and Bandai Official) are shown:
one physical printing can appear in each.

Founders only, behind ``TCG_PRINTING_LABELS_ENABLED`` (the labels' own switch, default off):
GET /api/v1/founder/library/printing-labels/held-choices
"""
from __future__ import annotations

from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from . import printing_labels
from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

MAX_PRODUCTS = 200

HELD_CHOICES_SQL = """
with held as (
    select p.id, p.name, p.set_name, p.variant, btrim(p.card_number) as card_number,
           nullif(btrim(p.language), '') as catalogue_language,
           count(i.id)::int as copies,
           array_agg(distinct nullif(btrim(i.language), '')) filter (where nullif(btrim(i.language), '') is not null)
             as copy_languages
    from tcg.catalogue_products p
    join tcg.inventory_items i on i.catalogue_id = p.id and i.status not in ('WITHDRAWN', 'SOLD')
    where p.product_type = 'CARD' and p.game = 'One Piece' and coalesce(btrim(p.card_number), '') <> ''
      and not exists (select 1 from tcg.provider_catalogue_mappings m
                      where m.catalogue_id = p.id and m.match_status = 'VERIFIED')
    group by p.id
), wanted as (
    select h.*,
           coalesce(h.catalogue_language,
                    case when cardinality(h.copy_languages) = 1 then h.copy_languages[1] end) as language,
           case when h.catalogue_language is not null then 'catalogue'
                when cardinality(h.copy_languages) = 1 then 'held copies' end as language_source
    from held h
)
select w.id::text as catalogue_id, w.name, w.set_name, w.variant, w.card_number, w.language, w.language_source,
       w.copies, r.provider, r.system_code, r.language as printing_language, r.provider_id, r.image_url,
       s.name as printing_set
from wanted w
join tcg.reference_cards r
  on r.system_code = 'ONE_PIECE_CARD_GAME' and upper(r.card_number) = upper(w.card_number) and r.language = w.language
left join tcg.reference_sets s
  on (s.provider, s.system_code, s.language, s.set_id) = (r.provider, r.system_code, r.language, r.set_id)
where r.provider_id !~ '_b([.]png)?$'
order by w.card_number, w.id, r.provider, r.provider_id
"""


def choices(rows: list[dict[str, Any]], labels: dict[tuple, dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per held card with more than one candidate printing, its options labelled."""
    cards: dict[str, dict[str, Any]] = {}
    for row in rows:
        card = cards.setdefault(row["catalogue_id"], {
            "catalogue_id": row["catalogue_id"], "name": row["name"], "set_name": row["set_name"],
            "variant": row["variant"], "card_number": row["card_number"], "language": row["language"],
            "language_source": row["language_source"], "copies": row["copies"], "options": []})
        label = labels.get((row["provider"], row["system_code"], row["printing_language"], row["provider_id"])) or {}
        card["options"].append({
            "provider": row["provider"], "provider_id": row["provider_id"], "set": row["printing_set"],
            "image_url": row["image_url"], "label": label.get("label"), "class": label.get("class"),
            "evidence": label.get("evidence") or [], "same_art_as": label.get("same_art_as") or []})
    out = []
    for card in cards.values():
        per_provider: dict[str, int] = {}
        for option in card["options"]:
            per_provider[option["provider"]] = per_provider.get(option["provider"], 0) + 1
        # Several printings means several within one provider; the same printing in two sources is not a choice.
        if max(per_provider.values()) > 1:
            card["look_alikes"] = sum(1 for o in card["options"] if o["class"] in ("SAME_ART", "UNCLEAR"))
            out.append(card)
    return out


def summary(cards: list[dict[str, Any]]) -> dict[str, Any]:
    classes: dict[str, int] = {}
    for card in cards:
        for option in card["options"]:
            key = option["class"] or "NO_LABEL"
            classes[key] = classes.get(key, 0) + 1
    return {"cards": len(cards), "copies": sum(c["copies"] for c in cards),
            "language_from_held_copies": sum(1 for c in cards if c["language_source"] == "held copies"),
            "cards_with_look_alikes": sum(1 for c in cards if c["look_alikes"]),
            "options_by_class": classes}


router = APIRouter(prefix="/api/v1/founder/library/printing-labels", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/held-choices")
async def held_choices(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: held One Piece cards needing a version pick, each option labelled."""
    if not printing_labels.enabled():
        raise HTTPException(404, "Printing labels are switched off")
    async with user_connection(request.app.state.db_pool, user.user_id, f"printing-choices:{uuid4()}",
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(HELD_CHOICES_SQL)]
        keys = {(r["provider"], r["system_code"], r["printing_language"], r["provider_id"]) for r in rows}
        labels = await printing_labels.labels_for(connection, sorted(keys))
    cards = choices(rows, labels)
    return {"mode": "READ_ONLY", "summary": summary(cards), "cards": cards[:MAX_PRODUCTS],
            "note": "Nothing was changed. Link with the founder printing questions "
                    "(catalogue_library_links). A language taken from the held copies is not yet set on the "
                    "catalogue: that needs the owner's yes."}
