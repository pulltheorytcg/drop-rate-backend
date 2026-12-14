"""Plan 31: the store blog, written from our own data, one post per real event.

Posts go to the Shopify blog ``/blogs/uk-card-prices`` and are made from templates with real
figures (no AI text, no per-run cost). Each post is written once and never rewritten:

* **New set:** a set joins our card pages with a release date in the last ``NEW_SET_DAYS``
  days. What is in it, its top cards and UK prices, average price by rarity, what we have in
  stock, linked to the set guide and the card pages.
* **UK price movers (weekly, per game):** once a game has 7+ days of price marks, the cards
  that rose or fell most over the last 7 days, linked to their card pages and to our stock.
* **Most wanted this week:** the top of the wanted list (``tcg_private.wanted_cards``), only
  cards that have a card page.

Every post has a thin-data check: nothing is published unless it has enough real cards with
real prices to be useful. Weekly posts are keyed by ISO week, so each appears once a week at
most; a new set is posted once. A cap per night stops bursts. Article structured data comes
from the theme (``{{ article | structured_data }}`` in ``main-blog-post``).

Off switch: ``TCG_STORE_BLOG_ENABLED`` (default off). Runs in its own loop, 5 minutes after each
start and then daily: it only reads the card batch and the pages that exist (a minute or two), so
frequent deploys cannot keep it from finishing the way they cut short the hour-long card-pages pass.
Writes only new articles and one blog metafield; never deletes.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Iterable, Mapping
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from . import card_pages as cp
from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user

log = logging.getLogger(__name__)

SETTING = "TCG_STORE_BLOG_ENABLED"
BLOG_HANDLE = "uk-card-prices"
BLOG_TITLE = "UK card prices and guides"
KNOWN_NAMESPACE, KNOWN_KEY = "drop_rate", "blog_known_sets"
AUTHOR = "Drop Rate"
STORE = "https://droprate.co.uk"
WANTED_PAGE = "https://app.droprate.co.uk/wanted"

MAX_POSTS_PER_PASS = 3
NEW_SET_DAYS = 120
NEW_SET_MIN_PRICED = 20
NEW_SET_MIN_OVER_POUND = 5
TOP_CARDS = 10
STOCK_LINKS = 12
MOVERS_MIN_DAYS = 7
MOVERS_MIN_COMPARED = 100
MOVERS_MIN_MOVES = 6
MOVERS_SHOWN = 10
MOVE_MIN_PCT = 5.0
MOVE_MIN_MINOR = 25
MOVE_MIN_PRICE_MINOR = 100          # a card under £1 at both ends is not news
WANTED_MIN_CARDS = 8
WANTED_REPEATED = 2      # a want, page view or sell-out seen this many times is repeated demand
WANTED_PRICE_RISE_PCT = 10
WANTED_SHOWN = 20
RULE = ("Our UK price is the middle of current UK eBay asking prices when three or more sellers list the "
        "card; otherwise it is the Cardmarket guide converted to pounds.")
GAME_SHORT = {"ONE_PIECE_CARD_GAME": "One Piece", "POKEMON_TCG": "Pokémon"}


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


# --- Small helpers (pure) -------------------------------------------------------------

def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def game_short(system_code: str) -> str:
    return GAME_SHORT.get(system_code) or cp.GAME_NAMES.get(system_code) or system_code.replace("_", " ").title()


def minor_of(card: Mapping[str, Any]) -> int | None:
    value = (card.get("price") or {}).get("market_value_minor")
    return value if isinstance(value, int) and value > 0 else None


def week_key(today: date) -> tuple[int, int]:
    year, week, _ = today.isocalendar()
    return year, week


def week_start(today: date) -> date:
    return today - timedelta(days=today.weekday())


def day_text(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def card_link(handle: str | None, text: str) -> str:
    return f'<a href="{STORE}/pages/card/{esc(handle)}">{esc(text)}</a>' if handle else esc(text)


def set_link(handle: str, text: str) -> str:
    return f'<a href="{STORE}/pages/set/{esc(handle)}">{esc(text)}</a>'


def product_link(product: Mapping[str, Any]) -> str:
    return f'<a href="{STORE}/products/{esc(product["handle"])}">{esc(product["title"])}</a>'


def table(head: Iterable[str], rows: Iterable[Iterable[str]]) -> str:
    """A plain HTML table; cells are already escaped/linked by the caller."""
    th = "".join(f"<th>{esc(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"


def paragraph(text: str) -> str:
    return f"<p>{esc(text)}</p>"


def _article(*, handle: str, title: str, body: str, summary: str, tags: list[str], kind: str,
             seo_description: str, picture: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {"handle": handle, "title": title, "body": body, "summary": esc(summary), "tags": tags, "kind": kind,
            "seo_title": cp.seo_title_text(title), "seo_description": seo_description[:cp.SEO_DESCRIPTION_MAX],
            "picture": dict(picture) if picture else None}


# Lead decision 14 Dec 2026: a post may carry the top card's official picture, unaltered, only where the
# stored picture has no SAMPLE mark and is that exact printing's own; otherwise no picture.
# Bandai's card list (onepiece-cardgame.com) stamps SAMPLE on every image; pokemon-card.com allows
# personal use only (7 Dec rights check). So today only TCGdex pictures qualify.
PICTURE_HOSTS = frozenset({"assets.tcgdex.net"})


def picture(card: Mapping[str, Any] | None) -> dict[str, str] | None:
    from urllib.parse import urlparse
    url = str((card or {}).get("image_url") or "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in PICTURE_HOSTS:
        return None
    return {"url": url, "altText": f"{card.get('name_en') or ''} {card.get('number') or ''} official card picture".strip()}


def stock_section(product_gids: Iterable[str], products: Mapping[str, Mapping[str, Any]], heading: str) -> str:
    """Links to the store products we have; only live products with a handle."""
    live = [products[g] for g in dict.fromkeys(product_gids) if g in products][:STOCK_LINKS]
    if not live:
        return ""
    items = "".join(f"<li>{product_link(p)}</li>" for p in live)
    return f"<h2>{esc(heading)}</h2><ul>{items}</ul>"


# --- New-set posts --------------------------------------------------------------------

def new_set_candidate(entry: Mapping[str, Any], today: date) -> bool:
    release = entry.get("release_date")
    return isinstance(release, date) and timedelta(0) <= today - release <= timedelta(days=NEW_SET_DAYS)


def quotable(card: Mapping[str, Any]) -> bool:
    """A card may be named with its price (lead decision 14 Dec): eBay asking 3+ sellers or an exact
    Cardmarket product match; see ``card_pages.price_quotable``."""
    return bool(minor_of(card)) and cp.price_quotable(card.get("price"))


HEADLINE_RATIO = 20


def headline_allowed(card: Mapping[str, Any], others: list[Mapping[str, Any]]) -> bool:
    """The lead's second lock: never headline a card priced more than 20x the next-highest card in its
    set unless its price is quotable. Posts go further and name only quotable prices at all, so an
    unquotable card is never headlined, whatever the ratio; ``outlier`` reports the ratio for the record."""
    return quotable(card)


def outlier(card: Mapping[str, Any], others: list[Mapping[str, Any]]) -> bool:
    """Priced more than 20x the next-highest priced card in the set."""
    rest = sorted((minor_of(c) for c in others if c is not card and minor_of(c)), reverse=True)
    return bool(minor_of(card)) and bool(rest) and minor_of(card) > HEADLINE_RATIO * rest[0]


def new_set_article(entry: Mapping[str, Any], *, handles: Mapping[str, str], products: Mapping[str, Mapping],
                    set_pages: set[str], today: date) -> dict[str, Any] | None:
    """The post for one new set, or None when the data is too thin to be useful.

    Only quotable prices are named or averaged (lead decision 14 Dec 2026); the set's price counts and
    middle price use every priced card, since no single card is named by them.
    """
    if entry["handle"] not in set_pages or not new_set_candidate(entry, today):
        return None
    cards = entry["cards"]
    priced = [c for c in cards if minor_of(c)]
    sure = [c for c in priced if quotable(c)]
    sure_over_pound = [c for c in sure if minor_of(c) >= 100]
    if len(priced) < NEW_SET_MIN_PRICED or len(sure_over_pound) < NEW_SET_MIN_OVER_POUND:
        return None
    name = cp.set_title(entry["name_en"])
    game = cp.GAME_NAMES.get(entry["system_code"], entry["system_code"])
    language = entry["language"]
    values = sorted(minor_of(c) for c in priced)
    ebay = sum(1 for c in sure if (c.get("price") or {}).get("source") == "EBAY_ASKING")
    stock = [g for c in cards for g in (c.get("stock") or [])]
    top = [c for c in sorted(sure, key=lambda c: (-minor_of(c), c["number"])) if headline_allowed(c, priced)][:TOP_CARDS]
    article_word = "an" if language[:1].upper() in "AEIOU" else "a"
    intro = (f"{name} is {article_word} {language} {game} set, released {day_text(entry['release_date'])}. "
             f"Our card list holds {len(cards)} printings from it, and {len(priced)} have a UK price today.")
    parts = [paragraph(intro),
             paragraph(f"The middle price is {cp.money(int(statistics.median(values)))}. "
                       f"Below we name only cards whose price is firm: {len(sure)} of the {len(priced)}, "
                       f"{ebay} from three or more UK eBay sellers and {len(sure) - ebay} from Cardmarket for that "
                       f"exact product. Other prices, mostly reprinted parallels matched by name and number only, "
                       f"are shown on each card page but not quoted here."),
             "<h2>Top cards by UK price</h2>"]
    parts.append(table(("Card", "Number", "Rarity", "UK price"),
                       [(card_link(handles.get(c["key"]), c["name_en"]), esc(c["number"]),
                         esc(cp.rarity_words(c.get("rarity")) or "–"), esc(cp.money(minor_of(c)))) for c in top]))
    rarities: dict[str, list[int]] = {}
    totals: dict[str, int] = {}
    for card in cards:
        word = cp.rarity_words(card.get("rarity")) or "Other"
        totals[word] = totals.get(word, 0) + 1
        if quotable(card):
            rarities.setdefault(word, []).append(minor_of(card))
    rows = sorted(((word, len(v), int(sum(v) / len(v))) for word, v in rarities.items()), key=lambda r: -r[2])
    parts.append("<h2>Average UK price by rarity</h2>")
    parts.append(paragraph("Averages cover only the cards with a firm UK price; where few cards of a rarity "
                           "have one, the average rests on those few."))
    parts.append(table(("Rarity", "Firm prices", "Average of those"),
                       [(esc(w), esc(f"{n} of {totals[w]}"), esc(cp.money(avg))) for w, n, avg in rows]))
    cheap = sorted(sure_over_pound, key=lambda c: (minor_of(c), c["number"]))[:5]
    if cheap:
        parts.append("<h2>Good-value cards from £1</h2><ul>" + "".join(
            f"<li>{card_link(handles.get(c['key']), c['name_en'])} ({esc(c['number'])}): {esc(cp.money(minor_of(c)))}</li>"
            for c in cheap) + "</ul>")
    parts.append(stock_section(stock, products, f"{name} cards in stock at Drop Rate"))
    parts.append(paragraph(RULE + " Prices change every night; each card page shows today's price."))
    parts.append(f"<p>Every card and price from the set: {set_link(entry['handle'], name + ' set guide')}.</p>")
    title = f"{name}: what's in the set and UK card prices"
    summary = (f"{name} ({language}, released {day_text(entry['release_date'])}): {len(priced)} cards priced in pounds, "
               f"the top cards and what we have in stock.")
    return _article(handle=cp.slug(f"{name} {language} uk card prices"), title=title, body="".join(p for p in parts if p),
                    summary=summary, tags=[game_short(entry["system_code"]), "New set", "UK prices"], kind="new_set",
                    seo_description=summary, picture=picture(top[0]) if top else None)


def plan_new_sets(sets: list[Mapping[str, Any]], known: list[str] | None, today: date) -> tuple[list, list[str]]:
    """(sets to post about, handles to record as known now).

    First run (``known`` is None): every set is recorded as known except the newest new set per
    game, so the blog starts with one real post per game instead of a burst. A new set too thin to
    post stays unknown and is tried again each night until it qualifies or stops being new.
    """
    handles = [s["handle"] for s in sets]
    if known is None:
        newest: dict[str, Mapping[str, Any]] = {}
        for entry in sets:
            if new_set_candidate(entry, today):
                best = newest.get(entry["system_code"])
                if best is None or entry["release_date"] > best["release_date"]:
                    newest[entry["system_code"]] = entry
        seeds = {e["handle"] for e in newest.values()}
        return [s for s in sets if s["handle"] in seeds], [h for h in handles if h not in seeds]
    known_set = set(known)
    fresh = [s for s in sets if s["handle"] not in known_set]
    candidates = [s for s in fresh if new_set_candidate(s, today)]
    settled = [s["handle"] for s in fresh if not new_set_candidate(s, today)]
    return candidates, settled


# --- Weekly UK price movers ----------------------------------------------------------------

def movers(cards: Iterable[Mapping[str, Any]], before: Mapping[str, int], handles: Mapping[str, str]) -> list[dict]:
    out = []
    for card in cards:
        now_minor, then_minor = minor_of(card), before.get(card["key"])
        if not now_minor or not then_minor or card["key"] not in handles or not quotable(card):
            continue  # only firm prices are named (lead decision 14 Dec)
        if max(now_minor, then_minor) < MOVE_MIN_PRICE_MINOR:
            continue
        change = now_minor - then_minor
        pct = change / then_minor * 100
        if abs(pct) >= MOVE_MIN_PCT and abs(change) >= MOVE_MIN_MINOR:
            out.append({"card": card, "from": then_minor, "to": now_minor, "pct": round(pct, 1)})
    return out


def movers_article(system_code: str, cards: list[Mapping[str, Any]], before: Mapping[str, int], *,
                   handles: Mapping[str, str], products: Mapping[str, Mapping], today: date,
                   history_days: int, index_handle: str | None = None) -> dict[str, Any] | None:
    if history_days < MOVERS_MIN_DAYS:
        return None
    game_cards = [c for c in cards if c["system_code"] == system_code]
    compared = sum(1 for c in game_cards if minor_of(c) and before.get(c["key"]))
    moves = movers(game_cards, before, handles)
    if compared < MOVERS_MIN_COMPARED or len(moves) < MOVERS_MIN_MOVES:
        return None
    game = game_short(system_code)
    risers = sorted((m for m in moves if m["pct"] > 0), key=lambda m: (-m["pct"], m["card"]["key"]))[:MOVERS_SHOWN]
    fallers = sorted((m for m in moves if m["pct"] < 0), key=lambda m: (m["pct"], m["card"]["key"]))[:MOVERS_SHOWN]
    up = sum(1 for m in moves if m["pct"] > 0)
    down = len(moves) - up
    start = today - timedelta(days=7)
    year, week = week_key(today)

    def rows(entries):
        return [(card_link(handles.get(m["card"]["key"]), cp.card_title(m["card"])),
                 esc(cp.set_title(m["card"].get("set_name_en") or "")), esc(cp.money(m["from"])),
                 esc(cp.money(m["to"])), esc(f"{m['pct']:+.1f}%")) for m in entries]

    intro = (f"We compared the UK price of {compared} {game} cards on {day_text(start)} with {day_text(today)}. "
             f"{up} {'card' if up == 1 else 'cards'} rose and {down} fell by 5% or more (and at least 25p), "
             f"counting cards worth £1 or more.")
    parts = [paragraph(intro)]
    head = ("Card", "Set", "7 days ago", "Now", "Change")
    if risers:
        parts += ["<h2>Biggest risers</h2>", table(head, rows(risers))]
    if fallers:
        parts += ["<h2>Biggest fallers</h2>", table(head, rows(fallers))]
    stock = [g for m in risers + fallers for g in (m["card"].get("stock") or [])]
    parts.append(stock_section(stock, products, "Movers we have in stock"))
    parts.append(paragraph(RULE))
    if index_handle:
        parts.append(f'<p>For the whole month, see the <a href="{STORE}/pages/price-index/{esc(index_handle)}">'
                     f"{esc(game)} UK price index</a>.</p>")
    title = f"{game} UK price movers: week of {day_text(week_start(today))}"
    summary = f"The {game} cards whose UK price moved most in the 7 days to {day_text(today)}: {up} up, {down} down."
    return _article(handle=cp.slug(f"{game} uk price movers {year} week {week}"), title=title,
                    body="".join(p for p in parts if p), summary=summary,
                    tags=[game, "Price movers", "UK prices"], kind="movers", seo_description=summary,
                    picture=picture(risers[0]["card"] if risers else None))


# --- Most wanted this week ---------------------------------------------------------------

def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def wanted_signals(card: Mapping[str, Any]) -> dict[str, float]:
    """The kinds of demand behind a wanted card, from the wanted list's own counts (never shown)."""
    found = {"wants": _number(card.get("wants")), "views": _number(card.get("views")),
             "searches": _number(card.get("searches")), "sold_out": _number(card.get("sold_out")),
             "rise": 1.0 if _number(card.get("price_change_pct")) >= WANTED_PRICE_RISE_PCT else 0.0}
    return {kind: amount for kind, amount in found.items() if amount > 0}


def wanted_qualifies(card: Mapping[str, Any]) -> bool:
    """Lead decision 14 Dec: listed only with two kinds of signal or repeated demand, never on a single
    page view. A price rise counts as a kind only beside real demand (a want, view, search or sell-out)."""
    signals = wanted_signals(card)
    demand = {k for k in signals if k != "rise"}
    if not demand:
        return False
    if len(signals) >= 2:
        return True
    return any(signals.get(kind, 0) >= WANTED_REPEATED for kind in ("wants", "views", "sold_out"))


def public_reasons(card: Mapping[str, Any]) -> str:
    """Why the card is listed, in words without counts; a single page view is never called demand."""
    signals = wanted_signals(card)
    words = []
    if signals.get("wants"):
        words.append("Buyers asked for it")
    if signals.get("sold_out"):
        words.append("Sold out in our store")
    if signals.get("searches"):
        words.append("Searched for in our store")
    if signals.get("views", 0) >= WANTED_REPEATED:
        words.append("Looked at repeatedly while out of stock")
    if signals.get("rise"):
        words.append(f"UK price up {WANTED_PRICE_RISE_PCT}% or more")
    return "; ".join(words)


def wanted_price_firm(card: Mapping[str, Any]) -> bool:
    import re
    found = re.match(r"eBay asking · (\d+) sellers", str(card.get("price_label") or ""))
    return bool(found) and int(found.group(1)) >= 3


def wanted_article(data: Mapping[str, Any], *, pages: set[str], today: date) -> dict[str, Any] | None:
    cards = [c for c in (data.get("cards") or []) if c.get("handle") and c["handle"] in pages
             and isinstance(c.get("price_minor"), int) and c["price_minor"] >= 100 and wanted_qualifies(c)]
    if len(cards) < WANTED_MIN_CARDS:  # too little real demand this week: no post
        return None
    cards = cards[:WANTED_SHOWN]
    year, week = week_key(today)
    # The wanted list carries no match basis, so only an eBay price from 3+ sellers is named here;
    # any other price stays on the card page (lead decision 14 Dec).
    rows = [(card_link(c["handle"], c.get("name") or ""), esc(c.get("number")), esc(c.get("set_name")),
             esc(c.get("language")), esc(cp.money(c["price_minor"]) if wanted_price_firm(c) else "on the card page"),
             esc(public_reasons(c)))
            for c in cards]
    parts = [paragraph(f"These are cards with real demand in our store this week that we don't have in stock: "
                       f"each was asked for, searched for, sold out or looked at repeatedly, and is ranked by that "
                       f"demand and its UK price."),
             table(("Card", "Number", "Set", "Language", "UK price", "Why it's here"), rows),
             f"<p>Have one to sell? Scan it into your Drop Rate collection, then choose it there and press Sell. The full list "
             f"updates every night at <a href=\"{WANTED_PAGE}\">app.droprate.co.uk/wanted</a>.</p>",
             paragraph(RULE)]
    title = f"Most wanted cards this week: week of {day_text(week_start(today))}"
    summary = f"{len(cards)} cards UK buyers wanted from Drop Rate this week that are out of stock, with UK prices."
    return _article(handle=cp.slug(f"most wanted cards {year} week {week}"), title=title, body="".join(parts),
                    summary=summary, tags=["Wanted", "UK prices"], kind="wanted", seo_description=summary)


# --- Shopify ---------------------------------------------------------------------------

BLOG_QUERY = """
query DropRateBlog($query: String!) {
  blogs(first: 1, query: $query) {
    nodes { id handle metafield(namespace: "drop_rate", key: "blog_known_sets") { value } }
  }
}
"""
BLOG_CREATE = """
mutation DropRateBlogCreate($blog: BlogCreateInput!) {
  blogCreate(blog: $blog) { blog { id handle } userErrors { field message } }
}
"""
ARTICLES_QUERY = """
query DropRateBlogArticles($id: ID!, $after: String) {
  blog(id: $id) { articles(first: 250, after: $after) { pageInfo { hasNextPage endCursor } nodes { handle } } }
}
"""
ARTICLE_CREATE = """
mutation DropRateArticleCreate($article: ArticleCreateInput!) {
  articleCreate(article: $article) { article { id handle isPublished } userErrors { field message } }
}
"""
KNOWN_SET = """
mutation DropRateBlogKnown($metafields: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $metafields) { metafields { id } userErrors { field message } }
}
"""
PRODUCTS_QUERY = """
query DropRateBlogProducts($ids: [ID!]!) {
  nodes(ids: $ids) { ... on Product { id handle title status onlineStoreUrl } }
}
"""


async def ensure_blog(client: Any) -> tuple[str, list[str] | None]:
    data = await client.graphql(query=BLOG_QUERY, variables={"query": f"handle:{BLOG_HANDLE}"})
    nodes = ((data.get("blogs") or {}).get("nodes")) or []
    found = next((n for n in nodes if n.get("handle") == BLOG_HANDLE), None)
    if found:
        raw = (found.get("metafield") or {}).get("value")
        known = json.loads(raw) if raw else None
        return str(found["id"]), known if isinstance(known, list) else None
    made = await client.graphql(query=BLOG_CREATE, variables={"blog": {
        "title": BLOG_TITLE, "handle": BLOG_HANDLE, "commentPolicy": "CLOSED"}})
    result = made.get("blogCreate") or {}
    if result.get("userErrors") or not (result.get("blog") or {}).get("id"):
        raise RuntimeError(f"Shopify refused the blog: {(result.get('userErrors') or [])[:2]}")
    return str(result["blog"]["id"]), None


async def article_handles(client: Any, blog_id: str) -> set[str]:
    out, after = set(), None
    while True:
        data = await client.graphql(query=ARTICLES_QUERY, variables={"id": blog_id, "after": after})
        page = ((data.get("blog") or {}).get("articles")) or {}
        out.update(n["handle"] for n in page.get("nodes") or [] if n.get("handle"))
        info = page.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return out
        after = info.get("endCursor")


async def live_products(client: Any, gids: Iterable[str]) -> dict[str, dict[str, Any]]:
    ids = list(dict.fromkeys(g for g in gids if g))
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 100):
        data = await client.graphql(query=PRODUCTS_QUERY, variables={"ids": ids[start:start + 100]})
        for node in data.get("nodes") or []:
            if node and node.get("status") == "ACTIVE" and node.get("onlineStoreUrl") and node.get("handle"):
                out[node["id"]] = {"handle": node["handle"], "title": node.get("title") or node["handle"]}
    return out


def article_input(blog_id: str, article: Mapping[str, Any], *, now: datetime, publish: bool = True) -> dict[str, Any]:
    return {"blogId": blog_id, "title": article["title"], "handle": article["handle"], "body": article["body"],
            "summary": article["summary"], "tags": article["tags"], "author": {"name": AUTHOR},
            "isPublished": publish, **({"publishDate": now.isoformat()} if publish else {}),
            **({"image": dict(article["picture"])} if article.get("picture") else {}),
            "metafields": [
                {"namespace": "global", "key": "title_tag", "type": "single_line_text_field",
                 "value": article["seo_title"]},
                {"namespace": "global", "key": "description_tag", "type": "multi_line_text_field",
                 "value": article["seo_description"]}]}


async def create_article(client: Any, blog_id: str, article: Mapping[str, Any], *, now: datetime,
                         publish: bool = True) -> str:
    data = await client.graphql(query=ARTICLE_CREATE,
                                variables={"article": article_input(blog_id, article, now=now, publish=publish)})
    result = data.get("articleCreate") or {}
    if result.get("userErrors") or not (result.get("article") or {}).get("id"):
        raise RuntimeError(f"Shopify refused article {article['handle']}: {(result.get('userErrors') or [])[:2]}")
    return str(result["article"]["id"])


async def save_known(client: Any, blog_id: str, handles: Iterable[str]) -> None:
    value = json.dumps(sorted(set(handles)))
    data = await client.graphql(query=KNOWN_SET, variables={"metafields": [{
        "ownerId": blog_id, "namespace": KNOWN_NAMESPACE, "key": KNOWN_KEY, "type": "json", "value": value}]})
    errors = (data.get("metafieldsSet") or {}).get("userErrors")
    if errors:
        raise RuntimeError(f"Shopify refused the blog's set list: {errors[:2]}")


# --- The pass ----------------------------------------------------------------------------

async def week_before(pool: Any, actor_user_id: UUID, system_codes: Iterable[str],
                      today: date) -> tuple[dict[str, int], dict[str, int]]:
    """({card_key: price 7 days ago}, {system_code: days of price history})."""
    from . import price_marks
    ranges = await price_marks.ranges(pool, actor_user_id)
    before: dict[str, int] = {}
    days: dict[str, int] = {}
    for system_code in sorted(set(system_codes)):
        first_on = (ranges.get(system_code) or (None, None))[0]
        days[system_code] = (today - first_on).days if first_on else 0
        if days[system_code] >= MOVERS_MIN_DAYS:
            rows = await price_marks.between(pool, actor_user_id, system_code, today - timedelta(days=7), today)
            before.update(price_marks.week_ago(rows, today))
    return before, days


async def wanted_data(pool: Any, actor_user_id: UUID) -> dict[str, Any]:
    from .db import user_connection
    async with user_connection(pool, actor_user_id, f"blog-wanted:{uuid4()}", readonly_snapshot=True) as connection:
        raw = await connection.fetchval("select tcg_private.wanted_cards($1, 0)", 60)
    data = json.loads(raw) if isinstance(raw, str) else raw
    return data or {}


def build_posts(*, sets: list[Mapping[str, Any]], cards: list[Mapping[str, Any]], handles: Mapping[str, str],
                set_pages: set[str], known: list[str] | None, before: Mapping[str, int],
                history_days: Mapping[str, int], wanted: Mapping[str, Any], products: Mapping[str, Mapping],
                today: date) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """(posts in priority order, set handles to record as known, why others were skipped)."""
    from . import price_index
    skipped: dict[str, Any] = {}
    posts: list[dict[str, Any]] = []
    candidates, settled = plan_new_sets(sets, known, today)
    for entry in candidates:
        post = new_set_article(entry, handles=handles, products=products, set_pages=set_pages, today=today)
        if post:
            post["set_handle"] = entry["handle"]
            posts.append(post)
        else:
            skipped.setdefault("new_set_thin", []).append(entry["handle"])
    for system_code in sorted({c["system_code"] for c in cards}):
        post = movers_article(system_code, cards, before, handles=handles, products=products, today=today,
                              history_days=history_days.get(system_code, 0),
                              index_handle=price_index.handle(system_code, today.replace(day=1)))
        if post:
            posts.append(post)
        else:
            skipped.setdefault("movers_thin", []).append(system_code)
    post = wanted_article(wanted, pages=set(handles.values()), today=today)
    if post:
        posts.append(post)
    else:
        skipped["wanted_thin"] = True
    return posts, settled, skipped


async def run_pass(pool: Any, client: Any, actor_user_id: UUID, *, sets: list[Mapping[str, Any]],
                   cards: list[Mapping[str, Any]], handles: Mapping[str, str], set_pages: set[str],
                   now: datetime | None = None, apply: bool = True) -> dict[str, Any]:
    """Decide tonight's posts from the card-pages batch; with ``apply`` publish the new ones."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    result: dict[str, Any] = {"mode": "APPLY" if apply else "DRY_RUN", "published": [], "already": [], "errors": []}
    blog_id, known = await ensure_blog(client) if apply else (None, None)
    if not apply:
        try:
            data = await client.graphql(query=BLOG_QUERY, variables={"query": f"handle:{BLOG_HANDLE}"})
            node = next(iter(((data.get("blogs") or {}).get("nodes")) or []), None)
            raw = ((node or {}).get("metafield") or {}).get("value")
            known = json.loads(raw) if raw else None
            blog_id = (node or {}).get("id")
        except Exception:  # noqa: BLE001 - a dry run still reports what it would post
            known = None
    try:
        before, days = await week_before(pool, actor_user_id, (c["system_code"] for c in cards), today)
    except Exception as exc:  # noqa: BLE001 - movers wait; other posts still go
        before, days = {}, {}
        result["errors"].append(f"price_marks:{type(exc).__name__}")
    try:
        wanted = await wanted_data(pool, actor_user_id)
    except Exception as exc:  # noqa: BLE001
        wanted = {}
        result["errors"].append(f"wanted:{type(exc).__name__}")
    stock_gids = [g for c in cards for g in (c.get("stock") or [])]
    products = await live_products(client, stock_gids) if stock_gids else {}
    posts, settled, skipped = build_posts(sets=sets, cards=cards, handles=handles, set_pages=set_pages, known=known,
                                          before=before, history_days=days, wanted=wanted, products=products,
                                          today=today)
    result["skipped"] = skipped
    result["history_days"] = days
    existing = await article_handles(client, blog_id) if blog_id else set()
    new_known = list(known or []) + settled
    budget = MAX_POSTS_PER_PASS
    for post in posts:
        if post["handle"] in existing:
            result["already"].append(post["handle"])
            if post.get("set_handle"):
                new_known.append(post["set_handle"])
            continue
        if budget <= 0:
            result.setdefault("waiting", []).append(post["handle"])
            continue
        if not apply:
            result["published"].append({"handle": post["handle"], "title": post["title"], "kind": post["kind"]})
            budget -= 1
            continue
        try:
            await create_article(client, blog_id, post, now=now)
        except Exception as exc:  # noqa: BLE001 - one refused post never stops the rest
            result["errors"].append(f"{post['handle']}:{type(exc).__name__}")
            log.warning("STORE_BLOG_POST_FAILED handle=%s type=%s", post["handle"], type(exc).__name__)
            continue
        budget -= 1
        result["published"].append({"handle": post["handle"], "title": post["title"], "kind": post["kind"],
                                    "url": f"{STORE}/blogs/{BLOG_HANDLE}/{post['handle']}"})
        if post.get("set_handle"):
            new_known.append(post["set_handle"])
    if apply and (known is None or sorted(set(new_known)) != sorted(set(known))):
        await save_known(client, blog_id, new_known)
    log.info("STORE_BLOG_PASS mode=%s published=%s already=%s errors=%s", result["mode"],
             len(result["published"]), len(result["already"]), len(result["errors"]))
    return result


# Blog posts need one of these on the backend app (Shopify accepts either for blogs and articles).
WRITE_SCOPES = ("write_content", "write_online_store_pages")


class BlogScopeMissing(RuntimeError):
    pass


async def check_scopes(client: Any) -> None:
    granted = await client.access_scopes()
    if not any(scope in granted for scope in WRITE_SCOPES):
        raise BlogScopeMissing(f"The backend app needs Shopify permission {WRITE_SCOPES[0]} "
                               f"(or {WRITE_SCOPES[1]}) to write blog posts")


async def run_from_shopify(pool: Any, client: Any, actor_user_id: UUID, *, apply: bool,
                           now: datetime | None = None) -> dict[str, Any]:
    """Load the batch and the pages that exist, then decide (and with ``apply`` publish) posts."""
    from .db import user_connection
    now = now or datetime.now(timezone.utc)
    await check_scopes(client)
    async with user_connection(pool, actor_user_id, f"blog:{uuid4()}", readonly_snapshot=True) as connection:
        batch = await cp.load_batch(connection, now=now)
    sets, cards = batch["sets"], batch["cards"]
    known_sets = await cp.existing_pages(client, cp.SET_TYPE)
    known_cards = await cp.existing_pages(client, cp.CARD_TYPE)
    cp.keep_existing_addresses(sets, cards, known_sets, known_cards)
    owners = cp.handle_owners(cards)
    handles = {c["key"]: cp.card_handle(c) for c in cards
               if cp.card_handle(c) in known_cards and owners.get(cp.card_handle(c)) == c["key"]}
    return await run_pass(pool, client, actor_user_id, sets=sets, cards=cards, handles=handles,
                          set_pages=set(known_sets), now=now, apply=apply)


# --- Founder routes: see tonight's posts now (dry run) or publish them now -----------------

founder_router = APIRouter(prefix="/api/v1/founder/blog", tags=["blog"],
                           dependencies=[Depends(require_platform_admin_request)])
state: dict[str, Any] = {"running": False, "last": None}


class BlogRun(BaseModel):
    apply: bool = False


@founder_router.post("/run")
async def founder_run(payload: BlogRun, request: Request,
                      user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    """Start one blog pass in the background; read the outcome from ``GET /status``.

    A dry run lists the posts it would publish. Publishing needs the switch on."""
    if payload.apply and not enabled():
        raise HTTPException(status_code=409, detail=f"The blog is switched off ({SETTING})")
    if state["running"]:
        raise HTTPException(status_code=409, detail="A blog pass is already running")
    from .shopify_one_off_jobs import shopify_client_for
    client = shopify_client_for(request.app.state.settings)
    # The job pool, as the nightly pass uses: loading the card batch takes longer than a web request may.
    pool = getattr(request.app.state, "job_db", None) or request.app.state.db_pool
    actor = user.user_id

    async def run() -> None:
        state["running"] = True
        try:
            async with client.session():
                state["last"] = await run_from_shopify(pool, client, actor, apply=payload.apply)
        except Exception as exc:  # noqa: BLE001 - reported through the status route
            state["last"] = {"error": type(exc).__name__, "detail": str(exc)[:300]}
            log.error("STORE_BLOG_RUN_FAILED type=%s detail=%s", type(exc).__name__, str(exc)[:300])
        finally:
            state["running"] = False

    state["task"] = asyncio.create_task(run())
    return {"status": "STARTED", "apply": payload.apply}


@founder_router.get("/status")
async def founder_status() -> dict[str, Any]:
    return {"enabled": enabled(), "running": state["running"], "last": state["last"]}


LOOP_FIRST_DELAY_SECONDS = 5 * 60
LOOP_SECONDS = 24 * 60 * 60


async def run_loop(pool: Any, settings: Any, actor_user_id: str) -> None:
    """Daily, 5 minutes after each start. Every post is keyed, so a rerun never repeats one."""
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        if enabled() and not state["running"]:  # never two passes at once (one would duplicate a post)
            state["running"] = True
            try:
                from .shopify_one_off_jobs import shopify_client_for
                client = shopify_client_for(settings)
                async with client.session():
                    result = await run_from_shopify(pool, client, UUID(str(actor_user_id)), apply=True)
                state["last"] = result
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                state["last"] = {"error": type(exc).__name__, "detail": str(exc)[:300]}
                log.error("STORE_BLOG_LOOP_FAILED type=%s detail=%s", type(exc).__name__, str(exc)[:300])
            finally:
                state["running"] = False
        await asyncio.sleep(LOOP_SECONDS)
