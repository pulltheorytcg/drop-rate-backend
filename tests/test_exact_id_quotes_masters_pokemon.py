"""19 Dec 2026: Cardmarket guides tied to one exact product through CardTrader's Cardmarket ID,
for English Dragon Ball Super Masters and for English Pokemon printings TCGdex does not price.
Both default OFF (TCG_EXACT_ID_QUOTES_MASTERS, TCG_EXACT_ID_QUOTES_POKEMON)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import market_price as mp

NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)


# --- Dragon Ball Super Masters ---------------------------------------------------------------------

def masters(amount, field="trend", finish="Normal", **extra):
    return {"source": "CARDMARKET_BULK_SINGLES", "finish": finish, "price_gbp_minor": amount,
            "physical_valuation_eligible": False, "source_field": field, "product_id": "316553",
            "match_basis": mp.MASTERS_EXACT_BASIS, "reference_printing_id": "428001:BT1-003.png", **extra}


def priced(quotes, finish="Normal"):
    return mp.cardmarket_quote(quotes, finish=finish, language="English", checked=NOW, now=NOW)


def test_masters_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv(mp.MASTERS_EXACT_SETTING, raising=False)
    assert mp.masters_exact_enabled() is False
    assert priced([masters(700)]) is None
    monkeypatch.setenv(mp.MASTERS_EXACT_SETTING, "maybe")
    assert priced([masters(700)]) is None, "an unreadable switch value is off"


def test_masters_exact_id_quote_counts_in_its_own_finish_only(monkeypatch):
    monkeypatch.setenv(mp.MASTERS_EXACT_SETTING, "true")
    both = [masters(700), masters(1900, field="trend-foil", finish="Holofoil")]
    assert priced(both, "Normal") == 700
    assert priced(both, "Foil") == 1900
    assert priced(both, "Reverse Holofoil") is None
    assert priced(both, "Unknown") is None
    assert priced(both + both, "Normal") == 700, "the same quote read twice is still one price"
    assert priced(both + [masters(800)], "Normal") is None, "two amounts for one finish: no guess"


@pytest.mark.parametrize("change", [
    {"match_basis": "EXACT_MASTERS_PROMO_NAME_UNIQUE_IN_PROMO_EXPANSION"},     # name match, not an ID
    {"match_basis": "EXACT_RELEASE_ALIAS_AND_UNIQUE_PRINTING"},
    {"match_basis": "EXACT_MASTERS_OFFICIAL_LEADER_FACE_PAIR_REFERENCE"},
    {"source_field": "avg30", "guide_window_days": 30},                        # 30-day fallback
    {"source_field": "low"},
    {"reference_printing_id": None},
    {"reference_printing_id": "428001:BT1-003_p1"},                            # parallel
    {"product_id": None}, {"product_id": "abc"},                               # invalid provider data
    {"source": "POKEWALLET_DBS_CARDMARKET_CATALOGUE"},
    {"price_gbp_minor": 0}, {"price_gbp_minor": "700"}, {"price_gbp_minor": None},
])
def test_masters_other_ineligible_or_invalid_quotes_never_count(monkeypatch, change):
    monkeypatch.setenv(mp.MASTERS_EXACT_SETTING, "true")
    assert priced([masters(700, **change)]) is None


def test_masters_stale_guide_and_other_language_never_count(monkeypatch):
    monkeypatch.setenv(mp.MASTERS_EXACT_SETTING, "true")
    assert mp.cardmarket_quote([masters(700)], finish="Normal", language="English",
                               checked=NOW - timedelta(days=8), now=NOW) is None
    assert mp.cardmarket_quote([masters(700, reference_language="Japanese")], finish="Normal",
                               language="English", checked=NOW, now=NOW) is None


def test_masters_switch_does_not_open_one_piece_or_pokemon_quotes(monkeypatch):
    monkeypatch.setenv(mp.MASTERS_EXACT_SETTING, "true")
    monkeypatch.setenv("TCG_EXACT_ID_CARDMARKET_QUOTES", "false")
    one_piece = masters(303, match_basis="CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID",
                        finish="Printing guide", reference_printing_id="OP01-001")
    assert priced([one_piece]) is None
    pokemon = {"source": "CARDMARKET_CATALOGUE", "finish": "Printing guide", "price_gbp_minor": 500,
               "physical_valuation_eligible": False, "source_field": "trend", "product_id": "1",
               "match_basis": mp.POKEMON_EXACT_BASIS}
    assert priced([pokemon]) is None


# --- Pokemon ---------------------------------------------------------------------------------------

def guide(trend=1892, holo=None, **extra):
    base = {"source": "CARDMARKET_CATALOGUE", "product_id": "398449", "match_basis": mp.POKEMON_EXACT_BASIS,
            "physical_valuation_eligible": False, "valuation_role": "MIXED_LANGUAGE_REFERENCE"}
    quotes = [{**base, "finish": "Printing guide", "source_field": "trend", "price_gbp_minor": trend, **extra}]
    if holo is not None:
        quotes.append({**base, "finish": "Alternative foil guide", "source_field": "trend-holo",
                       "price_gbp_minor": holo, **extra})
    return quotes


def exact(quotes, finish="Normal", checked=NOW, tcgdex=None):
    return mp.pokemon_exact_guide(quotes, finish=finish, checked=checked, now=NOW, tcgdex_quotes=tcgdex)


def test_pokemon_normal_row_takes_the_trend():
    assert exact(guide()) == 1892
    assert exact(guide(holo=391)) == 1892, "the other foil's figure never becomes the Normal price"


def test_pokemon_holofoil_row_only_when_cardmarket_prices_one_version():
    assert exact(guide(), "Holofoil") == 1892
    assert exact(guide(holo=391), "Holofoil") is None, "trend-holo may be this Holofoil or a reverse: no guess"


def test_pokemon_reverse_and_unknown_finishes_are_never_priced_this_way():
    for finish in ("Reverse Holofoil", "Foil", "Unknown", "", None):
        assert exact(guide(), finish) is None
        assert exact(guide(holo=391), finish) is None


@pytest.mark.parametrize("quotes", [
    None, [], "[]", [None], [{}],
    guide(trend=0), guide(trend=-5), guide(trend="1892"), guide(trend=None), guide(trend=True),
    guide(match_basis="UNIQUE_NAME_IN_COMPLETE_RELEASE_CHECKLISTS"),            # name match, not an ID
    guide(match_basis="UNIQUE_PRINTED_SYMBOL_NAME_IN_COMPLETE_RELEASE_CHECKLISTS"),
    guide(source="POKEWALLET_POKEMON_CARDMARKET_CATALOGUE"),
    guide(source="TCGDEX_TCGPLAYER"),
    guide(product_id=None), guide(product_id="x1"),
    guide(guide_window_days=30),
    guide() + guide(),                                                          # two trends
    guide() + [dict(guide()[0], product_id="999999", source_field="trend-holo")],  # two products
    [dict(guide()[0], source_field="avg7")],                                    # not the trend
    [dict(guide()[0], finish="Normal")],                                        # not the printing guide
    guide() * 5,
])
def test_pokemon_invalid_or_unclear_guides_fail_closed(quotes):
    assert exact(quotes) is None


def test_pokemon_stale_or_undated_guide_is_not_a_price():
    assert exact(guide(), checked=NOW - timedelta(days=7, minutes=1)) is None
    assert exact(guide(), checked=NOW + timedelta(minutes=1)) is None
    assert exact(guide(), checked=None) is None
    assert exact(guide(), checked="not a date") is None


def test_pokemon_tcgdex_naming_another_product_blocks_the_guide():
    same = [{"source": "TCGDEX_CARDMARKET", "product_id": "398449", "finish": "Reverse Holofoil"}]
    other = [{"source": "TCGDEX_CARDMARKET", "product_id": "777", "finish": "Reverse Holofoil"}]
    assert exact(guide(), tcgdex=same) == 1892
    assert exact(guide(), tcgdex=other) is None
    assert exact(guide(), tcgdex=[{"source": "TCGDEX_TCGPLAYER", "product_id": "777"}]) == 1892, \
        "a TCGplayer id is not a Cardmarket id"


class Connection:
    """LINK, QUOTES, the exact-guide query and asking, with every statement recorded."""

    def __init__(self, links, quotes, guides, *, guide_error=None):
        self.links, self.quotes, self.guides, self.guide_error, self.seen = links, quotes, guides, guide_error, []

    async def fetch(self, sql, *args):
        self.seen.append(sql)
        if sql == mp.LINK_SQL:
            return [link for link in self.links if link["catalogue_id"] in args[0]]
        if sql == mp.QUOTES_SQL:
            return self.quotes
        if sql == mp.POKEMON_GUIDE_SQL:
            if self.guide_error:
                raise self.guide_error
            wanted = {(k["provider"], k["system_code"], k["language"], k["provider_id"])
                      for k in json.loads(args[0])}
            return [g for g in self.guides
                    if (g["provider"], g["system_code"], g["language"], g["provider_id"]) in wanted]
        return []  # asking: none


def printing(provider_id, language="English", system="POKEMON_TCG"):
    return {"provider": "TCGdex", "system_code": system, "language": language, "provider_id": provider_id}


def world(*, guide_quotes=None, tcgdex=None, language="English", guide_error=None, as_text=False):
    cid = str(uuid4())
    link = {"catalogue_id": cid, **printing("sm12-1", language), "link_key": ""}
    quotes = [{**printing("sm12-1", language), "quotes": tcgdex, "pricing_updated_at": NOW}] if tcgdex else []
    stored = guide() if guide_quotes is None else guide_quotes
    guides = [{**printing("sm12-1"), "quotes": json.dumps(stored) if as_text else stored,
               "pricing_updated_at": NOW - timedelta(hours=9)}]
    return cid, Connection([link], quotes, guides, guide_error=guide_error)


def prices(db, cards):
    return asyncio.run(mp.market_prices(db, cards, now=NOW))


def test_off_by_default_no_extra_query_and_no_price(monkeypatch):
    monkeypatch.delenv(mp.POKEMON_EXACT_SETTING, raising=False)
    cid, db = world()
    out = prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"}])
    assert out[0]["market_value_minor"] is None and out[0]["label"] == "No value yet"
    assert mp.POKEMON_GUIDE_SQL not in db.seen


def test_on_a_card_tcgdex_does_not_price_takes_its_exact_guide(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_EXACT_SETTING, "true")
    for as_text in (False, True):
        cid, db = world(as_text=as_text)
        out = prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"},
                          {"catalogue_id": cid, "variant": "Reverse Holofoil", "language": "English"},
                          {"catalogue_id": cid, "variant": "Unknown", "language": "English"},
                          {"catalogue_id": cid, "variant": "Normal", "language": "English", "grade": "10"}])
        assert (out[0]["market_value_minor"], out[0]["source"], out[0]["label"]) == (1892, "CARDMARKET", "Cardmarket")
        assert out[1]["market_value_minor"] is None
        assert 2 not in out and 3 not in out, "unknown finish and graded copies are never priced here"
    # Asked twice (retry): the same answer, and nothing is written anywhere.
    assert prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"}])[0]["market_value_minor"] == 1892
    for sql in db.seen:
        text = " ".join(sql.split()).lower()
        assert text.startswith(("select", "with")) and not any(
            word in text for word in ("insert into", "update tcg", "delete from"))


def test_tcgdex_own_quote_comes_first_and_the_guide_only_fills_a_gap(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_EXACT_SETTING, "true")
    own = [{"source": "TCGDEX_CARDMARKET", "finish": "Normal", "price_gbp_minor": 1500, "product_id": "398449"}]
    cid, db = world(tcgdex=own)
    assert prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"}])[0]["market_value_minor"] == 1500
    # TCGdex prices only the reverse and names another product: the sources disagree, no guide price.
    other = [{"source": "TCGDEX_CARDMARKET", "finish": "Reverse Holofoil", "price_gbp_minor": 90, "product_id": "5"}]
    cid, db = world(tcgdex=other)
    out = prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"},
                      {"catalogue_id": cid, "variant": "Reverse Holofoil", "language": "English"}])
    assert out[0]["market_value_minor"] is None and out[1]["market_value_minor"] == 90


def test_japanese_printings_are_never_asked_for_or_given_the_guide(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_EXACT_SETTING, "true")
    cid, db = world(language="Japanese")
    out = prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "Japanese"}])
    assert out[0]["market_value_minor"] is None and mp.POKEMON_GUIDE_SQL not in db.seen


def test_a_snapshot_still_wins_and_a_bad_guide_leaves_the_card_blank(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_EXACT_SETTING, "true")
    cid, db = world()
    card = {"catalogue_id": cid, "variant": "Normal", "language": "English", "cardmarket_snapshot_minor": 444}
    assert prices(db, [card])[0]["market_value_minor"] == 444
    cid, db = world(guide_quotes=guide(match_basis="UNIQUE_NAME_IN_COMPLETE_RELEASE_CHECKLISTS"))
    assert prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"}])[0]["market_value_minor"] is None


def test_partial_page_one_card_with_a_guide_one_without(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_EXACT_SETTING, "true")
    cid, db = world()
    other = str(uuid4())
    db.links.append({"catalogue_id": other, **printing("sm12-2"), "link_key": ""})
    out = prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"},
                      {"catalogue_id": other, "variant": "Normal", "language": "English"}])
    assert out[0]["market_value_minor"] == 1892 and out[1]["market_value_minor"] is None


def test_a_database_failure_is_raised_not_turned_into_a_price(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_EXACT_SETTING, "true")
    cid, db = world(guide_error=RuntimeError("statement timeout"))
    with pytest.raises(RuntimeError):
        prices(db, [{"catalogue_id": cid, "variant": "Normal", "language": "English"}])


def test_the_guide_query_is_read_only_english_pokemon_unexpired_and_identity_checked():
    sql = " ".join(mp.POKEMON_GUIDE_SQL.split()).lower()
    assert sql.startswith("select") and not any(w in sql for w in ("insert", "update ", "delete", " for update"))
    assert "b.system_code = 'pokemon_tcg' and b.language = 'english'" in sql
    assert "b.expires_at > $2" in sql
    assert "b.quotes->0->'reference_identity' = jsonb_build_object(" in sql
