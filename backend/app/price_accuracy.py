"""Price accuracy report: pure checks over rows that were already read.

Measures stored reference prices; it never changes one. Nothing here touches a
database, a provider or the network: ``price_accuracy_reader`` reads the rows
(read-only) and this module counts them, so every check runs on fixture rows.

The rules applied are the app's own, imported or mirrored one for one:
- a Cardmarket guide is current for 7 days and until it expires (rule 4 of
  docs/PRICING_RULES.md, as in ``catalogue_coverage.COVERAGE_SQL``);
- a stored price counts only for the card identity it was saved for (the join
  rules of ``COVERAGE_SQL``);
- a UK eBay asking average is current under ``asking_cache_join``;
- eBay against Cardmarket uses ``reference_asking_display.cardmarket_check``.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from .reference_asking_display import (
    ASKING_FINISHES, ASKING_MAX_AGE, ASKING_METHOD_VERSION, ASKING_SOURCE,
    CARDMARKET_SOURCES, cardmarket_check,
)

SCHEMA_VERSION = 1
DEFAULT_SEED = 20261202
GUIDE_MAX_AGE = timedelta(days=7)
ALL_LANGUAGES = "All languages"
# Never a displayed UK value (docs/PRICING_RULES.md rules 2 and 3).
MODEL_SOURCE = "DROP_RATE_COMPUTED_MARKET_V1"
MASTERS_SINGLETON = "CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID"
BULK_SINGLES = "CARDMARKET_BULK_SINGLES"
IDENTITY_KEYS = ("name", "set_id", "card_number", "set_name")
ASKING_IDENTITY_KEYS = IDENTITY_KEYS + ("finish", "rarity")
# Value bands in pence: under 3 pounds, 3 to under 20, 20 to under 100, 100 or more.
BANDS = (("Under £3", 0, 300), ("£3 to £20", 300, 2000),
         ("£20 to £100", 2000, 10000), ("Over £100", 10000, None))
SAMPLE_PER_GAME = 20
TOP = 20
EXAMPLE_CARDS = 6


def _time(value):
    """An aware datetime from a database value or ISO text, else None."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _positive(value):
    """A positive whole number of pence, else None."""
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def number_alias(card_number):
    """Python twin of ``reference_asking_display.reference_number_alias``."""
    text = re.sub(r"_p[0-9]+$", "", str(card_number or "").split("/")[0], flags=re.I)
    text = "".join(c for c in text if c.isalnum()).lower()
    return re.sub(r"^0+([0-9])", r"\1", text)


def band_of(minor):
    for name, low, high in BANDS:
        if minor >= low and (high is None or minor < high):
            return name
    raise ValueError("A stored value must be positive")


def within(stored, real, percent):
    """True when ``stored`` is within plus or minus ``percent`` of ``real``."""
    return abs(stored - real) * 100 <= percent * real


# ---------------------------------------------------------------- set codes

_CODE = re.compile(r"[A-Za-z]{1,5}-?[0-9]{1,3}")
_BRACKET = re.compile(r"\[([^\]]+)\]")
_PREFIX = re.compile(r"^([A-Za-z]{1,5})-?([0-9]{0,3})-[0-9]")


def _code(letters, digits):
    return letters.upper() + (str(int(digits)) if digits else "")


def set_codes(set_id, set_name):
    """Printed set codes of a release: ``[OP-01]``, ``[OP15-EB04]``, id ``BT1``."""
    found = set()
    for text in _BRACKET.findall(str(set_name or "")):
        found.update(_CODE.findall(text))
    set_id = str(set_id or "")
    if re.fullmatch(r"[A-Za-z]{1,5}-?[0-9]{1,3}(-[A-Za-z]{1,5}-?[0-9]{1,3})*", set_id):
        found.update(_CODE.findall(set_id))
    codes = set()
    for token in found:
        letters, digits = re.fullmatch(r"([A-Za-z]+)-?([0-9]+)", token).groups()
        codes.add(_code(letters, digits))
    return codes


def number_prefix(card_number):
    """The set code a collector number starts with (``OP01-001`` gives ``OP1``)."""
    match = _PREFIX.match(str(card_number or "").strip())
    return _code(match[1], match[2]) if match else None


def set_match(card):
    """MATCH, MISMATCH, or NOT_CHECKABLE when either side prints no code."""
    prefix = number_prefix(card["card_number"])
    codes = set_codes(card["set_id"], card["set_name"])
    if not prefix or not codes or not re.search(r"[0-9]", prefix):
        return "NOT_CHECKABLE", prefix, codes
    return ("MATCH" if prefix in codes else "MISMATCH"), prefix, codes


# ------------------------------------------------------------- stored rows

def _guide_candidate(row, prefix, identity, rarity, now, *, identity_required):
    """One stored guide row (market ``p_`` or catalogue ``b_``) for this card."""
    minor = _positive(row.get(prefix + "minor"))
    quotes = row.get(prefix + "quotes") or []
    if minor is None or not quotes:
        return None
    first = quotes[0] if isinstance(quotes[0], dict) else {}
    source = str(first.get("source") or "")
    applies = True
    if first.get("match_basis") == MASTERS_SINGLETON and rarity != first.get("reference_rarity"):
        applies = False
    if (identity_required or source == BULK_SINGLES) and first.get("reference_identity") != identity:
        applies = False
    updated, expires = _time(row.get(prefix + "updated")), _time(row.get(prefix + "expires"))
    fresh = bool(updated and expires and updated >= now - GUIDE_MAX_AGE and expires > now)
    products = []
    for quote in quotes:
        if not isinstance(quote, dict) or "CARDMARKET" not in str(quote.get("source") or ""):
            continue
        product = str(quote.get("product_id") or "")
        if not product.isdigit() or int(product) <= 0:
            continue
        if "price_gbp_minor" in quote and quote["price_gbp_minor"] is not None \
                and _positive(quote["price_gbp_minor"]) is None:
            continue
        products.append((product, str(quote.get("source_field") or "")))
    return {"minor": minor, "source": source, "applies": applies, "fresh": fresh,
            "cardmarket": source in CARDMARKET_SOURCES,
            "usable": source != MODEL_SOURCE and "TCGPLAYER" not in source,
            "updated_at": updated, "checked_at": _time(row.get(prefix + "checked")),
            "products": sorted(set(products))}


def _asking(row, identity, digital, now):
    """The card's UK asking row, judged by every rule except the group count."""
    minor = _positive(row.get("a_minor"))
    observed, expires = _time(row.get("a_observed")), _time(row.get("a_expires"))
    if row.get("a_minor") is None and observed is None:
        return None
    evidence = row.get("a_evidence") if isinstance(row.get("a_evidence"), dict) else {}
    high, listings, sellers = row.get("a_high"), row.get("a_listings"), row.get("a_sellers")
    in_time = bool(observed and expires and now - ASKING_MAX_AGE <= observed <= now
                   and now < expires <= observed + ASKING_MAX_AGE)
    eligible = bool(
        minor and type(high) is int and high >= minor
        and type(listings) is int and type(sellers) is int and 3 <= sellers <= listings
        and row.get("a_method") == ASKING_METHOD_VERSION and row.get("a_currency") == "GBP"
        and evidence.get("source") == ASKING_SOURCE
        and evidence.get("shipping_basis") == "ITEM_PLUS_SHIPPING"
        and evidence.get("shipping_context") == "CONFIGURED_SHOP_POSTCODE_BENCHMARK"
        and evidence.get("condition") == "Near Mint" and evidence.get("finish") in ASKING_FINISHES
        and not digital and row.get("a_identity") == identity
        and evidence.get("matching_reference_evidence") is not None
        and evidence.get("matching_reference_evidence") == row.get("current_matching_evidence"))
    return {"minor": minor, "sellers": sellers, "listings": listings, "observed_at": observed,
            "checked_at": _time(row.get("a_checked")), "in_time": in_time, "eligible": eligible,
            "group_count": evidence.get("reference_group_count"), "current": False}


class Accumulator:
    """Folds read batches into compact per-card facts, then builds the report."""

    def __init__(self, now):
        self.now = now
        self.cards = []
        self.storage = []
        self.groups = Counter()

    def add_cards(self, rows):
        for row in rows:
            row = dict(row)
            identity = {key: row.get(key) for key in IDENTITY_KEYS}
            digital = bool(row.get("digital"))
            group = (row["provider"], row["system_code"], row["language"], row.get("set_id"),
                     number_alias(row.get("card_number")))
            self.groups[group] += 1
            candidates = [c for c in (
                _guide_candidate(row, "p_", identity, row.get("rarity"), self.now, identity_required=False),
                _guide_candidate(row, "b_", identity, row.get("rarity"), self.now, identity_required=True),
            ) if c]
            usable = [c for c in candidates if c["applies"] and c["usable"]]
            guide = next((c for c in usable if c["fresh"]), usable[0] if usable else None)
            self.cards.append({
                "kind": "CARD", "system_code": row["system_code"], "language": row["language"],
                "key": "|".join((row["provider"], row["system_code"], row["language"], row["provider_id"])),
                "name": row.get("name"), "set_id": row.get("set_id"), "set_name": row.get("set_name"),
                "card_number": row.get("card_number"), "finish": row.get("finish"),
                "rarity": row.get("rarity"), "digital": digital, "guide": guide,
                "checks": [c["checked_at"] for c in candidates if c["checked_at"]],
                "stale_identity": any(not c["applies"] for c in candidates),
                "products": sorted({(pid, field, c["fresh"]) for c in usable for pid, field in c["products"]}),
                "asking": _asking(row, dict(identity, finish=row.get("finish"), rarity=row.get("rarity")),
                                  digital, self.now),
                "group": group,
            })

    def add_storage(self, rows):
        """Cardmarket guides of the storage-file games (Magic, Yu-Gi-Oh!, Lorcana)."""
        for row in rows:
            minor = _positive(row.get("market_value_minor"))
            observed, expires = _time(row.get("observed_at")), _time(row.get("expires_at"))
            if minor is None:
                continue
            fresh = bool(observed and expires and expires > self.now
                         and observed > self.now - GUIDE_MAX_AGE)
            product = str(row.get("cardmarket_product_id"))
            self.storage.append({
                "kind": "STORAGE", "system_code": row["system_code"], "language": ALL_LANGUAGES,
                "key": row["reference_key"], "name": None, "set_id": None, "set_name": None,
                "card_number": None, "finish": row.get("finish"), "rarity": None, "digital": False,
                "guide": {"minor": minor, "source": BULK_SINGLES, "cardmarket": True, "fresh": fresh,
                          "updated_at": observed, "checked_at": _time(row.get("checked_at"))},
                "checks": [t for t in (_time(row.get("checked_at")),) if t],
                "stale_identity": False, "asking": None,
                "products": [(product, str(row.get("source_field") or ""), fresh)],
            })

    def facts(self):
        """Every fact, with the asking group-count rule applied (all cards are in)."""
        for card in self.cards:
            asking = card["asking"]
            if asking:
                asking["current"] = bool(asking["eligible"] and asking["in_time"]
                                         and asking["group_count"] == self.groups[card["group"]])
        return self.cards + self.storage

    def report(self, coverage, *, seed=DEFAULT_SEED, data_source="DATABASE"):
        return build_report(self.facts(), coverage, now=self.now, seed=seed, data_source=data_source)


# ------------------------------------------------------------------ checks

def _line(fact):
    return fact["system_code"], fact["language"]


def stored_value(fact, now):
    """The current value the app would show first for this card, or None.

    A current asking average comes first unless the app's own Cardmarket check
    holds it; then a current guide. Expired evidence is never a current value.
    """
    if fact["digital"]:
        return None
    asking, guide = fact["asking"], fact["guide"]
    guide_now = guide if guide and guide["fresh"] else None
    if asking and asking["current"]:
        held = guide_now and guide_now["cardmarket"] and cardmarket_check(
            asking["minor"], _guide_row(guide_now), now)["status"] == "DISAGREES"
        if not held:
            return {"minor": asking["minor"], "source": f"UK eBay asking ({asking['sellers']} sellers)",
                    "kind": "EBAY_ASKING", "date": asking["observed_at"]}
    if guide_now:
        return {"minor": guide_now["minor"], "source": guide_now["source"],
                "kind": "CARDMARKET_GUIDE" if guide_now["cardmarket"] else "OTHER_GUIDE",
                "date": guide_now["updated_at"]}
    return None


def _guide_row(guide):
    return {"market_value_minor": guide["minor"], "market_value_source": guide["source"],
            "pricing_updated_at": guide["updated_at"]}


def _label(fact):
    """How a person finds the card. Storage-file cards have no name in SQL."""
    if fact["kind"] == "STORAGE":
        product = fact["products"][0][0] if fact["products"] else "?"
        return {"name": f"Cardmarket product {product}", "set_name": None, "card_number": None,
                "finish": fact["finish"], "rarity": None, "reference": fact["key"][:14]}
    return {key: fact[key] for key in ("name", "set_name", "card_number", "finish", "rarity")} | {
        "reference": fact["key"].split("|")[-1]}


def freshness(facts, now):
    lines = defaultdict(lambda: {"guides": 0, "guides_expired": 0, "asking": 0, "asking_current": 0,
                                 "asking_expired": 0, "identity_changed": 0, "oldest": None, "newest": None})
    for fact in facts:
        if fact["digital"]:
            continue
        line = lines[_line(fact)]
        stamps = list(fact["checks"])
        if fact["guide"]:
            line["guides"] += 1
            line["guides_expired"] += not fact["guide"]["fresh"]
        if fact["stale_identity"]:
            line["identity_changed"] += 1
        asking = fact["asking"]
        if asking:
            line["asking"] += 1
            line["asking_current"] += asking["current"]
            line["asking_expired"] += not asking["in_time"]
            if asking["checked_at"]:
                stamps.append(asking["checked_at"])
        for stamp in stamps:
            line["oldest"] = stamp if line["oldest"] is None else min(line["oldest"], stamp)
            line["newest"] = stamp if line["newest"] is None else max(line["newest"], stamp)
    return [{"system_code": system, "language": language, **{
        key: (value.isoformat() if isinstance(value, datetime) else value) for key, value in line.items()},
        "expired": line["guides_expired"] + line["asking_expired"]}
        for (system, language), line in sorted(lines.items())]


# Fields that name a printing. A Japanese row may carry a translated name or
# set name, so those two never make a cross-language pair a different printing.
PRINTING_KEYS = ("card_number", "finish", "rarity")
DIFFERENT_PRINTING = "DIFFERENT_PRINTING"
LANGUAGE_ONLY = "LANGUAGE_ONLY"
FINISH_FIELDS = "FINISH_FIELDS"
FACES_OF_ONE_CARD = "FACES_OF_ONE_CARD"
_BACK_FACE = re.compile(r"_b(\.png)?$")


def _same_printing_other_language(a, b):
    """Two rows of one printing in two languages: one all-language guide fits both."""
    return a["language"] != b["language"] and all(a[key] == b[key] for key in PRINTING_KEYS)


def _faces_of_one_card(a, b):
    """The front and back face of one card (Dragon Ball Masters leaders): one printing."""
    ra, rb = str(a.get("reference") or ""), str(b.get("reference") or "")
    return (a["language"] == b["language"] and a.get("set_name") == b.get("set_name")
            and all(a[key] == b[key] for key in PRINTING_KEYS)
            and ra != rb and bool(_BACK_FACE.search(ra)) != bool(_BACK_FACE.search(rb))
            and _BACK_FACE.sub(r"\1", ra) == _BACK_FACE.sub(r"\1", rb))


def sharing_kind(cards_by_field):
    """Why one Cardmarket product is stored on several cards.

    - ``DIFFERENT_PRINTING`` (the problem): two cards take the very same price
      figure and are not one printing in two languages: a parallel, promo,
      1st Edition or alt art on the base card's product, or two rows of one
      language with nothing told apart.
    - ``LANGUAGE_ONLY``: the same figure on one printing in several languages.
      Cardmarket's guide covers all languages (owner decision), so this is expected.
    - ``FINISH_FIELDS``: every card reads its own field of the product (normal
      and foil). That is how Cardmarket prices finishes.
    - ``FACES_OF_ONE_CARD``: the front and back face of one card stored as two
      rows (same set, number, finish and rarity); one physical printing.
    """
    kind = FINISH_FIELDS
    for cards in cards_by_field.values():
        for i, a in enumerate(cards):
            for b in cards[i + 1:]:
                if _same_printing_other_language(a, b):
                    kind = LANGUAGE_ONLY if kind != FACES_OF_ONE_CARD else kind
                elif _faces_of_one_card(a, b):
                    kind = FACES_OF_ONE_CARD
                else:
                    return DIFFERENT_PRINTING
    return kind


def shared_products(facts, *, top=TOP):
    """Cardmarket product ids priced onto more than one card, by ``sharing_kind``.

    Only ``DIFFERENT_PRINTING`` products are counted as affected cards (and in
    the headline); the expected kinds are counted and listed apart.
    """
    products = defaultdict(list)
    for fact in facts:
        if fact["digital"]:
            continue
        for product, field, fresh in fact["products"]:
            products[(fact["system_code"], product)].append((fact, field, fresh))
    games = defaultdict(lambda: {"shared_products": 0, DIFFERENT_PRINTING: 0, "different_printing_current": 0,
                                 LANGUAGE_ONLY: 0, FINISH_FIELDS: 0, FACES_OF_ONE_CARD: 0, "cards_affected": set(),
                                 "cards_by_language": defaultdict(set)})
    examples = []
    for (system, product), uses in products.items():
        keys = {fact["key"] for fact, _, _ in uses}
        if len(keys) < 2:
            continue
        game = games[system]
        game["shared_products"] += 1
        by_field = defaultdict(dict)
        for fact, field, _ in uses:
            by_field[field][fact["key"]] = _label(fact) | {"language": fact["language"]}
        kind = sharing_kind({field: list(cards.values()) for field, cards in by_field.items()})
        same_field = kind != FINISH_FIELDS
        game[kind] += 1
        if kind == DIFFERENT_PRINTING:
            game["different_printing_current"] += len({f["key"] for f, _, fresh in uses if fresh}) >= 2
            for fact, _, _ in uses:
                game["cards_affected"].add(fact["key"])
                game["cards_by_language"][fact["language"]].add(fact["key"])
        seen, cards = set(), []
        for fact, field, fresh in sorted(uses, key=lambda use: (use[0]["key"], use[1])):
            if fact["key"] in seen:
                continue
            seen.add(fact["key"])
            cards.append({"language": fact["language"], **_label(fact), "price_field": field,
                          "value_minor": fact["guide"]["minor"] if fact["guide"] else None, "current": fresh})
        differs = sorted(key for key in ("language", "name", "set_name", "card_number", "finish", "rarity")
                         if len({card[key] for card in cards}) > 1)
        examples.append({"system_code": system, "cardmarket_product_id": product, "cards": len(keys),
                         "kind": kind, "same_price_field": same_field, "differs_by": differs,
                         "highest_value_minor": max((c["value_minor"] or 0) for c in cards),
                         "examples": cards[:EXAMPLE_CARDS]})
    examples.sort(key=lambda e: (-e["cards"], -e["highest_value_minor"], e["system_code"], e["cardmarket_product_id"]))
    return {"by_game": [{"system_code": system, "shared_products": game["shared_products"],
                         "different_printing_products": game[DIFFERENT_PRINTING],
                         "different_printing_current": game["different_printing_current"],
                         "language_only_products": game[LANGUAGE_ONLY],
                         "finish_fields_products": game[FINISH_FIELDS],
                         "faces_of_one_card_products": game[FACES_OF_ONE_CARD],
                         "cards_affected": len(game["cards_affected"]),
                         "cards_affected_by_language": {language: len(cards) for language, cards
                                                        in sorted(game["cards_by_language"].items())}}
                        for system, game in sorted(games.items())],
            "worst": [e for e in examples if e["kind"] == DIFFERENT_PRINTING][:top],
            "language_only": [e for e in examples if e["kind"] == LANGUAGE_ONLY][:top],
            "finish_fields": [e for e in examples if e["kind"] == FINISH_FIELDS][:top]}


def set_mismatch(facts, now, *, top=TOP):
    lines = defaultdict(lambda: {"checked": 0, "mismatched": 0, "mismatched_priced": 0, "not_checkable": 0})
    pairs = {}
    for fact in facts:
        if fact["kind"] != "CARD" or fact["digital"]:
            continue
        status, prefix, codes = set_match(fact)
        line = lines[_line(fact)]
        if status == "NOT_CHECKABLE":
            line["not_checkable"] += 1
            continue
        line["checked"] += 1
        if status == "MATCH":
            continue
        value = stored_value(fact, now)
        line["mismatched"] += 1
        line["mismatched_priced"] += value is not None
        pair = pairs.setdefault((fact["system_code"], fact["language"], fact["set_name"], prefix), {
            "system_code": fact["system_code"], "language": fact["language"], "set_name": fact["set_name"],
            "set_codes": sorted(codes), "number_prefix": prefix, "cards": 0, "priced": 0,
            "highest_value_minor": 0, "example": None})
        pair["cards"] += 1
        pair["priced"] += value is not None
        minor = value["minor"] if value else 0
        if pair["example"] is None or minor > pair["highest_value_minor"]:
            pair["example"] = _label(fact)
        pair["highest_value_minor"] = max(pair["highest_value_minor"], minor)
    worst = sorted(pairs.values(), key=lambda p: (-p["priced"], -p["cards"], -p["highest_value_minor"],
                                                  p["system_code"], str(p["set_name"]), p["number_prefix"]))
    return {"by_line": [{"system_code": system, "language": language, **line}
                        for (system, language), line in sorted(lines.items())],
            "worst": worst[:top]}


def like_for_like(language):
    """False when a non-English row's eBay average meets an all-language guide.

    The Cardmarket guide stored on a card covers every language (owner
    decision), so a Japanese row's UK asking average is compared with a price
    that is mostly other-language copies: shown, but never in the headline share.
    """
    return language == "English"


def ebay_vs_cardmarket(facts, now, *, top=TOP):
    """Cards with a current asking average and a current Cardmarket guide."""
    lines = defaultdict(lambda: {"both": 0, "within_25": 0, "within_50": 0, "held_by_app_check": 0})
    pairs = []
    for fact in facts:
        asking, guide = fact["asking"], fact["guide"]
        if (fact["digital"] or not asking or not asking["current"]
                or not guide or not guide["fresh"] or not guide["cardmarket"]):
            continue
        ebay, cardmarket = asking["minor"], guide["minor"]
        line = lines[_line(fact)]
        line["both"] += 1
        line["within_25"] += within(ebay, cardmarket, 25)
        line["within_50"] += within(ebay, cardmarket, 50)
        held = cardmarket_check(ebay, _guide_row(guide), now)["status"] == "DISAGREES"
        line["held_by_app_check"] += held
        pairs.append({"system_code": fact["system_code"], "language": fact["language"], **_label(fact),
                      "ebay_minor": ebay, "sellers": asking["sellers"], "cardmarket_minor": cardmarket,
                      "cardmarket_source": guide["source"],
                      "difference_percent": round((ebay - cardmarket) * 100 / cardmarket, 1),
                      "held_by_app_check": held, "like_for_like": like_for_like(fact["language"]),
                      "_rank": max(ebay, cardmarket) / min(ebay, cardmarket)})
    pairs.sort(key=lambda p: (-p["_rank"], -abs(p["ebay_minor"] - p["cardmarket_minor"]),
                              p["system_code"], p["reference"]))
    for pair in pairs:
        del pair["_rank"]
    return {"by_line": [{"system_code": system, "language": language, **line,
                         "like_for_like": like_for_like(language),
                         "share_within_25": _share(line["within_25"], line["both"]),
                         "share_within_50": _share(line["within_50"], line["both"])}
                        for (system, language), line in sorted(lines.items())],
            "largest_disagreements": pairs[:top]}


def _share(part, total):
    """A percentage to one decimal place; None (not measured) when nothing was compared."""
    return round(part * 100 / total, 1) if total else None


def _valued(facts, now):
    for fact in facts:
        value = stored_value(fact, now)
        if value:
            yield fact, value


def outliers(facts, now, *, top=TOP):
    """The highest current values of each game, for a person to check."""
    games = defaultdict(list)
    for fact, value in _valued(facts, now):
        games[fact["system_code"]].append({
            "language": fact["language"], **_label(fact), "value_minor": value["minor"],
            "source": value["source"], "date": value["date"].date().isoformat() if value["date"] else None,
            "cardmarket_product_ids": sorted({product for product, _, _ in fact["products"]})})
    return [{"system_code": system, "top": sorted(
        rows, key=lambda r: (-r["value_minor"], r["language"], r["reference"]))[:top]}
        for system, rows in sorted(games.items())]


# ------------------------------------------------------- hand-check sample

def hand_check_sample(facts, now, *, seed=DEFAULT_SEED, per_game=SAMPLE_PER_GAME):
    """A fixed, stratified sample: ``per_game`` cards per game across the value bands.

    Each card is ranked by a hash of the seed and its own key, so the same
    seed picks the same cards whatever order the rows were read in, and adding
    a card never reshuffles the others. A band with too few cards hands its
    places to the other bands, cheapest band first.
    """
    games = defaultdict(lambda: defaultdict(list))
    for fact, value in _valued(facts, now):
        rank = hashlib.sha256(f"{seed}|{fact['key']}".encode()).hexdigest()
        games[fact["system_code"]][band_of(value["minor"])].append((rank, fact, value))
    rows = []
    names = [name for name, _, _ in BANDS]
    for system in sorted(games):
        bands = {name: sorted(games[system][name], key=lambda item: item[0]) for name in names}
        take = {name: min(per_game // len(names), len(bands[name])) for name in names}
        spare = per_game - sum(take.values())
        while spare > 0 and any(take[name] < len(bands[name]) for name in names):
            for name in names:
                if spare > 0 and take[name] < len(bands[name]):
                    take[name] += 1
                    spare -= 1
        for name in names:
            for _, fact, value in bands[name][:take[name]]:
                rows.append({
                    "system_code": system, "language": fact["language"], "band": name, **_label(fact),
                    "stored_value_minor": value["minor"], "source": value["source"],
                    "date": value["date"].date().isoformat() if value["date"] else None,
                    "cardmarket_product_ids": sorted({product for product, _, _ in fact["products"]}),
                    "real_cardmarket_minor": None, "real_ebay_uk_minor": None})
    return rows


def score_sample(rows, *, percent=25):
    """Share of filled-in sample rows whose stored value is within ``percent``.

    A row is judged against the real UK eBay price when that was filled in,
    otherwise against the real Cardmarket price (the owner's order of
    evidence). Rows with neither are not checked and never count as right.
    """
    def tally():
        return {"checked": 0, "within": 0}
    total, by_game, by_band, against = tally(), defaultdict(tally), defaultdict(tally), {
        "ebay_uk": tally(), "cardmarket": tally()}
    for row in rows:
        stored = _positive(row.get("stored_value_minor"))
        ebay, cardmarket = _positive(row.get("real_ebay_uk_minor")), _positive(row.get("real_cardmarket_minor"))
        if stored is None:
            continue
        for name, real in (("ebay_uk", ebay), ("cardmarket", cardmarket)):
            if real is not None:
                against[name]["checked"] += 1
                against[name]["within"] += within(stored, real, percent)
        real = ebay if ebay is not None else cardmarket
        if real is None:
            continue
        good = within(stored, real, percent)
        for bucket in (total, by_game[row.get("system_code")], by_band[row.get("band")]):
            bucket["checked"] += 1
            bucket["within"] += good

    def done(bucket):
        return {**bucket, "share_within": _share(bucket["within"], bucket["checked"])}
    return {"percent": percent, "rows": len(rows), **done(total),
            "not_checked": len(rows) - total["checked"],
            "by_game": {str(key): done(value) for key, value in sorted(by_game.items(), key=lambda i: str(i[0]))},
            "by_band": {str(key): done(value) for key, value in sorted(by_band.items(), key=lambda i: str(i[0]))},
            "against": {key: done(value) for key, value in against.items()}}


# ----------------------------------------------------------------- report

def coverage_lines(coverage):
    """Per game and language: the three tiers of ``coverage_by_line``, unchanged."""
    lines = []
    for line in (coverage or {}).get("by_line") or []:
        exact, guide = line.get("exact"), line.get("guide")
        measured = line.get("status") == "MEASURED" and exact is not None and guide is not None
        lines.append({
            "system_code": line["system_code"], "language": line.get("language"),
            "source": line.get("source"), "status": line.get("status"),
            "total": line.get("stored"), "exact": exact, "guide": guide, "none": line.get("none"),
            "priced": exact + guide if measured else None,
            "priced_at_100_minor_or_more": line.get("priced_at_100_minor_or_more")})
    return lines


def build_report(facts, coverage, *, now, seed=DEFAULT_SEED, data_source="DATABASE"):
    coverage = coverage or {"status": "NOT_MEASURED", "reason": "No coverage receipt was read."}
    lines = coverage_lines(coverage)
    shared = shared_products(facts)
    mismatch = set_mismatch(facts, now)
    compare = ebay_vs_cardmarket(facts, now)
    fresh = freshness(facts, now)
    both = sum(line["both"] for line in compare["by_line"])
    like = [line for line in compare["by_line"] if line["like_for_like"]]
    measured = [line for line in lines if line["priced"] is not None]
    headline = {
        "reference_cards_read": sum(fact["kind"] == "CARD" for fact in facts),
        "storage_file_guides_read": sum(fact["kind"] == "STORAGE" for fact in facts),
        "coverage_status": coverage.get("status"),
        "coverage_total": sum(line["total"] or 0 for line in measured) if measured else None,
        "coverage_priced": sum(line["priced"] for line in measured) if measured else None,
        "coverage_priced_at_100_minor_or_more": (
            None if not measured or any(line["priced_at_100_minor_or_more"] is None for line in measured)
            else sum(line["priced_at_100_minor_or_more"] for line in measured)),
        "current_asking_averages": sum(line["asking_current"] for line in fresh),
        "expired_prices": sum(line["expired"] for line in fresh),
        "prices_saved_for_a_changed_identity": sum(line["identity_changed"] for line in fresh),
        # Only a product shared by different printings; one printing in several
        # languages, or normal and foil fields, are expected and not counted here.
        "cardmarket_products_on_different_printings": sum(
            game["different_printing_products"] for game in shared["by_game"]),
        "cards_on_a_wrongly_shared_cardmarket_product": sum(game["cards_affected"] for game in shared["by_game"]),
        "set_mismatch_cards": sum(line["mismatched"] for line in mismatch["by_line"]),
        "set_mismatch_cards_priced": sum(line["mismatched_priced"] for line in mismatch["by_line"]),
        # The shares are like for like only: an English row against Cardmarket.
        "ebay_and_cardmarket_both": both,
        "ebay_and_cardmarket_both_other_language_on_all_language_guide": sum(
            line["both"] for line in compare["by_line"] if not line["like_for_like"]),
        "ebay_within_25_percent_of_cardmarket": _share(
            sum(line["within_25"] for line in like), sum(line["both"] for line in like)),
        "ebay_within_50_percent_of_cardmarket": _share(
            sum(line["within_50"] for line in like), sum(line["both"] for line in like)),
    }
    return {
        "schema_version": SCHEMA_VERSION, "generated_at": now.isoformat(), "data_source": data_source,
        "seed": seed, "headline": headline,
        "coverage": {key: value for key, value in coverage.items() if key != "by_line"} | {"by_line": lines},
        "freshness": fresh, "shared_products": shared, "set_mismatch": mismatch,
        "ebay_vs_cardmarket": compare, "outliers": outliers(facts, now),
        "hand_check_sample": hand_check_sample(facts, now, seed=seed),
    }


def headline_json(report):
    """The numbers only (no card examples): what the JSON file holds."""
    return {
        "schema_version": report["schema_version"], "generated_at": report["generated_at"],
        "data_source": report["data_source"], "seed": report["seed"], "headline": report["headline"],
        "coverage": report["coverage"], "freshness": report["freshness"],
        "shared_products_by_game": report["shared_products"]["by_game"],
        "set_mismatch_by_line": report["set_mismatch"]["by_line"],
        "ebay_vs_cardmarket_by_line": report["ebay_vs_cardmarket"]["by_line"],
        "hand_check_sample_rows": len(report["hand_check_sample"]),
        "store_price_updates": 0, "prices_changed": 0,
    }
