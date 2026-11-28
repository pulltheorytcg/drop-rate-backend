"""Owner decision 28 Nov 2026: Japanese copies use Cardmarket's EU price for the Japanese print."""
from datetime import datetime, timedelta, timezone

import pytest

from app.cardmarket_valuations import guide_values
from app.one_piece_japanese_market import JP_MATCH_BASIS

NOW = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)
EN_SET = "BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]"
JP_SET = "ブースターパック 蒼海の七傑【OP-14】"


def quote(**changes):
    value = {"source": "CARDMARKET_BULK_SINGLES", "product_id": "861234", "expansion_id": 6400,
             "source_field": "trend", "finish": "Non-English regional printing guide",
             "original_currency": "EUR", "original_minor": 250, "price_gbp_minor": 209,
             "observed_at": (NOW - timedelta(hours=20)).isoformat(),
             "valuation_role": "MIXED_NON_ENGLISH_REFERENCE", "condition_specific": False,
             "physical_language_confirmed": False, "physical_valuation_eligible": False,
             "reference_language": "Japanese", "marketplace_region_label": "Non-English",
             "match_basis": JP_MATCH_BASIS, "reference_printing_id": "OP14-020",
             "reference_rarity": "SuperRare",
             "reference_identity": {"name": "ドンキホーテ・ドフラミンゴ", "set_id": "jp-op14",
                                    "card_number": "OP14-020", "set_name": JP_SET},
             "english_checklist_provider_id": "OP14-020", "english_checklist_set_id": "en-op14",
             "english_checklist_provider": "Punk Records",
             "fx_rate_to_gbp": "0.835", "fx_source": "ECB_EURO_REFERENCE_RATES",
             "fx_effective_at": NOW.isoformat(), "fx_retrieved_at": NOW.isoformat()}
    value.update(changes)
    return value


def refs(jp_quote=None):
    japanese = dict(provider="Punk Records", system_code="ONE_PIECE_CARD_GAME", provider_id="OP14-020",
                    reference_language="Japanese", reference_name="ドンキホーテ・ドフラミンゴ",
                    reference_number="OP14-020", reference_set_name=JP_SET, reference_rarity="SuperRare",
                    set_id="jp-op14", quotes=[jp_quote or quote()])
    english = dict(provider="Punk Records", system_code="ONE_PIECE_CARD_GAME", provider_id="OP14-020",
                   reference_language="English", reference_name="Donquixote Doflamingo",
                   reference_number="OP14-020", reference_set_name=EN_SET, reference_rarity="SuperRare",
                   set_id="en-op14", quotes=[])
    return [japanese, english]


def product(**changes):
    value = dict(product_type="CARD", game="One Piece", language="", name="Donquixote Doflamingo",
                 set_name="The Azure Sea's Seven", card_number="OP14-020", variant="Foil", rarity="Super Rare")
    value.update(changes)
    return value


def test_japanese_base_copy_gets_the_japanese_print_price():
    values = guide_values(product(), refs(), now=NOW)
    japanese = [v for v in values if v["language"] == "Japanese"]
    assert len(japanese) == 1
    assert japanese[0]["evidence"]["quote"]["price_gbp_minor"] == 209
    assert japanese[0]["evidence"]["reference"]["reference_language"] == "Japanese"
    # Nothing here creates an English value from a Japanese print.
    assert all(v["language"] == "Japanese" for v in values)


@pytest.mark.parametrize("changes", [
    {"name": "Donquixote Doflamingo (Parallel)"},  # a parallel never takes the base price
    {"variant": "Normal"},                          # SR is a foil card
    {"set_name": "PRB02 - One Piece Card the Best Vol. 2"},  # reprint
    {"rarity": "Rare"},
    {"language": "English"},
    {"card_number": "OP14-020_p1"},
])
def test_fail_closed(changes):
    assert [v for v in guide_values(product(**changes), refs(), now=NOW) if v["language"] == "Japanese"] == []


@pytest.mark.parametrize("changes", [
    {"match_basis": "SOMETHING_ELSE"}, {"observed_at": (NOW - timedelta(days=9)).isoformat()},
    {"price_gbp_minor": 999}, {"english_checklist_set_id": "other"}, {"reference_printing_id": "OP14-020_p1"},
])
def test_stale_or_inconsistent_quote_is_ignored(changes):
    assert [v for v in guide_values(product(), refs(quote(**changes)), now=NOW)
            if v["language"] == "Japanese"] == []


def test_eb04_japanese_copy_matches_cardmarkets_release_title_via_bridge_only():
    from app.one_piece_cardtrader_market import JP_BRIDGE_BASIS
    q = quote(match_basis=JP_BRIDGE_BASIS, marketplace_release_title="eggheadcrisis")
    values = guide_values(product(set_name="Egghead Crisis"), refs(q), now=NOW)
    assert [v["language"] for v in values] == ["Japanese"]
    # The pairing matcher's basis cannot borrow a marketplace title.
    q = quote(marketplace_release_title="eggheadcrisis")
    assert guide_values(product(set_name="Egghead Crisis"), refs(q), now=NOW) == []
