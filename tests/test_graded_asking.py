"""Graded asking estimates: only the exact printing, only clear slabs, never sold."""
from datetime import datetime, timezone

import pytest

from app.graded_asking import BASIS, estimate_graded_asking, parse_slab, ungraded_view

NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
PIKACHU = {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English",
           "provider_id": "base1-58", "set_id": "base1", "name": "Pikachu", "card_number": "58/102",
           "set_name": "Base Set", "finish": "Normal", "rarity": "Common", "reference_group_count": 1}
STUSSY = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
          "provider_id": "OP07-085", "set_id": "569107", "name": "Stussy", "card_number": "OP07-085",
          "set_name": "BOOSTER PACK -500 YEARS IN THE FUTURE- [OP-07]", "finish": None,
          "rarity": "SuperRare", "reference_group_count": 1}


def listing(number, title, price, seller, *, condition_id="2750", country="GB", options=("FIXED_PRICE",)):
    return {"itemId": f"v1|{number}|0", "title": title, "price": {"value": str(price), "currency": "GBP"},
            "shippingOptions": [{"shippingCost": {"value": "2.00", "currency": "GBP"}}],
            "buyingOptions": list(options), "itemLocation": {"country": country},
            "seller": {"username": seller}, "conditionId": condition_id, "condition": "Graded"}


def grades(reference, rows):
    return estimate_graded_asking(reference, rows, observed_at=NOW)


def test_each_tracked_grade_gets_its_own_asking_estimate():
    result = grades(PIKACHU, [
        listing(1, "Pokemon Pikachu 58/102 Base Set PSA 10 GEM MINT", 460, "a"),
        listing(2, "1999 Pokemon Base Set Pikachu 58/102 Yellow Cheeks PSA 10", 470, "b"),
        listing(3, "Pokemon Base Set Pikachu 58/102 PSA 10", 480, "c"),
        listing(4, "Pokemon Base Set Pikachu 58/102 PSA 9 MINT", 60, "d"),
        listing(5, "Pokemon Base Set Pikachu 58/102 BGS 10 Black Label", 3000, "e"),
        listing(6, "Pokemon Base Set Pikachu 58/102 BGS 10 Pristine", 900, "f"),
        listing(7, "Pokemon Base Set Pikachu 58/102 CGC 10 Gem Mint", 300, "g"),
    ])
    assert result["status"] == "CHECKED" and result["basis"] == BASIS == "ASKING_PRICE_ESTIMATE"
    ten = result["grades"]["PSA 10"]
    assert (ten["status"], ten["asking_minor"], ten["seller_count"]) == ("AVERAGE", 47200, 3)
    assert ten["confidence"] == "LOW" and ten["thin"] is True and ten["includes_postage"] is True
    assert ten["listings"][0] == {"item_id": "1", "title": "Pokemon Pikachu 58/102 Base Set PSA 10 GEM MINT",
                                  "url": "https://www.ebay.co.uk/itm/1", "delivered_minor": 46200}
    assert result["grades"]["PSA 9"]["asking_minor"] == 6200
    assert result["grades"]["PSA 9"]["status"] == "FEW_LISTINGS"
    assert result["grades"]["PSA 9"]["confidence"] == "VERY_LOW"
    assert result["grades"]["BGS 10 BLACK LABEL"]["asking_minor"] == 300200
    assert result["grades"]["BGS 10"]["asking_minor"] == 90200
    assert result["grades"]["CGC 10"]["asking_minor"] == 30200


@pytest.mark.parametrize("title,reason", [
    ("Pokemon Base Set 1st Edition Pikachu 58/102 PSA 10", "VARIANT_MISMATCH"),
    ("Pokemon Base Set Shadowless Pikachu 58/102 PSA 10", "VARIANT_MISMATCH"),
    ("Pokemon Base Set Pikachu 58/102 Promo Stamped PSA 10", "VARIANT_MISMATCH"),
    ("Pokemon Base Set 2 Pikachu 87/130 PSA 10", "CARD_NUMBER_MISMATCH"),
    ("Pokemon Base Set Pikachu 60/102 PSA 10", "CARD_NUMBER_MISMATCH"),
    ("Pokemon Japanese Base Set Pikachu 58/102 PSA 10", "LANGUAGE_MISMATCH_OR_UNKNOWN"),
    ("Pokemon Base Set Pikachu 58/102 Reverse Holo PSA 10", "FINISH_MISMATCH_OR_UNKNOWN"),
    ("Pokemon Base Set Pikachu 58/102 Holo PSA 10", "FINISH_MISMATCH_OR_UNKNOWN"),
    ("Pokemon Jungle Pikachu 58/102 PSA 10", "SET_MISMATCH"),
    ("Pokemon Base Set Raichu 58/102 PSA 10", "NAME_MISMATCH"),
    ("Pokemon Base Set Pikachu 58/102 PSA 10 x2 bundle", "MULTI_ITEM_OR_NON_PHYSICAL"),
])
def test_a_look_alike_printing_never_prices_the_card(title, reason):
    result = grades(PIKACHU, [listing(1, title, 5000, "a")])
    assert result["rejections"] == {reason: 1}
    assert all(grade["status"] == "NONE" and grade["asking_minor"] is None
               for grade in result["grades"].values())


def test_one_piece_parallel_and_alt_art_listings_do_not_price_the_base_card():
    result = grades(STUSSY, [
        listing(1, "One Piece Stussy OP07-085 SR 500 Years in the Future PSA 10", 40, "a"),
        listing(2, "One Piece Stussy OP07-085 Alt Art 500 Years in the Future PSA 10", 400, "b"),
        listing(3, "One Piece Stussy OP07-085 Parallel SR OP07 PSA 10", 380, "c"),
        listing(4, "One Piece Stussy OP07-085 Manga 500 Years in the Future PSA 10", 900, "d"),
        listing(5, "One Piece Japanese Stussy OP07-085 SR PSA 10", 30, "e"),
    ])
    ten = result["grades"]["PSA 10"]
    assert [row["item_id"] for row in ten["listings"]] == ["1"]
    assert ten["asking_minor"] == 4200 and ten["status"] == "FEW_LISTINGS"
    assert result["rejections"] == {"LANGUAGE_MISMATCH_OR_UNKNOWN": 1, "VARIANT_MISMATCH": 3}


@pytest.mark.parametrize("title,condition_id,reason", [
    ("Pokemon Base Set Pikachu 58/102 PSA 10?", "2750", "NOT_CLEARLY_A_SLAB"),
    ("Pokemon Base Set Pikachu 58/102 PSA 10 candidate", "2750", "NOT_CLEARLY_A_SLAB"),
    ("Pokemon Base Set Pikachu 58/102 ungraded PSA 10 quality", "2750", "NOT_CLEARLY_A_SLAB"),
    ("Pokemon Base Set Pikachu 58/102 PSA 10", "4000", "SELLER_SAYS_UNGRADED"),
    ("Pokemon Base Set Pikachu 58/102 PSA 9-10", "2750", "AMBIGUOUS_GRADE"),
    ("Pokemon Base Set Pikachu 58/102 PSA 10 BGS 9.5", "2750", "AMBIGUOUS_GRADE"),
    ("Pokemon Base Set Pikachu 58/102 PSA 8", "2750", "OTHER_GRADE"),
    ("Pokemon Base Set Pikachu 58/102 BGS 9.5", "2750", "OTHER_GRADE"),
    ("Pokemon Base Set Pikachu 58/102 CGC Pristine 10", "2750", "OTHER_GRADE"),
    ("Pokemon Base Set Pikachu 58/102 ACE 10", "2750", "NO_TRACKED_GRADER_AND_GRADE"),
    ("Pokemon Base Set Pikachu 58/102 near mint", "2750", "NO_TRACKED_GRADER_AND_GRADE"),
    ("Pokemon Base Set Pikachu 58/102 PSA", "2750", "NO_TRACKED_GRADER_AND_GRADE"),
])
def test_only_a_clearly_stated_tracked_slab_counts(title, condition_id, reason):
    assert parse_slab(listing(1, title, 10, "a", condition_id=condition_id)) == (None, reason)


def test_grade_words_are_removed_before_the_printing_is_matched_and_other_graders_refuse():
    view = ungraded_view(listing(1, "Pokemon Pikachu 58/102 Base Set PSA 10 GEM MINT Pop 12", 10, "a"))
    assert view["title"] == "Pokemon Pikachu 58/102 Base Set"
    assert (view["condition"], view["conditionId"]) == ("Near Mint", "4000")
    assert ungraded_view(listing(1, "Pokemon Pikachu 58/102 Base Set PSA 10 crossover SGC 10", 10, "a")) is None


def test_one_seller_counts_once_and_a_far_out_price_is_dropped():
    rows = [listing(n, "Pokemon Base Set Pikachu 58/102 PSA 10", price, seller)
            for n, (price, seller) in enumerate([(400, "a"), (410, "a"), (405, "b"), (395, "c"),
                                                 (415, "d"), (402, "e"), (2000, "f")], start=1)]
    result = grades(PIKACHU, rows)
    ten = result["grades"]["PSA 10"]
    assert ten["seller_count"] == 5 and ten["confidence"] == "OK" and ten["thin"] is False
    assert ten["asking_minor"] == 40400 and (ten["low_minor"], ten["high_minor"]) == (39700, 41700)
    assert result["rejections"] == {"DUPLICATE_SELLER": 1, "PRICE_OUTLIER": 1}


@pytest.mark.parametrize("change,reason", [
    ({"country": "US"}, "NON_GB_OR_UNKNOWN_LOCATION"),
    ({"options": ("AUCTION",)}, "NOT_FIXED_PRICE"),
])
def test_only_uk_fixed_price_listings_are_asking_evidence(change, reason):
    result = grades(PIKACHU, [listing(1, "Pokemon Base Set Pikachu 58/102 PSA 10", 400, "a", **change)])
    assert result["rejections"] == {reason: 1} and result["grades"]["PSA 10"]["status"] == "NONE"


def test_a_printing_that_cannot_be_matched_safely_is_not_priced():
    result = grades(dict(PIKACHU, reference_group_count=3),
                    [listing(1, "Pokemon Base Set Pikachu 58/102 PSA 10", 400, "a")])
    assert result["status"] == "PRINTING_UNSUPPORTED" and result["grades"] == {}
    assert result["rejections"] == {"UNRESOLVED_PARALLEL_IDENTITY": 1}
