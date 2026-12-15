"""15 Dec 2026: why the Naruto feed priced nothing, and paying for fewer doomed detail calls."""
from datetime import datetime, timezone

from app import no_cardmarket_asking as nocm
from app.reference_asking_backfill import (
    item_detail_candidates, summary_seller_keys, three_sellers_reachable,
)
from app.reference_asking_estimator import _kayou_number_aspect, estimate_reference_asking_price

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


def kayou(**changes):
    value = {"provider": "Naruto Card Game Archive", "system_code": "NARUTO_KAYOU", "language": "Unknown",
             "provider_id": "kayou-:ur-020-might-guy", "set_id": "kayou-", "name": "Might Guy",
             "card_number": "UR-020", "set_name": "Kayou ", "rarity": "UR", "finish": None,
             "reference_group_count": 1, "line_number_count": 1,
             "evidence": {"tier": None, "wave": None, "box_code": "?", "provider_variant": "null"}}
    value.update(changes)
    return value


def listing(title, seller, price="8.00", **aspects):
    return {"itemId": f"v1|{abs(hash((title, seller, price))) % 10**11 + 10**11}|0", "title": title,
            "price": {"value": price, "currency": "GBP"}, "buyingOptions": ["FIXED_PRICE"],
            "itemLocation": {"country": "GB"}, "seller": {"username": seller},
            "shippingOptions": [{"shippingCost": {"value": "1.00", "currency": "GBP"}}],
            "condition": "Ungraded", "conditionId": "4000",
            "localizedAspects": [{"name": name.replace("_", " ").title(), "value": value} for name, value in
                                 {"card_condition": "Near Mint or Better: Minor corner and edge wear",
                                  **aspects}.items()]}


def estimate(reference, rows):
    return estimate_reference_asking_price(reference, rows, observed_at=NOW, now=NOW)


# --- the live listing that was refused --------------------------------------------------------------

def test_the_printed_nr_prefix_is_the_same_kayou_number():
    # Live 14 Dec 21:35 UTC: "Kayou Naruto - Might Guy - NR-UR-020", Card Number "NR-UR-020",
    # Game "Naruto CCG", Language "Chinese" was refused CARD_NUMBER_MISMATCH for UR-020 Might Guy.
    rows = [listing("Kayou Naruto - Might Guy - NR-UR-020", f"s{n}", Game="Naruto CCG", Language="Chinese",
                    Card_Number="NR-UR-020") for n in range(3)]
    result = estimate(kayou(), rows)
    assert result["status"] == "READY" and result["seller_count"] == 3


def test_only_the_plain_nr_prefix_is_tolerated_and_only_for_kayou():
    assert _kayou_number_aspect("nr ur 020", "UR-020", "NARUTO_KAYOU") == "ur 20"
    assert _kayou_number_aspect("nr xp a004", "XP-A004", "NARUTO_KAYOU") == "xp a004"
    # A release prefix is another release; an NR-rarity card keeps its own number.
    assert _kayou_number_aspect("nrb08 ur 020", "UR-020", "NARUTO_KAYOU") == "nrb08 ur 020"
    assert _kayou_number_aspect("nr nr 001", "NR-001", "NARUTO_KAYOU") == "nr nr 001"
    assert _kayou_number_aspect("nr ur 020", "UR-020", "NARUTO_BANDAI_LEGACY") == "nr ur 020"
    rows = [listing("Kayou Naruto Might Guy NRB08-UR-020", f"s{n}", Card_Number="NRB08-UR-020") for n in range(3)]
    assert estimate(kayou(), rows)["rejection_counts"] == {"CARD_NUMBER_MISMATCH": 3}
    other = [listing("Kayou Naruto Might Guy NR-UR-021", f"s{n}", Card_Number="NR-UR-021") for n in range(3)]
    assert estimate(kayou(), other)["rejection_counts"] == {"CARD_NUMBER_MISMATCH": 3}


def test_a_kayou_listing_that_adds_bandai_as_a_search_word_is_still_kayou():
    # Live: "Sealed Gamabunta XP-A008 Naruto Shippuden Kayou XP Card Bandai Mythos CCG TCG" -> GAME_MISMATCH.
    reference = kayou(provider_id="kayou-figure:xp-a008-gamabunta", set_id="kayou-figure", name="Gamabunta",
                      card_number="XP-A008", set_name="Kayou Figure", rarity="XP")
    rows = [listing("Gamabunta XP-A008 Naruto Kayou XP Card Bandai Mythos CCG TCG", f"s{n}",
                    Card_Number="NR-XP-A008") for n in range(3)]
    assert estimate(reference, rows)["status"] == "READY"
    # The Bandai game still refuses a listing that names Kayou.
    bandai = {"provider": "Naruto Card Game Archive", "system_code": "NARUTO_BANDAI_LEGACY", "language": "Unknown",
              "provider_id": "broken-promise:m592-tears", "set_id": "broken-promise", "name": "Tears of Determination",
              "card_number": "m592", "set_name": "Broken Promise", "rarity": None, "finish": None,
              "reference_group_count": 1, "line_number_count": 1, "evidence": {}}
    kayou_titled = [listing("Naruto Kayou Bandai Tears of Determination M592 Broken Promise", f"k{n}")
                    for n in range(3)]
    assert estimate(bandai, kayou_titled)["rejection_counts"] == {"GAME_MISMATCH": 3}


def test_the_rotation_asks_main_box_rare_cards_first():
    sql = " ".join(nocm.NARUTO_POOL_SQL.split())
    assert "when coalesce(r.rarity,'') in ('R','SR','NR','CC-R','CC-SR','BR') then 2" in sql
    assert "when s.name ~ '^Kayou T[0-9]' then 0 else 1" in sql
    assert "case r.rarity when 'Super Rare' then 0 when 'Rare' then 1 else 2 end" in sql
    assert sql.index("array_position($1::text[],r.system_code)") < sql.index("r.provider,r.language,r.provider_id")


# --- no detail call can change a card that cannot reach three sellers -------------------------------

def test_reachability_bound():
    reference = kayou()
    rows = [listing("Kayou Naruto Might Guy NR-UR-020", f"s{n}", Card_Number="NR-UR-020") for n in range(4)]
    keys = summary_seller_keys(rows)
    ids = [row["itemId"] for row in rows]
    assert three_sellers_reachable(reference, [], ids[:3], keys, observed=NOW, now=NOW)
    assert not three_sellers_reachable(reference, [], ids[:2], keys, observed=NOW, now=NOW)
    # Two listings by one seller are one seller.
    same = [listing("Kayou Naruto Might Guy NR-UR-020", "one", price=p) for p in ("8.00", "8.50", "9.00")]
    assert not three_sellers_reachable(reference, [], [r["itemId"] for r in same], summary_seller_keys(same),
                                       observed=NOW, now=NOW)
    # One accepted and one rejected detail, one listing left: at most 2 sellers.
    wrong = listing("Kayou Naruto Might Guy NR-UR-020", "x", Card_Condition="Played")
    assert not three_sellers_reachable(reference, [rows[0], wrong], ids[3:], keys, observed=NOW, now=NOW)
    assert three_sellers_reachable(reference, [rows[0], rows[1]], ids[3:], keys, observed=NOW, now=NOW)
    # An unnamed seller counts as its own seller (never fewer than could be).
    anonymous = [dict(row, seller=None) for row in same]
    assert three_sellers_reachable(reference, [], [r["itemId"] for r in anonymous],
                                   summary_seller_keys(anonymous), observed=NOW, now=NOW)


def test_detail_selection_is_unchanged():
    rows = [listing("Kayou Naruto Might Guy NR-UR-020", f"s{n}") for n in range(3)]
    assert len(item_detail_candidates(kayou(), rows)) == 3
