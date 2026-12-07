"""One market price (owner rule 7 Dec 2026): eBay asking from 3+ distinct sellers, else Cardmarket,
else no value; the 28 Nov disagreement check kept; bridged quotes, other languages and other
finishes never count; display and suggestion only, behind TCG_ONE_MARKET_PRICE (default off)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import inventory_reference_values as irv
from app import market_price as mp
from app import recognition

NOW = datetime(2026, 12, 7, 15, tzinfo=timezone.utc)


def asking(sellers, amount=1000, finish="Holo"):
    return {"seller_count": sellers, "estimate_minor": amount, "finish": finish, "observed_at": NOW}


def test_two_sellers_is_cardmarket_three_is_ebay():
    two = mp.decide(asking=asking(2), cardmarket_minor=900)
    three = mp.decide(asking=asking(3), cardmarket_minor=900)
    assert (two["source"], two["market_value_minor"], two["label"]) == ("CARDMARKET", 900, "Cardmarket")
    assert (three["source"], three["market_value_minor"], three["label"]) == ("EBAY_ASKING", 1000, "eBay asking · 3 sellers")


def test_three_sellers_without_cardmarket_is_ebay_and_nothing_is_no_value():
    assert mp.decide(asking=asking(4), cardmarket_minor=None)["source"] == "EBAY_ASKING"
    none = mp.decide(asking=asking(2), cardmarket_minor=None)
    assert none == {"market_value_minor": None, "source": None, "label": "No value yet",
                    "seller_count": None, "checked_at": None}


def test_the_28_nov_check_holds_a_disagreeing_asking_price_back():
    held = mp.decide(asking=asking(5, amount=2000), cardmarket_minor=500)   # 4x and GBP 15 apart
    assert (held["source"], held["market_value_minor"]) == ("CARDMARKET", 500)
    assert held["label"] == "Cardmarket · eBay asking held: it disagrees"
    small = mp.decide(asking=asking(5, amount=200), cardmarket_minor=50)    # 4x but only GBP 1.50 apart
    assert small["source"] == "EBAY_ASKING"


def quote(amount, finish="Holofoil", **extra):
    return {"source": "TCGDEX_CARDMARKET", "finish": finish, "price_gbp_minor": amount, **extra}


def test_cardmarket_quote_is_this_printing_language_and_finish_only():
    ok = mp.cardmarket_quote([quote(700)], finish="Holofoil", language="English", checked=NOW, now=NOW)
    assert ok == 700
    assert mp.cardmarket_quote([quote(700, physical_valuation_eligible=False)], finish="Holofoil",
                               language="English", checked=NOW, now=NOW) is None, "bridged quotes stay out"
    assert mp.cardmarket_quote([quote(700, reference_language="Japanese")], finish="Holofoil",
                               language="English", checked=NOW, now=NOW) is None
    assert mp.cardmarket_quote([quote(700, finish="Reverse Holofoil")], finish="Holofoil",
                               language="English", checked=NOW, now=NOW) is None
    assert mp.cardmarket_quote([quote(700), quote(800)], finish="Holofoil", language="English",
                               checked=NOW, now=NOW) is None, "two amounts: no guess"
    assert mp.cardmarket_quote([quote(700)], finish="Holofoil", language="English",
                               checked=NOW - timedelta(days=8), now=NOW) is None, "stale"
    assert mp.cardmarket_quote([quote(700, source="CARDMARKET_CATALOGUE")], finish="Holofoil",
                               language="English", checked=NOW, now=NOW) is None


class Connection:
    def __init__(self, links, quotes):
        self.links, self.quotes = links, quotes

    async def fetch(self, sql, *args):
        if sql == mp.LINK_SQL:
            return [link for link in self.links if link["catalogue_id"] in args[0]]
        if sql == mp.QUOTES_SQL:
            return self.quotes
        import json
        # ASKING_DISPLAY_SQL: one record per requested key; the view comes from the patched asking_estimate_view.
        return [{"key": wanted["key"]} for wanted in json.loads(args[0])]
    async def fetchval(self, *args):
        return None


def setup(monkeypatch, view):
    from app import reference_asking_display as display
    monkeypatch.setattr(display, "asking_estimate_view", lambda record, now: view)
    cid = str(uuid4())
    link = {"catalogue_id": cid, "provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English",
            "provider_id": "sv02-009"}
    quotes = [{"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English", "provider_id": "sv02-009",
               "quotes": [quote(900)], "pricing_updated_at": NOW}]
    return cid, Connection([link], quotes)


def run(coro):
    return asyncio.run(coro)


def test_market_prices_uses_the_printing_link_and_never_prices_unknown_or_graded(monkeypatch):
    cid, db = setup(monkeypatch, asking(3))
    cards = [{"catalogue_id": cid, "variant": "Holofoil"},
             {"catalogue_id": cid, "variant": "Unknown"},
             {"catalogue_id": cid, "variant": "Holofoil", "grading_company": "PSA", "grade": "10"},
             {"catalogue_id": cid, "variant": "Holofoil", "condition": "Lightly Played"},
             {"catalogue_id": str(uuid4()), "variant": "Holofoil"}]   # no printing link
    out = run(mp.market_prices(db, cards, now=NOW))
    assert set(out) == {0}
    assert out[0]["source"] == "EBAY_ASKING" and out[0]["market_value_minor"] == 1000


def test_another_finishs_asking_price_is_never_this_cards(monkeypatch):
    cid, db = setup(monkeypatch, asking(5, finish="Reverse Holo"))
    out = run(mp.market_prices(db, [{"catalogue_id": cid, "variant": "Holofoil"}], now=NOW))
    assert (out[0]["source"], out[0]["market_value_minor"]) == ("CARDMARKET", 900)


def test_setting_off_changes_nothing(monkeypatch):
    monkeypatch.delenv(mp.SETTING, raising=False)
    items = [{"catalogue_id": str(uuid4()), "market_value_minor": 123}]
    assert run(irv.apply_one_market_price(object(), items, now=NOW)) == items
    rows = run(recognition._apply_one_market_price(object(), [{"catalogue_id": "x", "market_value_minor": 5}]))
    assert rows == [{"catalogue_id": "x", "market_value_minor": 5}]


def test_collection_value_and_scan_result_show_the_same_price(monkeypatch):
    monkeypatch.setenv(mp.SETTING, "true")
    cid, db = setup(monkeypatch, asking(3))
    items = [{"catalogue_id": cid, "product_type": "CARD", "variant": "Holofoil", "language": "English",
              "condition": "Near Mint", "reference_value": {"method": irv.GUIDE, "status": "REFERENCE_ESTIMATE",
                                                            "market_value_minor": 900},
              "recommended_retail_minor": 1100}]
    run(irv.apply_one_market_price(db, items, now=NOW))
    item = items[0]
    assert (item["market_value_minor"], item["pricing_method"]) == (1000, irv.ASKING)
    assert item["reference_value"]["source_label"] == "eBay asking · 3 sellers"
    assert item["recommended_retail_minor"] is None

    class ScanDb(Connection):
        async def fetch(self, sql, *args):
            if sql.startswith("select id,product_type,variant from tcg.catalogue_products"):
                return [{"id": cid, "product_type": "CARD", "variant": "Holofoil"}]
            return await super().fetch(sql, *args)
    scan = ScanDb(db.links, db.quotes)
    rows = run(recognition._apply_one_market_price(scan, [{"catalogue_id": cid, "market_value_minor": 900,
                                                           "market_value_source": "CARDMARKET_ESTIMATE",
                                                           "recommended_retail_minor": 1100}]))
    assert (rows[0]["market_value_minor"], rows[0]["market_value_label"]) == (1000, "eBay asking · 3 sellers")
    assert rows[0]["market_value_source"] == "DROP_RATE_UK_ASKING_MARKET_V1" and rows[0]["recommended_retail_minor"] is None


def test_nothing_here_writes():
    from pathlib import Path
    import re
    source = (Path(mp.__file__)).read_text(encoding="utf-8").lower()
    assert not re.search(r"\b(insert\s+into|update\s+tcg|delete\s+from|store_price_minor\s*=)", source)
