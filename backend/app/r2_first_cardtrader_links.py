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

Editions and regional prints (Yu-Gi-Oh!, 19 Dec 2026, second step). The rule above leaves a set
untied when a reprint repeats its numbers, and a card unpriced when two of our printings reduce
to one number. Two further switches, both default off, each adding to the rule above:

``TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED`` reads what the set code itself says.
* A catalogue set whose code is a CardTrader expansion's code is that release, whatever later
  pack repeats its cards under another code.
* When CardTrader also lists a reprint under the same code ("lob25", "lodt-2024") that has
  Cardmarket products of its own, our "-EN" printing could be either, so it is not priced,
  unless its ``set_name`` is the reprint's name (then it is the reprint and only that).
  Printings with the old regional codes ("LOB-001", "LOB-E001") were never reprinted under those
  codes and belong to the original. A reprint never takes the original's product or the reverse.
* Rarity wording with one meaning: a Short Print is a Common; "Duel Terminal Normal Parallel
  Rare" is CardTrader's "Parallel Rare" (in a Duel Terminal set, where every card is a parallel,
  its "Common").

``TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED`` (needs the edition switch and migration
20261219160000) is a separate decision: Cardmarket keeps ONE product for the North American
("LOB-001"), European ("LOB-E001"), later English ("LON-EN001") and Portuguese ("OP16-PT001")
prints of one card in one release. With the switch on, each of those printings shows that
product's guide under its own basis ``CARDTRADER_CARDMARKET_ID_SHARED_PRINTS`` and the quote
says ``print_scope: ALL_REGIONAL_PRINTS``. The figure is Cardmarket's for the product, not for
one regional print; regional prints can differ several times over in value. Off: none is priced.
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
SHARED_BASIS = "CARDTRADER_CARDMARKET_ID_SHARED_PRINTS"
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


# Migration 20261219160000 adds SHARED_BASIS. Read before using the shared-print rule.
SHARED_BASIS_ACCEPTED_SQL = BASIS_ACCEPTED_SQL.replace("%CARDTRADER_CARDMARKET_ID%",
                                                       "%CARDTRADER_CARDMARKET_ID_SHARED_PRINTS%")
# Region letters of a Yu-Gi-Oh! set code that one Cardmarket product may cover together.
SHARED_PRINT_CLASSES = {"NA", "EU", "EN", "PT"}
# Codes used only before 2004; no reprint carries them.
OLD_REGIONAL_CLASSES = {"NA", "EU"}
# Our rarity wording -> CardTrader's wording for the same printing (normalized, tried in order).
RARITY_WORDING = {
    "short print": ("common",),
    "super short print": ("common",),
    "duel terminal normal parallel rare": ("normal parallel rare", "parallel rare"),
    "duel terminal rare parallel rare": ("rare parallel rare",),
    "duel terminal super parallel rare": ("super parallel rare",),
    "duel terminal ultra parallel rare": ("ultra parallel rare",),
}
# Inside a Duel Terminal set every card is a parallel and CardTrader files it by its base rarity.
DUEL_TERMINAL_SET = re.compile(r"^dtp?\d+$")
# "bach-jp" is the Japanese release with its own printed codes, not a reprint under our code.
OTHER_LANGUAGE_EXPANSION = re.compile(r"-(jp|kr|ae|cn|tc|sc|fr|de|it|es|sp|pt)$")
DUEL_TERMINAL_WORDING = {
    "duel terminal normal parallel rare": "common", "duel terminal rare parallel rare": "rare",
    "duel terminal super parallel rare": "super rare", "duel terminal ultra parallel rare": "ultra rare",
}


def _flag(name: str) -> bool:
    return os.getenv(name, "false").lower() in {"true", "1"}


def enabled() -> bool:
    return _flag("TCG_R2_CARDTRADER_LINKS_ENABLED")


def editions_enabled() -> bool:
    return enabled() and _flag("TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED")


def shared_prints_enabled() -> bool:
    return editions_enabled() and _flag("TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED")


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


def printing_number(system_code: str, value) -> str:
    """CardTrader's collector number in the form ``number_key`` gives ours.

    CardTrader writes "001", "K01", "000sec", and for alternate artworks "001-v2". The whole
    value is the number: ``number_key`` would keep only what follows the dash and read "001-v2"
    as card 2 (found 19 Dec 2026 on LCKC, where it would have priced one row as one of four
    artworks). Used by ``edition_links`` only; ``cardtrader_links`` is left exactly as merged,
    where no link of that day's replay depended on the old reading.
    """
    if system_code != "YUGIOH":
        return number_key(system_code, value)
    text = re.sub(r"^[a-z]+", "", str(value or "").strip().casefold())
    return re.sub(r"[^a-z0-9]+", "", text).lstrip("0")


def _keys(system_code: str, name, number, rarity, *, cardtrader=False) -> list[tuple]:
    """Match keys, strictest first. Each is tried only if the one before found nothing."""
    number = printing_number(system_code, number) if cardtrader else number_key(system_code, number)
    name, rarity = normalized(name), normalized(rarity)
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


def merge(name_links, exact_links, shared=None):
    """One set of links from both rules; where they disagree, neither prices the card.

    ``shared``: {key: product_id} for printings ``edition_links`` let share one product.
    Returns ({key: (product_id, field)}, {key: basis for exact links}, conflicts).
    """
    shared = shared or {}
    merged, bases, conflicts = dict(name_links), {}, 0
    for key, value in exact_links.items():
        if key in merged and merged[key][0] != value[0]:
            del merged[key]
            conflicts += 1
            continue
        merged[key] = value
        bases[key] = SHARED_BASIS if shared.get(key) == value[0] else BASIS
    # The same product reached by two different cards, one through each rule.
    holders = defaultdict(set)
    for key, (product_id, _) in merged.items():
        holders[product_id].add(key)
    for product_id, keys in holders.items():
        if len(keys) > 1 and not all(shared.get(key) == product_id for key in keys):
            for key in keys:
                merged.pop(key, None)
                bases.pop(key, None)
            conflicts += len(keys)
    return merged, bases, conflicts


# ------------------------------------------------------------------ editions and regional prints
class Export(list):
    """Reduced CardTrader printings plus {expansion_id: (code, name)} when the export carried it."""
    expansions: dict | None = None


def print_class(card_number) -> str | None:
    """Which print a Yu-Gi-Oh! set code names: "NA" (LOB-001), "EU" (LOB-E001), "EN", "PT" ..."""
    found = re.match(r"^[A-Za-z0-9]+-([A-Za-z]*)\d", str(card_number or "").strip())
    if not found:
        return None
    letters = found.group(1).upper()
    return "NA" if not letters else "EU" if letters == "E" else "EN" if letters.startswith("EN") else letters


def _same_name(ours, theirs) -> bool:
    """Equal names; Cardmarket drops the star of "Cupsy☆Yummy" and writes "CupsyYummy"."""
    ours, theirs = normalized(ours), normalized(theirs)
    return bool(ours) and (ours == theirs or ours.replace(" ", "") == theirs.replace(" ", ""))


def _edition_keys(set_id, name, number, rarity) -> list[tuple]:
    """Yu-Gi-Oh! keys as ``_keys``, with each CardTrader wording of our rarity, strictest first."""
    name, number, rarity = normalized(name), number_key("YUGIOH", number), normalized(rarity)
    if not name or not rarity:
        return []
    wordings = [rarity, *RARITY_WORDING.get(rarity, ())]
    if rarity in DUEL_TERMINAL_WORDING and DUEL_TERMINAL_SET.match(str(set_id or "").casefold()):
        wordings.append(DUEL_TERMINAL_WORDING[rarity])
    return ([("nnr", number, name, word) for word in wordings] if number else []) + \
        [("nr", name, word) for word in wordings]


def edition_links(rows, blueprints, products, expansions, *, shared_prints=False):
    """Yu-Gi-Oh! links that also read the set code's edition and region. See the module text.

    ``expansions``: {expansion_id: (code, name)}. Returns (links, report, shared) where
    ``shared`` is {reference_key: product_id} for printings sharing one product by region.
    """
    category = GAMES["YUGIOH"][1]
    code_of = {}
    by_code = defaultdict(list)
    for expansion, pair in expansions.items():
        code = str(pair[0] or "").casefold()
        if code:
            code_of[int(expansion)] = (code, normalized(pair[1]))
            by_code[code].append(int(expansion))
    index = defaultdict(lambda: defaultdict(list))     # key -> expansion -> [printing index]
    has_product, listed = set(), set()
    for position, (expansion, name, number, rarity, ids) in enumerate(blueprints):
        for key in _keys("YUGIOH", name, number, rarity, cardtrader=True):
            index[key][expansion].append(position)
        listed.update(ids)
        if ids and number:
            has_product.add(expansion)
    # Cardmarket's products of one card name in one of its expansions. Where it holds a version
    # that no CardTrader printing names, CardTrader's one printing stands for several Cardmarket
    # products and nothing says which of them our printing is.
    versions = defaultdict(set)
    for product in products.values():
        product_id = product.get("idProduct")
        if isinstance(product_id, int) and product.get("categoryName") == category:
            versions[(product.get("idExpansion"), normalized(product.get("name")))].add(product_id)
    set_rows = defaultdict(list)
    for row in rows:
        if row.get("product_type", "CARD") != "CARD" or not row.get("key"):
            continue
        set_id = row.get("set_id") or ""
        keys = _edition_keys(set_id, row.get("name"), row.get("card_number"), row.get("rarity"))
        if keys:
            set_rows[set_id].append((row, keys))
    # Tie each set: by score as ``cardtrader_links``, else by its own code.
    scored, coded, reprints = {}, {}, {}
    for set_id, members in set_rows.items():
        any_key, strict = Counter(), Counter()
        for _, keys in members:
            found, numbered = set(), set()
            for key in keys:
                found.update(index.get(key, ()))
                if key[0] == "nnr":
                    numbered.update(index.get(key, ()))
            any_key.update(found)
            strict.update(numbered)
        if not any_key:
            continue
        same_code = by_code.get(set_id.casefold(), [])
        own = same_code[0] if len(same_code) == 1 else None
        own_code = code_of[own][0] if own is not None else None

        def same_code_reprints():
            return [e for e in strict if e != own and strict[e] >= MIN_ANCHORS and e in code_of
                    and code_of[e][0].startswith(own_code) and e in has_product
                    and not OTHER_LANGUAGE_EXPANSION.search(code_of[e][0])]

        top, count = any_key.most_common(1)[0]
        rivals = strict if 2 * strict[top] >= count else any_key
        runner_up = max((score for expansion, score in rivals.items() if expansion != top), default=0)
        if (count >= MIN_ANCHORS and count >= MIN_COVERAGE * len(members)
                and rivals[top] >= 2 * runner_up):
            if top == own:
                coded[set_id], reprints[set_id] = own, same_code_reprints()
            elif own is None or not code_of.get(top, ("",))[0].startswith(own_code):
                scored[set_id] = top
            # else: the score names a reprint of this set's own code; leave the set untied.
        elif (own is not None and any_key[own] >= MIN_ANCHORS
              and any_key[own] >= MIN_COVERAGE * len(members)):
            coded[set_id], reprints[set_id] = own, same_code_reprints()
    # An expansion named by a set's own code (or as its reprint) is not open to another set by
    # score; two sets naming one expansion the same way tie neither, as in ``cardtrader_links``.
    claimed = Counter(coded.values())
    claimed.update(e for siblings in reprints.values() for e in siblings)
    by_score = Counter(scored.values())
    mapping = {set_id: e for set_id, e in scored.items() if by_score[e] == 1 and not claimed[e]}
    mapping.update({set_id: e for set_id, e in coded.items() if claimed[e] == 1})
    reasons = Counter()
    # printing index -> [(row, may be priced, print class, how exactly it was found)]
    groups = defaultdict(list)
    for set_id, members in set_rows.items():
        expansion = mapping.get(set_id)
        if expansion is None:
            reasons["set_not_tied"] += len(members)
            continue
        siblings = {code_of[e][1]: e for e in reprints.get(set_id, ()) if claimed[e] == 1}
        blocked = len(siblings) != len(reprints.get(set_id, ()))
        for row, keys in members:
            target, priced = expansion, True
            if reprints.get(set_id):
                named = siblings.get(normalized(row.get("set_name")))
                if named is not None:
                    target = named
                elif blocked or print_class(row.get("card_number")) not in OLD_REGIONAL_CLASSES:
                    priced = False        # could be the original or its same-code reprint
            outcome = "no_cardtrader_printing"
            for key in keys:
                theirs = index.get(key, {}).get(target, [])
                if not theirs:
                    continue
                if len(theirs) != 1:
                    outcome = "several_printings_share_key"
                else:
                    outcome = None
                    # Found by its number, and under our own rarity wording, is the stronger match.
                    exactness = 2 * (key[0] == "nnr") + (key[-1] == normalized(row.get("rarity")))
                    groups[theirs[0]].append((row, priced, print_class(row.get("card_number")), exactness))
                break
            if outcome:
                reasons[outcome if priced else "reprint_shares_set_code"] += 1
    candidates, shared = {}, {}
    for position, found in groups.items():
        # Two of our rows with the same region letters on one CardTrader printing: only the one
        # found more exactly can be it (as ``cardtrader_links``); equally exact, none is.
        members, undecided = [], False
        for print_code in {m[2] for m in found}:
            same = sorted((m for m in found if m[2] == print_code), key=lambda m: -m[3])
            undecided = undecided or (len(same) > 1 and same[0][3] == same[1][3])
            members.append(same[0])
            reasons["several_printings_share_key"] += sum(1 for m in same[1:] if m[1])
        wanted = [m[0] for m in members if m[1]]
        if undecided:
            reasons["several_printings_share_key"] += len(wanted)
            continue
        reasons["reprint_shares_set_code"] += sum(1 for m in members if not m[1])
        if not wanted:
            continue
        together = len(members) > 1
        if together and (not shared_prints or not {m[2] for m in members} <= SHARED_PRINT_CLASSES):
            reasons["several_printings_share_key"] += len(wanted)
            continue
        ids = blueprints[position][4]
        if len(ids) != 1:
            reasons["no_single_cardmarket_id"] += len(wanted)
            continue
        product = products.get(str(ids[0]))
        if not product or product.get("categoryName") != category:
            reasons["product_not_in_cardmarket_file"] += len(wanted)
        elif not all(_same_name(row.get("name"), product.get("name")) for row in wanted):
            reasons["cardmarket_name_differs"] += len(wanted)
        elif versions[(product.get("idExpansion"), normalized(product.get("name")))] - listed - {ids[0]}:
            reasons["cardmarket_version_not_in_cardtrader"] += len(wanted)
        else:
            for row in wanted:
                candidates[row["key"]] = (ids[0], position)
                if together:
                    shared[row["key"]] = ids[0]
    holders = defaultdict(set)
    for product_id, position in candidates.values():
        holders[product_id].add(position)
    links = {key: (product_id, "trend") for key, (product_id, _) in candidates.items()
             if len(holders[product_id]) == 1}
    shared = {key: product_id for key, product_id in shared.items() if key in links}
    reasons["cardmarket_product_shared"] += len(candidates) - len(links)
    report = {"sets_total": len(set_rows), "sets_tied": len(mapping),
              "sets_tied_by_code": sum(1 for s in coded if s in mapping),
              "sets_with_same_code_reprint": sum(1 for s in mapping if reprints.get(s)),
              "linked": len(links), "linked_shared_prints": len(shared),
              "not_linked": {k: v for k, v in sorted(reasons.items()) if v}}
    return links, report, shared


def linked(system_code, rows, blueprints, products, *, editions=False, shared_prints=False):
    """(links, report, shared) by the rule the switches allow. Lorcana always uses the first rule."""
    expansions = getattr(blueprints, "expansions", None)
    if system_code == "YUGIOH" and editions and expansions:
        return edition_links(rows, blueprints, products, expansions, shared_prints=shared_prints)
    links, report = cardtrader_links(system_code, rows, blueprints, products)
    if system_code == "YUGIOH" and editions:
        report["editions"] = "EXPORT_HAS_NO_EXPANSION_CODES"
    return links, report, {}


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
    output = Export()
    # Code and name of each expansion, for ``edition_links``.
    output.expansions = {expansion["id"]: [str(expansion.get("code") or "")[:40],
                                           str(expansion.get("name") or "")[:200]]
                         for expansion in expansions}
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
    rows = Export(rows)
    rows.expansions = _expansions(state.get("expansions"))
    return rows, fetched


def _expansions(value):
    """{expansion_id: (code, name)} from a stored record, or None when absent or damaged."""
    if not isinstance(value, dict) or not value:
        return None
    output = {}
    for expansion, pair in value.items():
        if (not str(expansion).isdigit() or not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(text, str) for text in pair)):
            return None
        output[int(expansion)] = (pair[0], pair[1])
    return output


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
    # A list stored before the edition rule has no expansion codes: read it again once.
    complete = rows is not None and (rows.expansions is not None or not editions_enabled())
    if complete and now - fetched < REFRESH_AFTER:
        return rows, "STORED"
    if client is not None:
        try:
            fresh = await fetch_blueprints(client, system_code, sleep=sleep)
        except Exception as exc:
            log.error("R2_CARDTRADER_LINKS_FETCH_FAILED %s %s", system_code, type(exc).__name__)
        else:
            if storage is not None:
                payload = gzip.compress(json.dumps(
                    {"schema": SCHEMA, "fetched_at": now.isoformat(), "blueprints": fresh,
                     "expansions": getattr(fresh, "expansions", None) or {}},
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
