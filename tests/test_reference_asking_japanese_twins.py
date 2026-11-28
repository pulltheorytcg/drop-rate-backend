"""Japanese One Piece / Fusion World cards are found by their English printing's name.

Found 28 Nov 2026: the asking-price job searched eBay UK with the Japanese name
("One Piece サボ OP10-049") and required it in the title, so every Japanese
card read zero listings. UK sellers title Japanese cards in English. The
English printing with the same collector number supplies the name and its
release title; Japanese must still be stated and every other check still applies.
"""
from datetime import datetime, timezone

import pytest

from app.reference_asking_backfill import item_detail_candidates, search_query
from app.reference_asking_estimator import (
    _bracket_release_codes, _matches, _reference_spec, english_twin, estimate_reference_asking_price,
)

NOW = datetime(2026, 11, 28, 20, tzinfo=timezone.utc)


def sabo(**overrides):
    data = {
        "provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME",
        "language": "Japanese", "provider_id": "OP10-049",
        "name": "サボ", "card_number": "OP10-049",
        "set_id": "550110", "set_name": "ブースターパック 王族の血統【OP-10】",
        "finish": None, "rarity": "SR", "reference_group_count": 1, "evidence": {},
        "english_twins": [{"name": "Sabo", "set_name": "BOOSTER PACK -ROYAL BLOOD- [OP-10]"}],
    }
    data.update(overrides)
    return data


def listing(i, *, title=None, price="20.00", aspects=None):
    rows = {"Card Number": "OP10-049", "Game": "One Piece CCG", "Language": "Japanese",
            "Card Condition": "Near Mint or Better"}
    rows.update(aspects or {})
    return {
        "itemId": f"v1|{222222220000 + i}|0",
        "title": title or "One Piece Sabo OP10-049 SR Japanese Near Mint",
        "seller": {"username": f"seller{i}"},
        "price": {"value": price, "currency": "GBP"},
        "buyingOptions": ["FIXED_PRICE"],
        "shippingOptions": [{"shippingCost": {"value": "0.00", "currency": "GBP"}}],
        "itemLocation": {"country": "GB"},
        "condition": "Ungraded",
        "localizedAspects": [{"name": k, "value": v} for k, v in rows.items() if v is not None],
        "_evidence_acquisition": "GET_ITEM",
    }


def test_full_width_brackets_name_the_release():
    assert _bracket_release_codes("ブースターパック 王族の血統【OP-10】") == {"OP10"}
    assert _bracket_release_codes("BOOSTER PACK -ROYAL BLOOD- [OP-10]") == {"OP10"}


def test_english_twin_gives_one_name_and_the_numbers_own_release():
    assert english_twin(sabo()) == ("Sabo", ("ROYAL BLOOD",))
    luffy = sabo(provider_id="EB04-061", card_number="EB04-061", name="モンキー・D・ルフィ",
                 set_name="エクストラブースター EGGHEAD CRISIS【EB-04】", english_twins=[
        {"name": "Monkey.D.Luffy", "set_name": "BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]"},
        {"name": "Monkey.D.Luffy", "set_name": "BOOSTER PACK -THE WORLD’S STRONGEST WARRIORS- [OP-17]"}])
    # Only the release whose printed code is EB04; the OP-17 reprint is not this card's release.
    assert english_twin(luffy) == ("Monkey.D.Luffy", ("ADVENTURE ON KAMI’S ISLAND",))


@pytest.mark.parametrize("change", [
    {"english_twins": [{"name": "Sabo", "set_name": "x [OP-10]"}, {"name": "Koala", "set_name": "y [OP-10]"}]},
    {"english_twins": []},
    {"english_twins": None},
    {"language": "English"},
    {"system_code": "POKEMON_TCG"},
])
def test_no_twin_when_names_disagree_are_missing_or_the_card_is_not_japanese_op_fw(change):
    assert english_twin(sabo(**change)) == (None, ())


@pytest.mark.parametrize("set_name", ["プロモーションカード", "限定商品収録カード", "ブースターパック 新時代の主役【OP-05】"])
def test_a_promo_or_other_release_printing_never_borrows_the_english_release_title(set_name):
    name, titles = english_twin(sabo(set_name=set_name))
    assert name == "Sabo" and titles == ()
    spec, _ = _reference_spec(sabo(set_name=set_name))
    assert ("ROYAL BLOOD",) not in spec["set_alternatives"]
    # Without the release title or a release-coded set, an English set specific cannot match.
    assert _matches(listing(1, aspects={"Set": "Royal Blood"}), sabo(set_name=set_name), spec) == "SET_MISMATCH"


def test_twins_may_arrive_as_json_text_from_the_database():
    import json
    assert english_twin(sabo(english_twins=json.dumps(sabo()["english_twins"])))[0] == "Sabo"


def test_search_uses_the_english_name_for_japanese_and_is_unchanged_otherwise():
    assert search_query(sabo()) == "One Piece Sabo OP10-049"
    assert search_query(sabo(english_twins=None)) == "One Piece サボ OP10-049"
    english = sabo(language="English", name="Sabo", english_twins=None)
    assert search_query(english) == "One Piece Sabo OP10-049"


def test_three_uk_sellers_of_the_japanese_card_give_a_price():
    rows = [listing(1, price="18.00"), listing(2, price="20.00"), listing(3, price="22.00")]
    result = estimate_reference_asking_price(sabo(), rows, observed_at=NOW, now=NOW)
    assert result["status"] == "READY", result["rejection_counts"]
    assert result["estimate_minor"] == 2000 and result["seller_count"] == 3


def test_english_set_name_in_the_set_specific_is_accepted():
    spec, reason = _reference_spec(sabo())
    assert reason is None and ("ROYAL BLOOD",) in spec["set_alternatives"]
    assert _matches(listing(1, aspects={"Set": "Royal Blood"}), sabo(), spec) is None


@pytest.mark.parametrize("row,reason", [
    # Japanese must still be stated: an unlabelled UK listing is the English card.
    (listing(1, title="One Piece Sabo OP10-049 SR Near Mint", aspects={"Language": None}),
     "LANGUAGE_MISMATCH_OR_UNKNOWN"),
    (listing(2, title="One Piece Sabo OP10-049 English", aspects={"Language": "English"}),
     "LANGUAGE_MISMATCH_OR_UNKNOWN"),
    (listing(3, title="One Piece Koala OP10-049 Japanese"), "NAME_MISMATCH"),
    (listing(4, title="One Piece Sabo OP10-050 Japanese", aspects={"Card Number": "OP10-050"}),
     "CARD_NUMBER_MISMATCH"),
    (listing(5, aspects={"Set": "Emperors in the New World"}), "SET_MISMATCH"),
    (listing(6, title="One Piece Sabo OP10-049 Japanese Promo"), "VARIANT_MISMATCH"),
    (listing(7, title="One Piece Sabo OP10-049 Japanese PSA 10"), "GRADED_OR_SLAB"),
])
def test_every_other_check_still_rejects(row, reason):
    spec, _ = _reference_spec(sabo())
    assert _matches(row, sabo(), spec) == reason


def charizard(**overrides):
    data = {
        "provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "Japanese",
        "provider_id": "SV3-134", "name": "リザードンex", "card_number": "134/108",
        "set_id": "SV3", "set_name": "黒炎の支配者", "finish": None, "rarity": "SR",
        "reference_group_count": 1, "evidence": {},
    }
    data.update(overrides)
    return data


def pokemon_listing(i, *, title="Pokemon Charizard ex SR 134/108 SV3 Japanese Near Mint", price="30.00", aspects=None):
    # Japanese Pokemon records have no stored finish, so the listing must state one (existing rule).
    row = listing(i, title=title, price=price,
                  aspects={"Card Number": "134/108", "Game": "Pokémon TCG", "Finish": "Holo", **(aspects or {})})
    return row


def test_japanese_pokemon_gets_its_english_name_and_printed_set_code():
    assert english_twin(charizard()) == ("Charizard ex", ("SV3",))
    assert search_query(charizard()) == "Pokemon Charizard ex 134/108"
    assert english_twin(charizard(name="シロナ")) == (None, ())
    assert english_twin(charizard(set_id="PCG3")) == ("Charizard ex", ())


def test_three_uk_sellers_of_a_japanese_pokemon_card_give_a_price():
    rows = [pokemon_listing(1, price="28.00"), pokemon_listing(2, price="30.00"), pokemon_listing(3, price="32.00")]
    result = estimate_reference_asking_price(charizard(), rows, observed_at=NOW, now=NOW)
    assert result["status"] == "READY", result["rejection_counts"]
    assert result["estimate_minor"] == 3000


@pytest.mark.parametrize("row,reason", [
    (pokemon_listing(1, title="Pokemon Charizard ex SR 134/108 Japanese"), "SET_MISMATCH"),         # no set code
    (pokemon_listing(2, title="Pokemon Charizard ex SR 134/108 SV3a Japanese"), "SET_MISMATCH"),    # another set
    (pokemon_listing(3, title="Pokemon Charizard ex SR 134/108 SV3", aspects={"Language": None}),
     "LANGUAGE_MISMATCH_OR_UNKNOWN"),                                                            # Japanese not stated
    (pokemon_listing(4, title="Pokemon Charizard SR 134/108 SV3 Japanese"), "NAME_MISMATCH"),       # not the ex card
    (pokemon_listing(6, title="Pokemon Charizard ex SR 134/108 SV3 Japanese",
                     aspects={"Finish": None}), "FINISH_MISMATCH_OR_UNKNOWN"),                    # finish not stated
    (pokemon_listing(5, title="Pokemon Charizard ex SR 135/108 SV3 Japanese",
                     aspects={"Card Number": "135/108"}), "CARD_NUMBER_MISMATCH"),
])
def test_japanese_pokemon_other_checks_still_reject(row, reason):
    spec, _ = _reference_spec(charizard())
    assert _matches(row, charizard(), spec) == reason


def test_set_code_in_the_set_specific_is_accepted():
    spec, _ = _reference_spec(charizard())
    row = pokemon_listing(1, title="Pokemon Charizard ex SR 134/108 Japanese", aspects={"Set": "SV3: Ruler of the Black Flame"})
    assert _matches(row, charizard(), spec) is None


def test_first_look_selects_english_titled_japanese_listings_for_detail_reads():
    summaries = [{k: v for k, v in listing(i).items() if k != "localizedAspects"} for i in range(1, 4)]
    assert len(item_detail_candidates(sabo(), summaries)) == 3
    assert item_detail_candidates(sabo(english_twins=None), summaries) == []
