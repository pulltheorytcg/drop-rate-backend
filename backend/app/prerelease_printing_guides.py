"""Pre-release stamped Dragon Ball printings priced from their own Cardmarket product.

Why (owner, 24 Dec 2026: "Let's get pricing on everything then"): on 24 Dec the coverage
receipt listed 2,331 English Fusion World and 2,679 English Masters printings as
PROVIDER_MAPPING_REQUIRED. Read-only diagnosis on 24 Dec found 1,002 of the Fusion World
rows in Bandai's four "Release Event Pack" checklists and about 1,500 of the Masters rows
numbered ``<card>_PR``. Neither has a release code the older adapters read, so every one of
them was refused before any product was looked at (``exact_printing_guides`` reason
``set_not_tied``; the Masters bridge keys on rarity, which a stamp does not change).

What these printings are, checked by eye on 24 Dec against Bandai's own card pictures:
Fusion World "Release Event Pack" FB03/FB05 cards carry the release's "Release Event" stamp and
Masters Series 6/7 "_PR" cards the "Series 6/7 Pre-Release" stamp; otherwise each is the base
card. CardTrader files exactly that
printing as its own blueprint ("Pre-Release Stamped") in its own expansion per release, with
the Cardmarket product of the stamped card. Cardmarket keeps those products in their own
pre-release expansion ("Pre-Release Pack - FB01 Awakened Pulse", "Series 7 Pre-Release Set"),
apart from the base cards.

A library printing is linked only when every check holds; anything else stays unpriced and
is counted with its reason:

* its set is one of the reviewed sets below (set id and set name must both match), its card is
  from a reviewed release, and the CardTrader expansions reviewed for that set still exist with
  the same id, code and name;
* Fusion World: the printing id is ``<set>:<number>_p<n>`` and the number is held by exactly
  one printing of the set. Masters: the card number is exactly ``<number>_PR`` (a set that
  also lists ``<number>_PR02`` or later for the same card is refused: two stamps of one card
  are never told apart), one row, or the two faces of one Leader;
* across the set's reviewed CardTrader expansions exactly one blueprint carries the number,
  its version says "Pre-Release Stamp(ed)", it is offered in English, and it lists exactly
  one Cardmarket product ID;
* that product is a Dragon Ball single in Cardmarket's own file, in the one Cardmarket
  expansion all of the CardTrader expansion's IDs fall in, an expansion Cardmarket sells as
  English (Fusion World: its packs carry no region marker; Masters: nothing in it carries a
  region marker), and dedicated to the stamped cards: at least 80% of its singles are
  the CardTrader expansion's own products (a base set's expansion fails this);
* Cardmarket's name (and number, where Cardmarket prints it) equals CardTrader's and ours;
  for Masters the name is also the only single of that name in the pre-release expansion;
* no other printing claims the product (two claims price neither).

Where an older adapter already prices the printing, both must name the same product or the
printing is not priced. Quotes are Cardmarket's current trend only (no 30-day fallback),
``match_basis`` ``CARDTRADER_PRERELEASE_STAMPED_CARDMARKET_ID`` and the existing exact-printing
mark (``exact_printing_basis`` = ``exact_printing_guides.BASIS``, route
``CARDTRADER_PRERELEASE_STAMPED``), ``physical_valuation_eligible=false``: they are read by
exactly the rules that already read exact-printing quotes; no display rule changes. Their own
``match_basis`` keeps ``exact_printing_guides.withhold_shared`` (which would take the two faces of
a Masters Leader for two printings) off them; ``withhold_shared`` here does that job.

Switch ``TCG_PRERELEASE_PRINTING_GUIDES_ENABLED`` (default off): off, nothing here runs and
CardTrader is not asked. The CardTrader export (one list of expansions and one request per
reviewed expansion, 5 in all) is kept in private storage and read again weekly, as
``exact_printing_guides`` does. The operator bulk hold pauses the rule; a stored pre-release
price is then kept as it is, never cleared for lack of data.

Sources and terms relied on: CardTrader API v2 (https://www.cardtrader.com/docs/api/full/reference,
token of our own account) and Cardmarket's public product catalogue files
(https://downloads.s3.cardmarket.com/productCatalog/), both already used by this service.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal

from . import exact_printing_guides as exact

log = logging.getLogger(__name__)

SETTING = "TCG_PRERELEASE_PRINTING_GUIDES_ENABLED"
ROUTE = "CARDTRADER_PRERELEASE_STAMPED"
MATCH_BASIS = "CARDTRADER_PRERELEASE_STAMPED_CARDMARKET_ID"
KIND = "prerelease_stamped"
STATE = "PRERELEASE_STAMPED"  # storage name: job-state/exact-printings-prerelease-stamped
MASTERS = "DRAGON_BALL_SUPER_MASTERS"
FUSION = "DRAGON_BALL_SUPER_FUSION_WORLD"
CARDTRADER_GAME = 9
CATEGORY = (1049, "Dragon Ball Super Singles")
STAMP = re.compile(r"\s*pre-?release stamp(?:ed)?\s*", re.I)
FUSION_NUMBER = r"(?:FB|SB)\d{2}-\d{3}"
FUSION_PRODUCT = re.compile(r"(.+?)(?: // .+)? \(\s*(" + FUSION_NUMBER + r")\s*\) \[Fusion World\]")
MAX_BLUEPRINTS = 5_000
PACE_SECONDS = 0.35
FIELDS = (("trend", "Normal"), ("trend-foil", "Holofoil"))
DEDICATED_SHARE = 0.8

# Reviewed 24 Dec 2026 against the CardTrader expansion list and Cardmarket files of that day,
# and by eye: every link this rule made on 24 Dec was replayed, Bandai's picture was set beside
# CardTrader's, and a release is listed here only when every one of its pairs showed the same
# stamp on the same art (docs/PRERELEASE_PRINTING_GUIDES_20261224.md). Left out on purpose:
#   FB01, FB02: Bandai printed two different stamps ("Pre Release" / "PRERELEASE", "Release
#     Event" / "PRERELEASE") for cards CardTrader files under one blueprint: not told apart.
#   FB04, FB06 to FB11, SB01, SB02: CardTrader lists no Cardmarket ID for their stamped cards.
#   Masters Series 8 and Draft Box 04: Bandai's "_PR" there is often another promo (Ultra-Bout,
#     Judge, Zenkai EX reprint), not the pre-release stamp. Series 9 and Draft Box 05: no link.
# A release key -> the CardTrader expansion (id, code, name) of its pre-release stamped cards.
FUSION_EXPANSIONS = {
    "FB03": (3856, "fb03p", "Fusion World: Raging Roar Pre-Release"),
    "FB05": (4081, "fb05p", "Fusion World: New Adventure Pre-Release"),
}
# Bandai's English Release Event Pack checklist: (set name, the reviewed releases whose stamped
# cards it holds). Its other releases' cards are refused ("release_not_reviewed").
FUSION_SETS = {
    "583902": ("Release Event Pack [FB01 - FB05]", ("FB03", "FB05")),
}
# Masters booster checklists whose "_PR" printings are the release's pre-release stamp:
# set id -> (set name, card-number family, CardTrader expansion).
MASTERS_SETS = {
    "428006": ("Series 6 Booster -DESTROYER KINGS-", "BT6", (2738, "bt6p", "Series 6 Pre-Release Promos")),
    "428007": ("Series 7 Booster -ASSAULT OF THE SAIYANS-", "BT7", (2707, "bt7p", "Series 7 Pre-Release Promos")),
}
REGION = re.compile(r"\((Non-English|Japanese|Asia Region Legal?)\)\s*$", re.I)


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def reviewed_expansions() -> dict[int, tuple[str, str]]:
    """{CardTrader expansion id: (code, name)} of every reviewed expansion."""
    rows = {eid: (code, name) for eid, code, name in FUSION_EXPANSIONS.values()}
    rows.update({eid: (code, name) for _, _, (eid, code, name) in MASTERS_SETS.values()})
    return rows


def in_scope(ref) -> bool:
    """A library row this rule is about (whether or not it can be linked)."""
    if ref.get("provider") != "Bandai Official" or ref.get("language") != "English":
        return False
    sets = FUSION_SETS if ref.get("system_code") == FUSION else MASTERS_SETS if ref.get("system_code") == MASTERS else {}
    entry = sets.get(str(ref.get("set_id") or ""))
    return bool(entry) and entry[0] == ref.get("set_name")


def reduce_blueprints(blueprints) -> list[list]:
    """[expansion_id, name, collector_number, version, [cardmarket ids], [languages]]."""
    output = []
    for row in blueprints if isinstance(blueprints, list) else []:
        if not isinstance(row, dict):
            continue
        properties = row.get("fixed_properties") if isinstance(row.get("fixed_properties"), dict) else {}
        expansion, name = row.get("expansion_id"), row.get("name")
        if type(expansion) is not int or not isinstance(name, str):
            continue
        ids = row.get("card_market_ids")
        if not isinstance(ids, list) or any(type(i) is not int or i <= 0 for i in ids):
            ids = []
        languages = []
        for editable in row.get("editable_properties") if isinstance(row.get("editable_properties"), list) else []:
            if isinstance(editable, dict) and editable.get("name") == "dragonball_language":
                values = editable.get("possible_values")
                languages = [str(v) for v in values if isinstance(v, str)][:16] if isinstance(values, list) else []
        output.append([expansion, name[:300], str(properties.get("collector_number") or "").strip()[:40],
                       str(row.get("version") or "")[:200], ids[:6], languages])
    return output


async def fetch_printings(client, _state=STATE, *, sleep=asyncio.sleep) -> dict:
    """{"expansions": {id: [code, name]}, "blueprints": [...]}: the reviewed expansions only."""
    reviewed = reviewed_expansions()
    listed = {row["id"]: row for row in await client.list_expansions()
              if isinstance(row, dict) and row.get("game_id") == CARDTRADER_GAME and type(row.get("id")) is int}
    expansions, blueprints = {}, []
    for expansion_id in sorted(reviewed):
        row = listed.get(expansion_id)
        if row is None:
            continue
        expansions[str(expansion_id)] = [str(row.get("code") or "")[:40], str(row.get("name") or "")[:200]]
        reduced = reduce_blueprints(await client.list_blueprints(expansion_id=expansion_id))
        blueprints.extend(item for item in reduced if item[0] == expansion_id)
        if len(blueprints) > MAX_BLUEPRINTS:
            raise ValueError("CardTrader export exceeds limit")
        await sleep(PACE_SECONDS)
    if not blueprints:
        raise ValueError("Empty CardTrader export")
    return {"expansions": expansions, "blueprints": blueprints}


def _masters_number(value, family):
    """(family, number) from "004", "BT7-004" or "BT7-004_PR"; None for anything else."""
    text = str(value or "").strip().upper()
    match = re.fullmatch(r"(?:([A-Z]+\d+)-)?(\d{2,3})", text)
    if not match or (match[1] and match[1] != family):
        return None
    return family, int(match[2])


def _product_expansions(blueprints, singles):
    """{CardTrader expansion: its dedicated Cardmarket expansion, or None}.

    Dedicated: every Cardmarket ID the CardTrader expansion lists (and Cardmarket's file
    holds) falls in one Cardmarket
    expansion, and at least ``DEDICATED_SHARE`` of that expansion's singles are those IDs. A
    base set's expansion (every card of the release) never passes: on 24 Dec the reviewed
    pre-release expansions scored 86% to 100%, their base sets under 60%.
    """
    seen, ids = defaultdict(set), defaultdict(set)
    for expansion, _, _, _, product_ids, _ in blueprints:
        for product_id in product_ids:
            product = singles.get(str(product_id))
            if product:  # an ID missing from Cardmarket's file is refused on its own row
                seen[expansion].add(product.get("idExpansion"))
                ids[expansion].add(str(product_id))
    members = defaultdict(set)
    for product in singles.values():
        members[product.get("idExpansion")].add(str(product.get("idProduct")))
    result = {}
    for expansion, found in seen.items():
        if len(found) != 1:
            result[expansion] = None
            continue
        target = next(iter(found))
        share = len(members[target] & ids[expansion]) / max(len(members[target]), 1)
        result[expansion] = target if share >= DEDICATED_SHARE else None
    return result


def _english_expansion(system_code, expansion, packaging, singles) -> bool:
    """Cardmarket sells this expansion as English (see the module text)."""
    if system_code == FUSION:
        return exact.expansion_regions(FUSION, packaging).get(expansion) == "English"
    rows = [p for p in (packaging.values() if isinstance(packaging, dict) else packaging)
            if p.get("idExpansion") == expansion]
    rows += [p for p in singles.values() if p.get("idExpansion") == expansion]
    return bool(rows) and not any(REGION.search(str(p.get("name") or "")) for p in rows)


def prerelease_links(references, printings, singles, packaging):
    """({(provider, language, provider_id): link}, report). Pure: no I/O."""
    from .masters_cardtrader_market import official_printing

    reasons = defaultdict(Counter)
    expansions = printings.get("expansions") or {}
    reviewed = reviewed_expansions()
    trusted = {int(eid) for eid, value in expansions.items()
               if int(eid) in reviewed and list(value) == list(reviewed[int(eid)])}
    blueprints = [row for row in printings.get("blueprints") or [] if row[0] in trusted]
    cm_expansion = _product_expansions(blueprints, singles)
    by_expansion = defaultdict(list)
    for row in blueprints:
        by_expansion[row[0]].append(row)
    groups = defaultdict(list)
    for ref in references:
        if in_scope(ref):
            groups[(ref["system_code"], ref["set_id"])].append(ref)
    candidates = {}
    for (system_code, set_id), refs in groups.items():
        if system_code == FUSION:
            wanted = [FUSION_EXPANSIONS[code][0] for code in FUSION_SETS[set_id][1]]
            numbers = Counter(str(ref.get("card_number") or "") for ref in refs)
            units = []
            for ref in refs:
                number = str(ref.get("card_number") or "")
                if (not re.fullmatch(FUSION_NUMBER, number)
                        or not re.fullmatch(re.escape(f"{set_id}:{number}") + r"_p[1-9]\d*", str(ref.get("provider_id")))):
                    reasons[system_code]["printing_id_not_understood"] += 1
                elif number[:4] not in FUSION_SETS[set_id][1]:
                    reasons[system_code]["release_not_reviewed"] += 1
                elif numbers[number] != 1:
                    reasons[system_code]["several_printings_of_one_number"] += 1
                else:
                    units.append((number, ref["name"], [ref]))
            found_for = lambda number: [row for eid in wanted for row in by_expansion.get(eid, ())
                                        if row[2] == number]
        else:
            _, family, (expansion_id, _, _) = MASTERS_SETS[set_id]
            wanted = [expansion_id]
            stamped = defaultdict(list)
            for ref in refs:
                match = re.fullmatch(rf"({family}-\d{{2,3}})_PR(\d*)", str(ref.get("card_number") or ""))
                if match:
                    stamped[match[1]].append((match[2], ref))
            units = []
            for base, items in stamped.items():
                plain = [ref for suffix, ref in items if suffix == ""]
                if not plain:
                    continue
                if any(suffix for suffix, _ in items):
                    reasons[system_code]["several_stamps_of_one_number"] += len(plain)
                    continue
                identity = official_printing(plain)
                if identity is None:
                    reasons[system_code]["printing_id_not_understood"] += len(plain)
                    continue
                units.append((base, identity[0], identity[1]))
            found_for = lambda number, family=family: [
                row for eid in wanted for row in by_expansion.get(eid, ())
                if _masters_number(row[2], family) == _masters_number(number, family)]
        # Every reviewed expansion of the set must still be CardTrader's own: one renamed or
        # gone fails the whole set closed (a number could otherwise be missed in it, unseen).
        if not all(eid in trusted for eid in wanted):
            reasons[system_code]["cardtrader_expansion_unavailable"] += sum(len(m) for *_, m in units)
            continue
        for number, name, members in units:
            outcome, product, row = _link_one(system_code, number, name, found_for(number), cm_expansion,
                                              singles, packaging)
            if outcome:
                reasons[system_code][outcome] += len(members)
                continue
            for member in members:
                candidates[(member["provider"], member["language"], member["provider_id"])] = {
                    "product": product, "kind": KIND, "route": ROUTE, "cardtrader_expansion_id": row[0],
                    "cardmarket_region": "English", "printing": (system_code, member["set_id"], number)}
    holders = defaultdict(set)
    for link in candidates.values():
        holders[str(link["product"]["idProduct"])].add(link["printing"])
    links = {}
    for key, link in candidates.items():
        if len(holders[str(link["product"]["idProduct"])]) == 1:
            links[key] = link
        else:
            reasons[link["printing"][0]]["cardmarket_product_shared"] += 1
    linked = Counter(key_link["printing"][0] for key_link in links.values())
    report = {system: {"linked": linked[system], "not_linked": dict(sorted(reasons[system].items()))}
              for system in (FUSION, MASTERS) if linked[system] or reasons[system]}
    return links, report


def _link_one(system_code, number, name, found, cm_expansion, singles, packaging):
    """(reason, None, None) or (None, the stamped printing's Cardmarket product, its blueprint)."""
    if not found:
        return "no_cardtrader_printing", None, None
    if len(found) != 1:
        return "several_cardtrader_printings", None, None
    row = found[0]
    _, their_name, _, version, ids, languages = row
    if not STAMP.fullmatch(version or ""):
        return "not_a_prerelease_stamp", None, None
    if "en" not in languages:
        return "language_not_offered", None, None
    if len(ids) != 1:
        return "no_cardmarket_id" if not ids else "several_cardmarket_ids", None, None
    product = singles.get(str(ids[0]))
    if not product or (product.get("idCategory"), product.get("categoryName")) != CATEGORY:
        return "product_not_in_cardmarket_file", None, None
    expansion = product.get("idExpansion")
    if type(expansion) is not int or expansion <= 0 or cm_expansion.get(row[0]) != expansion:
        return "cardmarket_expansion_not_dedicated", None, None
    if not _english_expansion(system_code, expansion, packaging, singles):
        return "cardmarket_expansion_not_english", None, None
    mine = exact.normalized(name)
    if system_code == FUSION:
        parsed = FUSION_PRODUCT.fullmatch(str(product.get("name") or ""))
        if not parsed or parsed[2] != number:
            return "cardmarket_name_or_number_differs", None, None
        theirs = {exact.normalized(parsed[1]), exact.normalized(their_name)}
    else:
        theirs = {exact.normalized(product.get("name")), exact.normalized(their_name)}
        same_name = [p for p in singles.values() if p.get("idExpansion") == expansion
                     and exact.normalized(p.get("name")) == mine]
        if len(same_name) != 1:
            return "name_not_unique_in_cardmarket_expansion", None, None
    if not mine or theirs != {mine}:
        return "name_differs", None, None
    return None, product, row


def quotes_for(ref, link, price, observed, conversion) -> list[dict]:
    """The printing's guide quotes from its exact product's current trend. [] when there is none."""
    product = link["product"]
    if (not isinstance(price, dict) or price.get("idCategory") != product.get("idCategory")
            or str(price.get("idProduct")) != str(product.get("idProduct"))):
        return []
    quotes = []
    for field, finish in FIELDS:
        value = price.get(field)
        try:
            if value is None or isinstance(value, bool):
                continue
            euro = int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if not 0 < euro <= 1_000_000_000:
                continue
            gbp = int((Decimal(euro) * conversion.rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if gbp <= 0:
                continue
        except (ValueError, TypeError, ArithmeticError):
            continue
        quotes.append({
            "source": exact.SOURCE, "product_id": str(product["idProduct"]), "expansion_id": product["idExpansion"],
            "source_field": field, "finish": finish,
            "original_currency": "EUR", "original_minor": euro, "price_gbp_minor": gbp,
            "observed_at": observed.isoformat(),
            "valuation_role": "MIXED_LANGUAGE_REFERENCE",
            "physical_language_confirmed": False, "condition_specific": False,
            "physical_valuation_eligible": False,
            "reference_language": "English", "marketplace_region_label": link["cardmarket_region"],
            "match_basis": MATCH_BASIS, "exact_printing_basis": exact.BASIS,
            "exact_printing_kind": KIND, "exact_printing_route": ROUTE,
            "cardtrader_expansion_id": link["cardtrader_expansion_id"],
            "reference_printing_id": ref["provider_id"], "reference_rarity": ref.get("rarity"),
            "reference_identity": {key: ref[key] for key in ("name", "set_id", "card_number", "set_name")},
            "fx_rate_to_gbp": str(conversion.rate), "fx_source": conversion.source,
            "fx_effective_at": conversion.effective_at.isoformat(),
            "fx_retrieved_at": conversion.retrieved_at.isoformat()})
    return quotes


def reconcile(ref, legacy_quotes, link, price, observed, conversion):
    """(quotes to store, outcome), as ``exact_printing_guides.reconcile`` with this rule's quotes."""
    legacy_quotes = list(legacy_quotes or [])
    if link is None:
        return legacy_quotes, "legacy"
    if not legacy_quotes:
        quotes = quotes_for(ref, link, price, observed, conversion)
        return quotes, "added" if quotes else "no_trend"
    if {str(q.get("product_id")) for q in legacy_quotes} != {str(link["product"]["idProduct"])}:
        return [], "disagree"
    return [dict(q, exact_printing_basis=exact.BASIS, exact_printing_kind=KIND,
                 exact_printing_route=ROUTE) for q in legacy_quotes], "confirmed"


def withhold_shared(values: list[tuple], now) -> int:
    """Clear this rule's quotes whose product another printing in the same write also carries.

    ``values`` rows: provider id at 3, quotes at 4, set id at 11, card number at 12. The two
    faces of one Leader (same set and number) are one printing.
    """
    from datetime import timedelta

    holders = defaultdict(set)
    for row in values:
        for quote in row[4]:
            holders[(str(quote.get("product_id")), quote.get("source_field"))].add((row[1], row[11], row[12]))
    cleared = 0
    for index, row in enumerate(values):
        if any(q.get("exact_printing_route") == ROUTE
               and len(holders[(str(q.get("product_id")), q.get("source_field"))]) > 1 for q in row[4]):
            values[index] = (*row[:4], [], None, None, None, row[8], now + timedelta(days=1), *row[10:])
            cleared += 1
    return cleared


async def links_for(references, singles, packaging, *, client, storage=None, now=None, sleep=asyncio.sleep):
    """(links, report) for a price refresh. Never raises; off: ({}, {"status": "DISABLED"}).

    ``report["keep_stored"]`` is True when the rule is on but could not run (bulk hold,
    CardTrader and stored copy unavailable, failure): the caller then keeps every stored
    pre-release price in scope exactly as it is.
    """
    if not enabled():
        return {}, {"status": "DISABLED"}
    try:
        from .database_capacity import operator_bulk_hold_requested
        if operator_bulk_hold_requested():
            return {}, {"status": "BULK_HOLD", "keep_stored": True}
    except Exception as exc:  # pragma: no cover - the hold reader itself never raises
        log.error("PRERELEASE_PRINTINGS_HOLD_READ_FAILED %s", type(exc).__name__)
        return {}, {"status": "FAILED", "keep_stored": True}
    try:
        if storage is None:
            from .object_storage import configured_object_storage
            storage = configured_object_storage()
    except Exception as exc:
        log.error("PRERELEASE_PRINTINGS_STORAGE_UNAVAILABLE %s", type(exc).__name__)
        storage = None
    try:
        printings, status = await exact.printings_for(STATE, storage=storage, client=client, now=now,
                                                      sleep=sleep, fetch=fetch_printings)
        if printings is None:
            return {}, {"status": status, "keep_stored": True}
        links, report = prerelease_links(references, printings, singles, packaging)
    except Exception as exc:
        log.error("PRERELEASE_PRINTINGS_LINK_FAILED %s", type(exc).__name__)
        return {}, {"status": "FAILED", "reason": type(exc).__name__, "keep_stored": True}
    return links, {"status": status, "by_game": report, "keep_stored": False}
