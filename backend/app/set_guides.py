"""Plan 30 part 2 item 1 / Plan 31 engine 1: a guide on every set page, built from our own data.

Each night the card-pages job hands every set (its cards, their UK prices and our stock) to
``build_guide``. The guide is template text with real numbers, no AI-written filler:

* what the set is: game, language, release date where our library holds it, card count;
* what it costs: how many cards have a UK price, the middle price, the cost of one copy of every
  priced card, how many are worth £10 or more, and where the prices come from (eBay UK asking
  from 3+ sellers, else Cardmarket);
* the cheapest priced cards (an easy way into the set) and the average by rarity;
* what we have in stock;
* this week's biggest movers, once a week of price marks exists (``price_marks``).

It is written to the set page's ``guide`` field (JSON) and rendered by the theme's set page.
Nothing here reaches Shopify itself; ``card_pages.run_pass`` writes the field with the page.
"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from . import card_pages as cp

CHEAPEST = 8
MOVERS = 5
MOVE_MIN_PCT = 5.0
MOVE_MIN_MINOR = 25  # a 2p wobble on a £0.30 card is not a move
GUIDE_VERSION = 1


def _p(minor: int) -> float:
    return round(minor / 100, 2)


def _row(card: Mapping[str, Any], handles: Mapping[str, str]) -> dict[str, Any]:
    label = cp.printing_label(card["provider_id"])
    return {"t": card["name_en"] + (f" ({label})" if label else ""), "n": card["number"],
            "r": cp.rarity_words(card.get("rarity")),
            "p": _p(card["price"]["market_value_minor"]) if (card.get("price") or {}).get("market_value_minor") else None,
            "h": handles.get(card["key"])}


def _minor(card: Mapping[str, Any]) -> int | None:
    value = (card.get("price") or {}).get("market_value_minor")
    return value if isinstance(value, int) and value > 0 else None


LOW_RARITIES = {"Common", "Uncommon", ""}
COVERED_SHARE = 0.8  # the rarer cards count as priced when at least 80% of them have a UK price


def coverage(cards: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """How much of a set has a UK price, and whether its rarer cards do.

    Lead decision 14 Dec 2026: a set's average or total is shown as the set's only when its higher
    rarities are priced; otherwise it is labelled "the cards with a price" with how many it covers.
    (13 Dec: OP-01 read £0.11 a card because no Leader, Super Rare or Secret Rare had a price.)
    """
    cards = list(cards)
    rare = [c for c in cards if cp.rarity_words(c.get("rarity")) not in LOW_RARITIES]
    rare_priced = sum(1 for c in rare if _minor(c))
    priced = sum(1 for c in cards if _minor(c))
    return {"cards": len(cards), "priced": priced, "rare": len(rare), "rare_priced": rare_priced,
            "covered": not rare or rare_priced >= COVERED_SHARE * len(rare),
            "pct": round(priced / len(cards) * 100) if cards else 0}


def movers(cards: Iterable[Mapping[str, Any]], before: Mapping[str, int],
           handles: Mapping[str, str]) -> tuple[list[dict], list[dict]]:
    """(risers, fallers) over the last week: at least 5% and 25p, biggest percentage first."""
    moves = []
    for card in cards:
        now_minor, then_minor = _minor(card), before.get(card["key"])
        if not now_minor or not then_minor or now_minor == then_minor:
            continue
        change = now_minor - then_minor
        pct = change / then_minor * 100
        if abs(pct) < MOVE_MIN_PCT or abs(change) < MOVE_MIN_MINOR:
            continue
        moves.append({**_row(card, handles), "from": _p(then_minor), "pct": round(pct, 1)})
    risers = sorted((m for m in moves if m["pct"] > 0), key=lambda m: (-m["pct"], m["t"]))[:MOVERS]
    fallers = sorted((m for m in moves if m["pct"] < 0), key=lambda m: (m["pct"], m["t"]))[:MOVERS]
    return risers, fallers


def build_guide(card_set: Mapping[str, Any], cards: list[Mapping[str, Any]], *,
                handles: Mapping[str, str], before: Mapping[str, int] | None = None,
                has_week: bool = False, now: datetime) -> dict[str, Any]:
    """The set guide: short paragraphs of plain facts plus the tables the page shows."""
    title = cp.set_title(card_set["name_en"])
    language = card_set["language"]
    game = cp.GAME_NAMES.get(card_set["system_code"], card_set["system_code"])
    priced = [c for c in cards if _minor(c)]
    values = sorted(_minor(c) for c in priced)
    stock = list(dict.fromkeys(gid for c in cards for gid in (c.get("stock") or [])))
    release = card_set.get("release_date")
    released = f", released {release.day} {release:%B %Y}" if hasattr(release, "strftime") else ""
    article = "an" if language[:1].upper() in "AEIOU" else "a"
    paragraphs = [f"{title} is {article} {language} {game} set{released}. Our card list holds "
                  f"{len(cards)} {'printing' if len(cards) == 1 else 'printings'} from it, "
                  f"{len(priced)} with a current UK price."]
    ebay = sum(1 for c in priced if (c.get("price") or {}).get("source") == "EBAY_ASKING")
    if values:
        median = int(statistics.median(values))
        over_ten = sum(1 for v in values if v >= 1000)
        cover = coverage(cards)
        worth = (f", and {over_ten} {'card is' if over_ten == 1 else 'cards are'} worth £10 or more." if over_ten
                 else "; none is worth £10 or more right now.")
        if cover["covered"]:
            paragraphs.append(
                f"The middle price is {cp.money(median)}. One copy of every priced card comes to about "
                f"{cp.money(sum(values))} at today's UK prices" + worth)
        else:
            missing = cover["rare"] - cover["rare_priced"]
            paragraphs.append(
                f"Among the cards with a price ({len(priced)} of {len(cards)}, {cover['pct']}% of the set), the middle "
                f"price is {cp.money(median)} and one copy of each comes to about {cp.money(sum(values))}" + worth
                + f" {missing} of the set's {cover['rare']} rarer {'card' if cover['rare'] == 1 else 'cards'} "
                f"{'has' if missing == 1 else 'have'} no UK price yet, so these figures "
                f"understate the set.")
        top = max(priced, key=_minor)
        if ebay == 0:
            basis = (f"All {len(priced)} prices are the Cardmarket guide in pounds; no card has three or more "
                     f"UK eBay sellers yet.") if len(priced) > 1 else "The price is the Cardmarket guide in pounds."
        elif ebay == len(priced):
            basis = (f"All {len(priced)} prices are the middle of UK eBay asking prices from three or more sellers."
                     if len(priced) > 1 else "The price is the middle of UK eBay asking prices from three or more sellers.")
        else:
            cm = len(priced) - ebay
            basis = (f"{ebay} of the prices {'is' if ebay == 1 else 'are'} the middle of UK eBay asking prices "
                     f"from three or more sellers; {cm} {'is' if cm == 1 else 'are'} the Cardmarket guide in pounds.")
        paragraphs.append(f"The most valuable card is {top['name_en']} {top['number']} at {cp.money(_minor(top))}. {basis}")
    else:
        paragraphs.append("We don't have enough UK price evidence for any card in this set yet.")
    paragraphs.append(f"We have {len(stock)} {'card' if len(stock) == 1 else 'cards'} from this set in stock."
                      if stock else "We have no cards from this set in stock right now.")
    rarities: dict[str, list[int]] = {}
    counts: dict[str, int] = {}
    for card in cards:
        word = cp.rarity_words(card.get("rarity")) or "Other"
        counts[word] = counts.get(word, 0) + 1
        if _minor(card):
            rarities.setdefault(word, []).append(_minor(card))
    rarity_rows = sorted(({"r": word, "n": counts[word], "priced": len(rarities.get(word, [])),
                           "avg": _p(int(sum(rarities[word]) / len(rarities[word]))) if rarities.get(word) else None}
                          for word in counts), key=lambda r: -(r["avg"] or 0)) if priced else []
    cheapest = sorted(priced, key=lambda c: (_minor(c), c["number"]))[:CHEAPEST]
    risers, fallers = movers(cards, before or {}, handles) if has_week else ([], [])
    if has_week:
        paragraphs.append(
            f"Over the last 7 days {len(risers)} {'card' if len(risers) == 1 else 'cards'} rose and "
            f"{len(fallers)} fell by 5% or more."
            if (risers or fallers) else "No card in this set moved by 5% or more over the last 7 days.")
    return {"v": GUIDE_VERSION, "paragraphs": paragraphs, "cheapest": [_row(c, handles) for c in cheapest],
            "rarities": rarity_rows, "risers": risers, "fallers": fallers, "has_week": has_week,
            "stock": len(stock), "priced": len(priced), "cards": len(cards),
            "total": _p(sum(values)) if values else None, "covered": coverage(cards)["covered"],
            "updated": now.date().isoformat()}


def with_guide(fields: Mapping[str, Any], guide: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """The set page's fields with ``guide`` added and the digest recomputed over everything."""
    import json
    base = {k: v for k, v in fields.items() if k not in {"data_digest", "refreshed_at"}}
    stable = {k: v for k, v in guide.items() if k != "updated"}  # the date alone never forces a rewrite
    base["guide"] = json.dumps({**stable, "updated": guide.get("updated")}, ensure_ascii=False)
    digest_fields = {**base, "guide": json.dumps(stable, ensure_ascii=False, sort_keys=True)}
    result = cp._with_digest(digest_fields, now)
    result["guide"] = base["guide"]
    return result


async def prepare(pool: Any, actor_user_id: Any, cards: list[Mapping[str, Any]], *, now: datetime,
                  counts: dict[str, Any]) -> dict[str, Any]:
    """Record tonight's price marks and read each card's price a week ago (for the movers).

    Never stops the pages: if the marks cannot be written or read, guides are built without movers.
    """
    from . import price_marks
    today = now.date()
    handles = {c["key"]: cp.card_handle(c) for c in cards}
    titles = {c["key"]: cp.card_title(c) for c in cards}
    set_names = {c["key"]: cp.set_title(c["set_name_en"]) for c in cards}
    before: dict[str, int] = {}
    has_week = False
    try:
        counts["price_marks_written"] = await price_marks.record(
            pool, actor_user_id, price_marks.marks_from_cards(cards, handles, titles, set_names), on=today)
        ranges = await price_marks.ranges(pool, actor_user_id)
        for system_code in sorted({c["system_code"] for c in cards}):
            first_on = (ranges.get(system_code) or (None, None))[0]
            if first_on and (today - first_on).days >= 7:
                has_week = True
                rows = await price_marks.between(pool, actor_user_id, system_code,
                                                 today - timedelta(days=7), today)
                before.update(price_marks.week_ago(rows, today))
    except Exception as exc:  # noqa: BLE001 - guides go out without movers rather than not at all
        counts["price_marks_error"] = type(exc).__name__
        import logging
        logging.getLogger(__name__).warning("SET_GUIDES_MARKS_FAILED type=%s", type(exc).__name__)
        has_week = False
    sets: dict[tuple[str, str], list] = {}
    for card in cards:
        sets.setdefault((card["system_code"], set_names[card["key"]]), []).append(card)
    return {"before": before, "has_week": has_week,
            "coverage": {key: coverage(members) for key, members in sets.items()}}


def guided_fields(fields: Mapping[str, Any], card_set: Mapping[str, Any], *, handles: Mapping[str, str],
                  marks: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """``card_pages.set_fields`` output plus this set's guide."""
    marks = marks or {}
    guide = build_guide(card_set, card_set["cards"], handles=handles, before=marks.get("before"),
                        has_week=bool(marks.get("has_week")), now=now)
    return with_guide(fields, guide, now=now)
