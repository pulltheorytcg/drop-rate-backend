"""One Cardmarket product must not price different printings (plan 24-F F1 step 2).

Exact version or no price (CLAUDE.md section 9). A Cardmarket product id may
price more than one of our cards only when they are

* the same printing in several languages (same number, finish and rarity),
* the two faces of one card (same language, set, number, finish and rarity;
  the provider ids differ only by the back-face ``_b`` suffix), or
* different finish fields of the product (normal and foil): different
  ``source_field`` values never form a group.

Any other share is wrong, and no card in the group shows that price. The one
exception is a card whose own stored link names it by exact number and name
(the CardTrader explicit-number link): if exactly one card in the group has
such a link, it keeps the price.

The rule is enforced at write time by the database trigger of migration
``20261204150000_cardmarket_shared_product_blocks.sql`` (same rules as below).
This module is the founder repair pass for what is already stored: a dry run
lists exactly which cards lose a shared price and which keep it; applying it
needs the confirm word, writes ``tcg.cardmarket_product_blocks`` and an audit
event per product, and withholds the price of the losing rows (quotes ``[]``,
no price). Nothing is deleted; old prices stay in the price history.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_business_founder
from .auth import AuthenticatedUser, require_user
from .db import user_connection

CONFIRM_WORD = "CLEAR WRONG SHARED PRICES"
PROVEN_BASIS = "CARDTRADER_EXPLICIT_NUMBER_AND_SINGLETON_CARDMARKET_ID"
BACK_FACE = re.compile(r"_b(\.png)?$")
EXAMPLES = 25

LANGUAGE_ONLY = "LANGUAGE_ONLY"
FACES_OF_ONE_CARD = "FACES_OF_ONE_CARD"
DIFFERENT_PRINTING = "DIFFERENT_PRINTING"


def face_root(provider_id: str | None) -> str:
    return BACK_FACE.sub(r"\1", str(provider_id or ""))


def share_allowed(a: dict, b: dict) -> bool:
    """Two cards that may take one product field's price (mirrors the SQL)."""
    if any(a.get(key) != b.get(key) for key in ("card_number", "finish", "rarity")):
        return False
    if a.get("language") != b.get("language"):
        return True
    # Two faces of one card: two different rows, exactly one of them the back face.
    pa, pb = str(a.get("provider_id") or ""), str(b.get("provider_id") or "")
    return (a.get("set_id") == b.get("set_id") and pa != pb
            and bool(BACK_FACE.search(pa)) != bool(BACK_FACE.search(pb)) and face_root(pa) == face_root(pb))


def kind_of(cards: list[dict]) -> str:
    """Why one product field is stored on these cards."""
    faces = False
    for i, a in enumerate(cards):
        for b in cards[i + 1:]:
            if not share_allowed(a, b):
                return DIFFERENT_PRINTING
            faces = faces or a.get("language") == b.get("language")
    return FACES_OF_ONE_CARD if faces else LANGUAGE_ONLY


def proves(quotes: Any, product_id: str, card: dict) -> bool:
    """The card's own stored link names it by exact number and name."""
    if not isinstance(quotes, list) or not quotes or not isinstance(quotes[0], dict):
        return False
    identity = quotes[0].get("reference_identity") or {}
    if identity.get("name") != card.get("name") or identity.get("card_number") != card.get("card_number"):
        return False
    first_basis = quotes[0].get("match_basis")
    return any(isinstance(q, dict) and str(q.get("product_id")) == product_id
               and (q.get("match_basis") or first_basis) == PROVEN_BASIS for q in quotes)


def card_key(card: dict) -> tuple:
    return (card["provider"], card["system_code"], card["language"], card["provider_id"])


def plan_reference_cards(rows: list[dict]) -> list[dict]:
    """Decide every wrongly shared product field from priced reference rows.

    Each row: provider, system_code, language, provider_id, name, set_id,
    card_number, finish, rarity, table ('market'|'catalogue'), quotes (list).
    Returns one decision per product field: kind, keep (card or None), clear
    (cards that lose the price) and the rows to withhold.
    """
    groups: dict[tuple, dict[tuple, dict]] = defaultdict(dict)
    holdings: dict[tuple, list[tuple]] = defaultdict(list)
    for row in rows:
        quotes = row.get("quotes") or []
        if not isinstance(quotes, list):
            continue
        card = {key: row.get(key) for key in ("provider", "system_code", "language", "provider_id",
                                              "name", "set_id", "card_number", "finish", "rarity")}
        for quote in quotes:
            if not isinstance(quote, dict) or "CARDMARKET" not in str(quote.get("source") or ""):
                continue
            product = str(quote.get("product_id") or "")
            if not product.isdigit() or int(product) <= 0:
                continue
            group = (row["system_code"], product, str(quote.get("source_field") or ""))
            entry = groups[group].setdefault(card_key(card), {**card, "proven": False})
            entry["proven"] = entry["proven"] or proves(quotes, product, card)
            holdings[group].append((card_key(card), row["table"]))
    decisions = []
    for (system, product, field), cards in sorted(groups.items()):
        if len(cards) < 2:
            continue
        kind = kind_of(list(cards.values()))
        if kind != DIFFERENT_PRINTING:
            continue
        proven = [key for key, card in cards.items() if card["proven"]]
        keep = proven[0] if len(proven) == 1 else None
        clear = sorted(key for key in cards if key != keep)
        decisions.append({
            "system_code": system, "cardmarket_product_id": product, "source_field": field, "kind": kind,
            "keep": cards[keep] if keep else None,
            "clear": [cards[key] for key in clear],
            "rows": sorted({(key, table) for key, table in holdings[(system, product, field)] if key != keep}),
        })
    return decisions


def plan_storage_guides(rows: list[dict]) -> list[dict]:
    """Storage-file games (Magic): any product field on two reference keys.

    Rows carry no printing details in the database, so nothing can tell them
    apart and none keeps the price.
    """
    groups: dict[tuple, set[str]] = defaultdict(set)
    for row in rows:
        product = str(row.get("cardmarket_product_id") or "")
        if product.isdigit() and int(product) > 0:
            groups[(row["system_code"], product, str(row.get("source_field") or ""))].add(row["reference_key"])
    return [{"system_code": system, "cardmarket_product_id": product, "source_field": field,
             "kind": DIFFERENT_PRINTING, "keep": None, "reference_keys": sorted(keys)}
            for (system, product, field), keys in sorted(groups.items()) if len(keys) > 1]


def summary(reference: list[dict], storage: list[dict]) -> dict:
    # Rows are withheld one at a time: a card kept by its exact-number link
    # keeps that row's price even when another (wrong) row of it is withheld.
    keep = {card_key(decision["keep"]) for decision in reference if decision["keep"]}
    lose = {card_key(card) for decision in reference for card in decision["clear"]} - keep
    by_system: dict[str, dict] = defaultdict(lambda: {"products": 0, "products_with_a_kept_card": 0,
                                                      "cards_lose_price": set(), "cards_keep_price": set()})
    for decision in reference:
        line = by_system[decision["system_code"]]
        line["products"] += 1
        line["products_with_a_kept_card"] += bool(decision["keep"])
        line["cards_lose_price"].update(card_key(c) for c in decision["clear"] if card_key(c) not in keep)
        if decision["keep"]:
            line["cards_keep_price"].add(card_key(decision["keep"]))
    for decision in storage:
        line = by_system[decision["system_code"]]
        line["products"] += 1
        line["cards_lose_price"].update(decision["reference_keys"])
    return {
        "products": len(reference) + len(storage),
        "cards_lose_price": len(lose) + len({k for d in storage for k in d["reference_keys"]}),
        "cards_keep_corrected_price": len(keep),
        "by_system": {system: {"products": line["products"],
                               "products_with_a_kept_card": line["products_with_a_kept_card"],
                               "cards_lose_price": len(line["cards_lose_price"]),
                               "cards_keep_price": len(line["cards_keep_price"])}
                      for system, line in sorted(by_system.items())},
    }


def _label(card: dict | None) -> str | None:
    if not card:
        return None
    return " · ".join(str(v) for v in (card.get("language"), card.get("name"), card.get("card_number"),
                                        card.get("rarity"), card.get("provider_id")) if v)


# ------------------------------------------------------------------ database

REFERENCE_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.name,r.set_id,
 r.card_number,r.finish,r.rarity,t.tbl as "table",t.quotes
from (select 'market' tbl,p.provider,p.system_code,p.language,p.provider_id,p.quotes
        from tcg.reference_market_prices p where p.market_value_minor is not null
      union all
      select 'catalogue',c.provider,c.system_code,c.language,c.provider_id,c.quotes
        from tcg.reference_catalogue_prices c where c.market_value_minor is not null) t
join tcg.reference_cards r using(provider,system_code,language,provider_id)
where jsonb_typeof(t.quotes)='array' and t.quotes::text like '%CARDMARKET%'"""

STORAGE_SQL = """select reference_key,system_code,cardmarket_product_id,
 coalesce(quotes->0->>'source_field','') as source_field
from tcg.r2_first_cardmarket_guides where expires_at>now()"""

BLOCK_SQL = """insert into tcg.cardmarket_product_blocks(system_code,cardmarket_product_id,source_field,
 keep_provider,keep_language,keep_provider_id,reason,cards,created_by)
values($1,$2,$3,$4,$5,$6,'REPAIR_PASS',$7::jsonb,$8) on conflict do nothing returning 1"""

WITHHOLD = {
    "market": """update tcg.reference_market_prices set quotes='[]'::jsonb,market_value_minor=null,
 market_value_high_minor=null,pricing_updated_at=null
 where (provider,system_code,language,provider_id)=($1,$2,$3,$4) and market_value_minor is not null
 """,
    "catalogue": """update tcg.reference_catalogue_prices set quotes='[]'::jsonb,market_value_minor=null,
 market_value_high_minor=null,pricing_updated_at=null
 where (provider,system_code,language,provider_id)=($1,$2,$3,$4) and market_value_minor is not null""",
}

EXPIRE_STORAGE_SQL = """update tcg.r2_first_cardmarket_guides
 set expires_at=greatest(observed_at+interval '1 second',least(expires_at,now()))
 where reference_key=any($1::text[]) and expires_at>now()"""

async def build_plan(connection) -> tuple[list[dict], list[dict]]:
    rows = []
    for row in await connection.fetch(REFERENCE_SQL):
        row = dict(row)
        if isinstance(row["quotes"], str):
            row["quotes"] = json.loads(row["quotes"])
        rows.append(row)
    storage = [dict(row) for row in await connection.fetch(STORAGE_SQL)]
    return plan_reference_cards(rows), plan_storage_guides(storage)


async def apply_plan(connection, reference: list[dict], storage: list[dict], *, actor: str) -> dict:
    """Write blocks (each one audited by its trigger) and withhold the losing rows. One transaction.

    The block row's ``cards`` keeps what was withheld (card and old price), so
    the audit event names every change; the price history keeps the old prices.
    """
    written = {"blocks": 0, "rows_withheld": 0, "storage_rows_expired": 0}
    async with connection.transaction():
        for decision in reference:
            keep = decision["keep"]
            withheld = []
            for (provider, system, language, provider_id), table in decision["rows"]:
                value = await connection.fetchval(
                    f"select market_value_minor from tcg.reference_{table}_prices "
                    "where (provider,system_code,language,provider_id)=($1,$2,$3,$4)",
                    provider, system, language, provider_id)
                withheld.append({"table": table, "language": language, "provider_id": provider_id,
                                 "market_value_minor": value})
            cards = [{"card": _label(c), "language": c["language"], "provider_id": c["provider_id"]}
                     for c in decision["clear"]]
            if await connection.fetchval(
                    BLOCK_SQL, decision["system_code"], decision["cardmarket_product_id"], decision["source_field"],
                    keep and keep["provider"], keep and keep["language"], keep and keep["provider_id"],
                    json.dumps([{"cleared": c} for c in cards] + [{"withheld": w} for w in withheld]),
                    actor):
                written["blocks"] += 1
            for (provider, system, language, provider_id), table in decision["rows"]:
                status = await connection.execute(WITHHOLD[table], provider, system, language, provider_id)
                written["rows_withheld"] += int(status.split()[-1])
        for decision in storage:
            if await connection.fetchval(
                    BLOCK_SQL, decision["system_code"], decision["cardmarket_product_id"], decision["source_field"],
                    None, None, None, json.dumps([{"reference_key": k} for k in decision["reference_keys"]]), actor):
                written["blocks"] += 1
            status = await connection.execute(EXPIRE_STORAGE_SQL, decision["reference_keys"])
            written["storage_rows_expired"] += int(status.split()[-1])
    return written


def report(reference: list[dict], storage: list[dict], *, examples: int = EXAMPLES) -> dict:
    return {
        "summary": summary(reference, storage),
        "products": [{"system_code": d["system_code"], "cardmarket_product_id": d["cardmarket_product_id"],
                      "source_field": d["source_field"], "keeps": _label(d["keep"]),
                      "loses": [_label(c) for c in d["clear"]]} for d in reference[:examples]]
                    + [{"system_code": d["system_code"], "cardmarket_product_id": d["cardmarket_product_id"],
                        "source_field": d["source_field"], "keeps": None, "loses": d["reference_keys"]}
                       for d in storage[:examples]],
        "cards_lose_price": sorted({_label(c) for d in reference for c in d["clear"]}
                                   - {_label(d["keep"]) for d in reference if d["keep"]}),
        "cards_keep_price": sorted({_label(d["keep"]) for d in reference if d["keep"]}),
    }


# ------------------------------------------------------------------ route

router = APIRouter(prefix="/api/v1/founder/catalogue", tags=["cardmarket-shared-products"])


class RepairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: bool = True
    confirm: str | None = Field(default=None, max_length=64)


@router.post("/cardmarket-shared-products/repair")
async def repair_shared_products(
    payload: RepairRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """Founder only. Dry run by default: lists exactly what would change."""
    if not payload.dry_run and payload.confirm != CONFIRM_WORD:
        raise HTTPException(422, f'To apply, send dry_run false and confirm "{CONFIRM_WORD}".')
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_business_founder(connection)
        reference, storage = await build_plan(connection)
        result = {"dry_run": payload.dry_run, **report(reference, storage)}
        if not payload.dry_run:
            result["written"] = await apply_plan(connection, reference, storage, actor=str(user.user_id))
    return jsonable_encoder(result)
