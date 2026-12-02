"""Made-up cards and prices for the price accuracy report tests.

One source for three users: ``tests/test_price_accuracy.py`` (pure checks),
``tests/price_accuracy_postgres.py`` (the same rows in a real PostgreSQL, read
by the real command) and the committed format example. No row is a real price.

``python tests/price_accuracy_fixture.py --write-example`` rewrites
``docs/PRICE_ACCURACY_EXAMPLE.md`` and ``.json``.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

EXAMPLE_NOW = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
POKEMON, ONE_PIECE, MASTERS = "POKEMON_TCG", "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_MASTERS"
PK_EN = ("TCGdex", POKEMON, "English")
PK_JP = ("TCGdex", POKEMON, "Japanese")
OP_EN = ("OnePieceOfficial", ONE_PIECE, "English")
OP_JP = ("OnePieceOfficial", ONE_PIECE, "Japanese")
DB_EN = ("DragonBallOfficial", MASTERS, "English")
ROMANCE_DAWN = "BOOSTER PACK -ROMANCE DAWN- [OP-01]"

SETS = [
    (*PK_EN, "base1", "Base Set"), (*PK_EN, "A1", "Genetic Apex"), (*PK_JP, "sv2a", "Pokemon Card 151"),
    (*OP_EN, "569101", ROMANCE_DAWN), (*OP_JP, "550101", ROMANCE_DAWN),
    (*DB_EN, "BT1", "Series 1 Booster -Galactic Battle-"), (*DB_EN, "promo", "Promotion Cards"),
]
SET_NAMES = {(s[0], s[1], s[2], s[3]): s[4] for s in SETS}


def _card(line, provider_id, set_id, name, number, finish, rarity):
    set_name = SET_NAMES[(*line, set_id)]
    return {"provider": line[0], "system_code": line[1], "language": line[2], "provider_id": provider_id,
            "set_id": set_id, "name": name, "card_number": number, "finish": finish, "rarity": rarity,
            "evidence": {"provider_variant": "normal", "variant_title_terms": [],
                         "set_title_terms": [set_name.lower()], "set_name": set_name}}


CARDS = [
    _card(PK_EN, "base1-4", "base1", "Charizard", "4/102", "Holo", "Rare Holo"),
    # A second version of the same card number that was given the first one's Cardmarket product.
    _card(PK_EN, "base1-4-1st", "base1", "Charizard", "4/102", "Holo", "Rare Holo 1st Edition"),
    _card(PK_EN, "base1-58", "base1", "Pikachu", "58/102", "Normal", "Common"),
    _card(PK_EN, "base1-61", "base1", "Rattata", "61/102", "Normal", "Common"),
    _card(PK_EN, "base1-52", "base1", "Machop", "52/102", "Normal", "Common"),
    _card(PK_EN, "base1-2", "base1", "Blastoise", "2/102", "Holo", "Rare Holo"),
    _card(PK_EN, "base1-15", "base1", "Venusaur", "15/102", "Holo", "Rare Holo"),
    _card(PK_EN, "base1-55", "base1", "Nidoran", "55/102", "Normal", "Common"),
    _card(PK_EN, "base1-16", "base1", "Zapdos", "16/102", "Holo", "Rare Holo"),
    _card(PK_EN, "A1-001", "A1", "Bulbasaur", "001", "Normal", "One Diamond"),
    _card(PK_JP, "sv2a-006", "sv2a", "Lizardon ex", "006/165", "Holo", "Double Rare"),
    _card(OP_EN, "OP01-001", "569101", "Roronoa Zoro", "OP01-001", "Normal", "L"),
    # A parallel that was given its base card's Cardmarket product.
    _card(OP_EN, "OP01-001_p1", "569101", "Roronoa Zoro", "OP01-001_p1", "Parallel", "L"),
    _card(OP_EN, "OP01-120", "569101", "Shanks", "OP01-120", "Normal", "SEC"),
    # A number from OP-02 stored in the OP-01 set.
    _card(OP_EN, "OP02-013", "569101", "Portgas.D.Ace", "OP02-013", "Normal", "SR"),
    _card(OP_EN, "OP01-016", "569101", "Nami", "OP01-016", "Normal", "R"),
    _card(OP_EN, "OP01-024", "569101", "Monkey.D.Luffy", "OP01-024", "Normal", "SR"),
    _card(OP_EN, "OP01-047", "569101", "Trafalgar Law", "OP01-047", "Normal", "SR"),
    _card(OP_JP, "OP01-001", "550101", "Roronoa Zoro", "OP01-001", "Normal", "L"),
    # A Japanese card that was given the English card's Cardmarket product.
    _card(OP_JP, "OP01-120", "550101", "Shanks", "OP01-120", "Normal", "SEC"),
    _card(DB_EN, "BT1-001", "BT1", "Son Goku", "BT1-001", "Normal", "SR"),
    # A promo that was given its base card's Cardmarket product.
    _card(DB_EN, "BT1-001-PR", "promo", "Son Goku (Judge Promo)", "BT1-001", "Foil", "PR"),
    _card(DB_EN, "BT2-005", "BT1", "Vegeta", "BT2-005", "Normal", "R"),
    _card(DB_EN, "BT1-030", "BT1", "Frieza", "BT1-030", "Normal", "SCR"),
]
_BY_ID = {(c["provider"], c["system_code"], c["language"], c["provider_id"]): c for c in CARDS}


def card_key(card):
    return card["provider"], card["system_code"], card["language"], card["provider_id"]


def identity(card, **changes):
    return {"name": card["name"], "set_id": card["set_id"], "card_number": card["card_number"],
            "set_name": SET_NAMES[(card["provider"], card["system_code"], card["language"], card["set_id"])],
            **changes}


def _price(line, provider_id, quotes, minor, now, *, age_days=1.0):
    """A stored guide row; a guide older than 7 days has also expired."""
    checked = now - timedelta(days=age_days)
    for quote in quotes:
        quote.setdefault("observed_at", checked.isoformat())
    return {"provider": line[0], "system_code": line[1], "language": line[2], "provider_id": provider_id,
            "quotes": quotes, "market_value_minor": minor, "market_value_high_minor": minor,
            "pricing_updated_at": checked, "checked_at": checked, "expires_at": checked + timedelta(days=2)}


def _tcgdex(product, field, gbp):
    return {"source": "TCGDEX_CARDMARKET", "product_id": str(product), "source_field": field,
            "price_gbp_minor": gbp, "finish": "Holo" if field.endswith("holo") else "Normal",
            "physical_valuation_eligible": True, "reference_language": "English", "original_currency": "EUR"}


def _bulk(line, provider_id, product, gbp, **changes):
    card = _BY_ID[(*line, provider_id)]
    quote = {"source": "CARDMARKET_BULK_SINGLES", "product_id": str(product), "source_field": "trend",
             "price_gbp_minor": gbp, "finish": "Printing guide", "valuation_role": "MIXED_LANGUAGE_REFERENCE",
             "match_basis": "UNIQUE_RELEASE_NAME_NUMBER_IN_BOTH_CHECKLISTS",
             "reference_printing_id": provider_id, "reference_rarity": card["rarity"],
             "reference_identity": identity(card)}
    quote.update(changes)
    return quote


def market_prices(now):
    """tcg.reference_market_prices rows."""
    return [
        _price(PK_EN, "base1-4", [_tcgdex(273699, "trend-holo", 25000)], 25000, now),
        _price(PK_EN, "base1-4-1st", [_tcgdex(273699, "trend-holo", 25000)], 25000, now),
        _price(PK_EN, "base1-58", [_tcgdex(273753, "trend", 150)], 150, now),
        _price(PK_EN, "base1-61", [_tcgdex(273756, "trend", 40)], 40, now),
        _price(PK_EN, "base1-52", [_tcgdex(273747, "trend", 90)], 90, now, age_days=10),
        _price(PK_EN, "A1-001", [_tcgdex(790001, "trend", 500)], 500, now),
        _price(PK_JP, "sv2a-006", [dict(_tcgdex(733006, "trend-holo", 1200), reference_language="Japanese")],
               1200, now),
        _price(OP_EN, "OP01-001", [_bulk(OP_EN, "OP01-001", 660001, 300)], 300, now),
        _price(OP_EN, "OP01-001_p1", [_bulk(OP_EN, "OP01-001_p1", 660001, 300)], 300, now),
        _price(OP_EN, "OP01-120", [_bulk(OP_EN, "OP01-120", 660120, 650000)], 650000, now),
        _price(OP_EN, "OP02-013", [_bulk(OP_EN, "OP02-013", 661013, 1500)], 1500, now),
        # Saved when the card had another name: the app no longer shows it.
        _price(OP_EN, "OP01-016", [_bulk(OP_EN, "OP01-016", 660016, 400, reference_identity=identity(
            _BY_ID[(*OP_EN, "OP01-016")], name="Nami (earlier name)"))], 400, now),
        _price(OP_EN, "OP01-024", [_bulk(OP_EN, "OP01-024", 660024, 2000)], 2000, now),
        _price(OP_EN, "OP01-047", [_bulk(OP_EN, "OP01-047", 660047, 1000)], 1000, now),
        _price(OP_JP, "OP01-001", [_bulk(OP_JP, "OP01-001", 670001, 200)], 200, now),
        _price(OP_JP, "OP01-120", [_bulk(OP_JP, "OP01-120", 660120, 650000)], 650000, now),
        _price(DB_EN, "BT1-001", [_bulk(DB_EN, "BT1-001", 880001, 50)], 50, now),
        _price(DB_EN, "BT1-001-PR", [_bulk(DB_EN, "BT1-001-PR", 880001, 50)], 50, now),
        # Linked by number and rarity when the card was an SR; it is stored as SCR now.
        _price(DB_EN, "BT1-030", [_bulk(DB_EN, "BT1-030", 880030, 7000, reference_rarity="SR",
               match_basis="CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID")], 7000, now),
    ]


def catalogue_prices(now):
    """tcg.reference_catalogue_prices rows."""
    venusaur = _BY_ID[(*PK_EN, "base1-15")]
    return [_price(PK_EN, "base1-15", [{
        "source": "CARDMARKET_CATALOGUE", "product_id": "273710", "source_field": "trend",
        "price_gbp_minor": 10000, "finish": "Printing guide", "reference_identity": identity(venusaur)}],
        10000, now)]


def _ask(line, provider_id, minor, now, *, sellers=4, groups=1, age_days=0.25):
    card = _BY_ID[(*line, provider_id)]
    observed = now - timedelta(days=age_days)
    return {"provider": line[0], "system_code": line[1], "language": line[2], "provider_id": provider_id,
            "reference_identity": identity(card, finish=card["finish"], rarity=card["rarity"]),
            "estimate_minor": minor, "estimate_high_minor": minor + minor // 5, "currency": "GBP",
            "listing_count": sellers + 2, "seller_count": sellers, "observed_at": observed,
            "checked_at": observed, "expires_at": observed + timedelta(days=3),
            "method_version": "EBAY_UK_RAW_ASK_V1",
            "evidence": {"source": "EBAY_OFFICIAL_BROWSE", "shipping_basis": "ITEM_PLUS_SHIPPING",
                         "shipping_context": "CONFIGURED_SHOP_POSTCODE_BENCHMARK", "condition": "Near Mint",
                         "finish": card["finish"], "confidence": "MEDIUM", "physical_valuation_eligible": False,
                         "matching_reference_evidence": card["evidence"], "reference_group_count": groups}}


def asking_prices(now):
    """tcg.reference_asking_prices rows (UK eBay asking averages)."""
    return [
        _ask(PK_EN, "base1-4", 30000, now, groups=2),         # 20% above Cardmarket
        _ask(PK_EN, "base1-58", 800, now, sellers=3),          # over five times Cardmarket: held by the app
        _ask(PK_EN, "base1-2", 9000, now, age_days=5),         # expired, and no Cardmarket price
        _ask(PK_EN, "base1-15", 12000, now, sellers=5),        # 20% above the catalogue guide
        _ask(PK_EN, "base1-16", 4500, now),                    # eBay only
        _ask(OP_EN, "OP01-024", 2200, now),                    # 10% above
        _ask(OP_EN, "OP01-047", 1400, now),                    # 40% above
    ]


def _key(text):
    return "x:" + hashlib.sha256(text.encode()).hexdigest()


def storage_guides(now):
    """tcg.r2_first_cardmarket_guides rows (Magic, Yu-Gi-Oh! and Lorcana live in catalogue files)."""
    def guide(name, system, product, field, minor, *, age_days=1.0):
        observed = now - timedelta(days=age_days)
        return {"reference_key": _key(name), "system_code": system, "source_manifest_sha256": "a" * 64,
                "cardmarket_product_id": product,
                "match_basis": "MTGJSON_MCM_ID" if system == "MAGIC_THE_GATHERING" else
                               "UNIQUE_NAME_IN_ANCHORED_EXPANSION",
                "market_value_minor": minor, "observed_at": observed, "checked_at": observed,
                "expires_at": observed + timedelta(days=2),
                "quotes": [{"source": "CARDMARKET_BULK_SINGLES", "product_id": str(product),
                            "source_field": field, "price_gbp_minor": minor,
                            "finish": "Foil" if field.endswith("foil") else "Non-foil"}]}
    magic = "MAGIC_THE_GATHERING"
    return [
        guide("magic nonfoil", magic, 500001, "trend", 200),
        guide("magic foil", magic, 500001, "trend-foil", 900),    # one product, two finishes: expected
        guide("magic expired", magic, 500002, "trend", 15000, age_days=9),
        guide("magic twin a", magic, 500003, "trend", 3000),       # two cards on the very same figure
        guide("magic twin b", magic, 500003, "trend", 3000),
        guide("yugioh one", "YUGIOH", 700001, "trend", 20),
    ]


# What the storage-file half of the daily coverage receipt holds for these guides.
CATALOGUE_CONTEXT = {
    "r2_reader_enabled": True, "unpublished_tcg_games": [{"system_code": "DISNEY_LORCANA"}],
    "published_sources": [
        {"system_code": "MAGIC_THE_GATHERING", "language": "English", "stored_references": 6,
         "released_references": 6, "cardmarket_guides": 4, "without_value": 2, "guides_at_100_minor_or_more": 4,
         "none_by_reason": {"NO_CARDMARKET_LINK": 1, "FINISH_NOT_PRICED": 1, "NO_SOURCE": 0}},
        {"system_code": "YUGIOH", "language": "English", "stored_references": 3, "released_references": 3,
         "cardmarket_guides": 1, "without_value": 2, "guides_at_100_minor_or_more": 0,
         "none_by_reason": {"NO_CARDMARKET_LINK": 2, "FINISH_NOT_PRICED": 0, "NO_SOURCE": 0}},
    ],
}

# The grouped rows catalogue_coverage.COVERAGE_SQL returns for the cards above
# (oldest_check left out: it moves with the clock). tests/price_accuracy_postgres.py
# runs the real query on the real rows and fails if this list is not what it returns.
def _item(system_code, language, status, products, asking_estimates, at_100):
    return {"kind": "CARD", "system_code": system_code, "language": language, "status": status,
            "products": products, "asking_estimates": asking_estimates, "artwork_urls": 0,
            "incomplete_references": 0, "priced_at_100_minor_or_more": at_100}


COVERAGE_ITEMS = [
    _item(MASTERS, "English", "MIXED_LANGUAGE_GUIDE", 2, 0, 0),
    _item(MASTERS, "English", "PROVIDER_MAPPING_REQUIRED", 2, 0, 0),
    _item(ONE_PIECE, "English", "MIXED_LANGUAGE_GUIDE", 6, 2, 6),
    _item(ONE_PIECE, "English", "PROVIDER_MAPPING_REQUIRED", 1, 0, 0),
    _item(ONE_PIECE, "Japanese", "MIXED_LANGUAGE_GUIDE", 2, 0, 2),
    _item(POKEMON, "English", "ASKING_BASED_MARKET_VALUE", 2, 2, 2),
    _item(POKEMON, "English", "AWAITING_DAILY_REFRESH", 2, 0, 0),
    _item(POKEMON, "English", "NOT_APPLICABLE_DIGITAL", 1, 0, 0),
    _item(POKEMON, "English", "REFERENCE_AVAILABLE", 5, 2, 3),
    _item(POKEMON, "Japanese", "REFERENCE_AVAILABLE", 1, 0, 1),
]

_QUOTE_FIELDS = ("source", "product_id", "source_field", "price_gbp_minor", "match_basis",
                 "reference_rarity", "reference_identity")
_EVIDENCE_FIELDS = ("source", "shipping_basis", "shipping_context", "condition", "finish",
                    "matching_reference_evidence", "reference_group_count")
_MATCHING = ("provider_variant", "variant_title_terms", "set_title_terms", "set_name")


def reader_rows(now):
    """The rows ``price_accuracy_reader.CARDS_SQL`` returns for this fixture.

    A hand-written twin of the SQL projection so the pure tests need no
    database; the PostgreSQL test compares it with what the SQL really returns.
    """
    def by_key(rows):
        return {(r["provider"], r["system_code"], r["language"], r["provider_id"]): r for r in rows}
    market, catalogue, asking = by_key(market_prices(now)), by_key(catalogue_prices(now)), by_key(asking_prices(now))
    rows = []
    for card in sorted(CARDS, key=card_key):
        key = card_key(card)
        row = {name: card[name] for name in ("provider", "system_code", "language", "provider_id", "set_id",
                                              "name", "card_number", "finish", "rarity")}
        row["set_name"] = SET_NAMES[(*key[:3], card["set_id"])]
        row["digital"] = key[:3] == PK_EN and card["set_id"] == "A1"
        for prefix, source in (("p_", market), ("b_", catalogue)):
            price = source.get(key)
            row[prefix + "minor"] = price and price["market_value_minor"]
            row[prefix + "updated"] = price and price["pricing_updated_at"]
            row[prefix + "checked"] = price and price["checked_at"]
            row[prefix + "expires"] = price and price["expires_at"]
            row[prefix + "quotes"] = price and [{f: q.get(f) for f in _QUOTE_FIELDS} for q in price["quotes"]]
        ask = asking.get(key)
        for column, field in (("a_minor", "estimate_minor"), ("a_high", "estimate_high_minor"),
                              ("a_listings", "listing_count"), ("a_sellers", "seller_count"),
                              ("a_observed", "observed_at"), ("a_checked", "checked_at"),
                              ("a_expires", "expires_at"), ("a_method", "method_version"),
                              ("a_currency", "currency"), ("a_identity", "reference_identity")):
            row[column] = ask and ask[field]
        row["a_evidence"] = ask and {f: ask["evidence"].get(f) for f in _EVIDENCE_FIELDS}
        row["current_matching_evidence"] = ask and {f: card["evidence"].get(f) for f in _MATCHING}
        rows.append(row)
    return rows


def storage_rows(now):
    """The rows ``price_accuracy_reader.STORAGE_SQL`` returns for this fixture."""
    return sorted(({"reference_key": g["reference_key"], "system_code": g["system_code"],
                    "cardmarket_product_id": g["cardmarket_product_id"],
                    "market_value_minor": g["market_value_minor"],
                    "source_field": g["quotes"][0]["source_field"], "finish": g["quotes"][0]["finish"],
                    "observed_at": g["observed_at"], "checked_at": g["checked_at"],
                    "expires_at": g["expires_at"]} for g in storage_guides(now)),
                  key=lambda row: row["reference_key"])


def coverage(now):
    """What ``price_accuracy_reader.read_coverage`` returns for this fixture."""
    from app.catalogue_coverage import coverage_summary
    return {"status": "MEASURED", "source": "CATALOGUE_COVERAGE_RECEIPT",
            "receipt_started_at": (now - timedelta(hours=6)).isoformat(),
            "by_line": coverage_summary(COVERAGE_ITEMS, CATALOGUE_CONTEXT)["by_line"]}


def fixture_report(now=EXAMPLE_NOW):
    from app.price_accuracy import Accumulator
    accumulator = Accumulator(now)
    accumulator.add_cards(reader_rows(now))
    accumulator.add_storage(storage_rows(now))
    return accumulator.report(coverage(now), data_source="FIXTURE")


if __name__ == "__main__":
    import sys
    from pathlib import Path
    sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "backend")]
    from scripts.price_accuracy_report import write_report
    if sys.argv[1:] != ["--write-example"]:
        raise SystemExit("usage: python tests/price_accuracy_fixture.py --write-example")
    docs = Path(__file__).resolve().parents[1] / "docs"
    print(*write_report(fixture_report(), docs, "PRICE_ACCURACY_EXAMPLE"), sep="\n")
