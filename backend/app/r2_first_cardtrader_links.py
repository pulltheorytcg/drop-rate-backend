"""Exact Cardmarket product links for Yu-Gi-Oh! and Lorcana, read from CardTrader.

Why (owner, 19 Dec 2026: "pictures and pricing closer to 90%"): Cardmarket's daily files carry
no collector number or rarity, so ``r2_first_cardmarket.unique_name_links`` prices a card only
when its name is unique in its set. Every rarity version, enchanted and alternate printing is
left out: 52% of Yu-Gi-Oh! and 72% of Lorcana were priced on 19 Dec 2026.

CardTrader's official product export (``/blueprints/export?expansion_id=``) names each printing
with its collector number, rarity and its Cardmarket product ID. This module joins our catalogue
printing to that one CardTrader printing and takes the Cardmarket ID from it.

Fail closed, in this order:
* a catalogue set is tied to one CardTrader expansion only when most of its printings are found
  there and no other expansion comes close; an expansion claimed by two sets ties neither;
* a printing links only when exactly one catalogue printing and exactly one CardTrader printing
  share the key (number + name + rarity; Yu-Gi-Oh! also name + rarity, because numbers are
  written differently for some old sets);
* the CardTrader printing must carry exactly one Cardmarket ID, and that product must be a
  single of the same game with the same name in Cardmarket's own product file;
* a Cardmarket product claimed by two catalogue printings prices neither.

No CardTrader price, offer or picture is read. Catalogue display only, as the guides it feeds.

The export is about 700 requests for Yu-Gi-Oh!, so the reduced list is kept in private storage
(``job-state/cardtrader-links-<game>``, gzip) and read again at most weekly. A failed refresh
keeps the stored list for up to 30 days, so one bad day does not remove prices.

Switch: ``TCG_R2_CARDTRADER_LINKS_ENABLED`` (default off).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

BASIS = "CARDTRADER_CARDMARKET_ID"
# CardTrader game id and the Cardmarket category a linked product must have.
GAMES = {"YUGIOH": (4, "Yugioh Single"), "DISNEY_LORCANA": (18, "Lorcana Single")}
MIN_ANCHORS = 3
MIN_COVERAGE = 0.6
REFRESH_AFTER = timedelta(days=7)
USABLE_FOR = timedelta(days=30)
PACE_SECONDS = 0.35
MAX_EXPANSIONS = 2_000
MAX_BLUEPRINTS = 400_000
SCHEMA = 1
# Migration 20261219120000 adds BASIS to the table's check. Read before using the rule.
BASIS_ACCEPTED_SQL = """select coalesce(bool_or(pg_get_constraintdef(oid) like '%CARDTRADER_CARDMARKET_ID%'), false)
 from pg_constraint where conrelid = to_regclass('tcg.r2_first_cardmarket_guides')
  and conname = 'r2_first_cardmarket_guides_match_basis_check'"""


def enabled() -> bool:
    return os.getenv("TCG_R2_CARDTRADER_LINKS_ENABLED", "false").lower() in {"true", "1"}


def normalized(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def number_key(system_code: str, value) -> str:
    """The printed number in one comparable form, or "" when there is none.

    Yu-Gi-Oh! catalogue numbers are set codes ("LOB-EN001"); CardTrader keeps the part after the
    language letters ("001"). Lorcana numbers are plain on both sides.
    """
    text = str(value or "").strip().casefold()
    if system_code == "YUGIOH":
        text = re.sub(r"^[a-z]+", "", text.rsplit("-", 1)[-1])
    return re.sub(r"[^a-z0-9]+", "", text).lstrip("0")


def _keys(system_code: str, name, number, rarity) -> list[tuple]:
    """Match keys, strictest first. Each is tried only if the one before found nothing."""
    name, number, rarity = normalized(name), number_key(system_code, number), normalized(rarity)
    if not name:
        return []
    if system_code == "YUGIOH":
        if not rarity:
            return []
        return ([("nnr", number, name, rarity)] if number else []) + [("nr", name, rarity)]
    return [("nn", number, name)] if number else []


def reduce_blueprints(blueprints) -> list[list]:
    """[expansion_id, name, collector_number, rarity, [cardmarket ids]] per CardTrader printing."""
    output = []
    for row in blueprints:
        if not isinstance(row, dict):
            continue
        properties = row.get("fixed_properties")
        properties = properties if isinstance(properties, dict) else {}
        expansion = row.get("expansion_id")
        name = row.get("name")
        if not isinstance(expansion, int) or isinstance(expansion, bool) or not isinstance(name, str):
            continue
        rarity = next((v for k, v in properties.items() if str(k).endswith("_rarity")), None)
        ids = row.get("card_market_ids")
        ids = [i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i > 0] \
            if isinstance(ids, list) else []
        output.append([expansion, name[:300], str(properties.get("collector_number") or "")[:60],
                       str(rarity or "")[:80], ids[:8]])
    return output


def cardtrader_links(system_code, rows, blueprints, products):
    """Catalogue printings linked to one Cardmarket product through one CardTrader printing.

    ``rows``: catalogue records (key, set_id, name, card_number, rarity). ``blueprints``: the
    output of ``reduce_blueprints``. ``products``: Cardmarket's product file by product ID.
    Returns ({reference_key: (product_id, "trend")}, report).
    """
    category = GAMES[system_code][1]
    # CardTrader side: every printing under each of its keys, per expansion.
    expansion_index = defaultdict(lambda: defaultdict(list))
    for expansion, name, number, rarity, ids in blueprints:
        for key in _keys(system_code, name, number, rarity):
            expansion_index[key][expansion].append(ids)
    # Catalogue side, per set.
    set_rows = defaultdict(list)
    for row in rows:
        if row.get("product_type", "CARD") != "CARD" or not row.get("key"):
            continue
        keys = _keys(system_code, row.get("name"), row.get("card_number"), row.get("rarity"))
        if keys:
            set_rows[row.get("set_id") or ""].append((row, keys))
    # Tie each set to the one expansion holding most of its printings.
    best = {}
    for set_id, members in set_rows.items():
        # ``any_key``: expansions holding the printing under any of its keys. ``strict``: under
        # its strictest key (the number). A later reprint pack repeats names and rarities under
        # other numbers, so when this set's numbers are comparable a rival is judged on numbers.
        # An anniversary edition repeats the numbers too, scores the same as the original, and so
        # leaves the set tied to neither.
        any_key, strict = Counter(), Counter()
        for _, keys in members:
            found = set()
            for key in keys:
                found.update(expansion_index.get(key, ()))
            any_key.update(found)
            strict.update(list(expansion_index.get(keys[0], ())))
        if not any_key:
            continue
        top, count = any_key.most_common(1)[0]
        rivals = strict if 2 * strict[top] >= count else any_key
        runner_up = max((score for expansion, score in rivals.items() if expansion != top), default=0)
        if (count >= MIN_ANCHORS and count >= MIN_COVERAGE * len(members)
                and rivals[top] >= 2 * runner_up):
            best[set_id] = top
    claimed = Counter(best.values())
    mapping = {set_id: expansion for set_id, expansion in best.items() if claimed[expansion] == 1}
    reasons = Counter()
    candidates = {}
    for set_id, members in set_rows.items():
        expansion = mapping.get(set_id)
        if expansion is None:
            reasons["set_not_tied"] += len(members)
            continue
        ours = Counter(key for _, keys in members for key in keys)
        for row, keys in members:
            outcome = "no_cardtrader_printing"
            for key in keys:
                theirs = expansion_index.get(key, {}).get(expansion, [])
                if not theirs:
                    continue
                if ours[key] != 1 or len(theirs) != 1:
                    outcome = "several_printings_share_key"
                    break
                ids = theirs[0]
                if len(ids) != 1:
                    outcome = "no_single_cardmarket_id"
                    break
                product = products.get(str(ids[0]))
                if not product or product.get("categoryName") != category:
                    outcome = "product_not_in_cardmarket_file"
                elif normalized(product.get("name")) != normalized(row.get("name")):
                    outcome = "cardmarket_name_differs"
                else:
                    outcome = None
                    candidates[row["key"]] = ids[0]
                break
            if outcome:
                reasons[outcome] += 1
    holders = Counter(candidates.values())
    links = {key: (product_id, "trend") for key, product_id in candidates.items()
             if holders[product_id] == 1}
    reasons["cardmarket_product_shared"] += len(candidates) - len(links)
    report = {"sets_total": len(set_rows), "sets_tied": len(mapping), "linked": len(links),
              "not_linked": {k: v for k, v in sorted(reasons.items()) if v}}
    return links, report


def merge(name_links, exact_links):
    """One set of links from both rules; where they disagree, neither prices the card.

    Returns ({key: (product_id, field)}, {key: basis for exact links}, conflicts).
    """
    merged, bases, conflicts = dict(name_links), {}, 0
    for key, value in exact_links.items():
        if key in merged and merged[key][0] != value[0]:
            del merged[key]
            conflicts += 1
            continue
        merged[key] = value
        bases[key] = BASIS
    # The same product reached by two different cards, one through each rule.
    holders = defaultdict(set)
    for key, (product_id, _) in merged.items():
        holders[product_id].add(key)
    for keys in holders.values():
        if len(keys) > 1:
            for key in keys:
                merged.pop(key, None)
                bases.pop(key, None)
            conflicts += len(keys)
    return merged, bases, conflicts


# ------------------------------------------------------------------ CardTrader export, stored
def _state_name(system_code: str) -> str:
    return "cardtrader-links-" + system_code.casefold().replace("_", "-")


def _time(value):
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else None


async def fetch_blueprints(client, system_code, *, sleep=asyncio.sleep) -> list[list]:
    """Every CardTrader printing of one game, reduced. One request per expansion, paced."""
    game_id = GAMES[system_code][0]
    expansions = [row for row in await client.list_expansions()
                  if row.get("game_id") == game_id and isinstance(row.get("id"), int) and row["id"] > 0]
    if not expansions or len(expansions) > MAX_EXPANSIONS:
        raise ValueError("Unexpected CardTrader expansion list")
    output = []
    for expansion in expansions:
        rows = reduce_blueprints(await client.list_blueprints(expansion_id=expansion["id"]))
        # An export answers for the expansion asked; anything else is not this game's printing.
        output.extend(row for row in rows if row[0] == expansion["id"])
        if len(output) > MAX_BLUEPRINTS:
            raise ValueError("CardTrader export exceeds limit")
        await sleep(PACE_SECONDS)
    if not output:
        raise ValueError("Empty CardTrader export")
    return output


def _decode(raw, now):
    """(blueprints, fetched_at) from a stored record, or (None, None)."""
    if not raw:
        return None, None
    try:
        state = json.loads(gzip.decompress(raw))
    except (OSError, ValueError, EOFError):
        return None, None
    fetched = _time(state.get("fetched_at")) if isinstance(state, dict) else None
    rows = state.get("blueprints") if isinstance(state, dict) else None
    if (state.get("schema") != SCHEMA or fetched is None or not isinstance(rows, list) or not rows
            or fetched > now + timedelta(hours=1)):
        return None, None
    return rows, fetched


async def blueprints_for(system_code, *, storage, client, now=None, sleep=asyncio.sleep):
    """(reduced CardTrader printings or None, status). Stored copy first; weekly refresh."""
    now = now or datetime.now(timezone.utc)
    name = _state_name(system_code)
    rows, fetched = None, None
    if storage is not None:
        try:
            rows, fetched = _decode(await asyncio.to_thread(storage.read_job_state, name), now)
        except Exception as exc:
            log.error("R2_CARDTRADER_LINKS_STATE_READ_FAILED %s %s", system_code, type(exc).__name__)
    if rows is not None and now - fetched < REFRESH_AFTER:
        return rows, "STORED"
    if client is not None:
        try:
            fresh = await fetch_blueprints(client, system_code, sleep=sleep)
        except Exception as exc:
            log.error("R2_CARDTRADER_LINKS_FETCH_FAILED %s %s", system_code, type(exc).__name__)
        else:
            if storage is not None:
                payload = gzip.compress(json.dumps(
                    {"schema": SCHEMA, "fetched_at": now.isoformat(), "blueprints": fresh},
                    separators=(",", ":")).encode())
                try:
                    await asyncio.to_thread(storage.put_job_state, name, payload)
                except Exception as exc:
                    log.error("R2_CARDTRADER_LINKS_STATE_WRITE_FAILED %s %s", system_code, type(exc).__name__)
            return fresh, "FETCHED"
    if rows is not None and now - fetched < USABLE_FOR:
        return rows, "STORED_STALE"
    return None, "UNAVAILABLE"


def configured():
    """(storage, CardTrader client) from the service settings; either may be None."""
    from .cardtrader_client import CardTraderClient
    from .object_storage import configured_object_storage
    from .settings import get_settings

    token = getattr(get_settings(), "cardtrader_api_token", None)
    return configured_object_storage(), (CardTraderClient(api_token=token, timeout_seconds=30) if token else None)
