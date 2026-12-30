"""Price movement over 30 and 90 days on public card pages (30 Dec 2026), off by default."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from uuid import uuid4

import pytest

from app import card_page_movement as mv
from app import card_pages as cp
from app import price_marks, set_guides
from test_plan30_card_pages import EBAY, NONE, NOW, Shopify, _card, _no_sleep, world  # noqa: F401 - fixture
from test_price_source_not_shown import NO_SOURCE, PRICE_DATE

TODAY = NOW.date()
NEW_KEYS = {"change_30d_pct", "price_30d_ago", "change_90d_pct", "price_90d_ago"}
# card_fields output of the code before this feature (commit 7d4018d), for the three cards below.
DIGESTS_BEFORE = ["be98778a17a8332721f072e7237a86e5", "69e3096362bf6d5eb35f9e84dedf5963",
                  "6c0fa8536ae7ecd0e4c7ed3622389b2e"]


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(mv.SETTING, "true")


def _fields(movement, price=EBAY, **kwargs):
    return cp.card_fields(_card(price=price, **kwargs), set_gid=None, related=[], now=NOW, movement=movement)


def _row(minor, on, key="k"):
    return {"card_key": key, "start_minor": minor, "start_on": on}


# --- Switched off --------------------------------------------------------------------------

def test_switch_is_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv(mv.SETTING, raising=False)
    assert not mv.enabled()
    monkeypatch.setenv(mv.SETTING, "on")
    assert mv.enabled()


@pytest.mark.parametrize("movement", [None, {}, {30: 2000, 90: 2000}])
def test_switched_off_the_page_and_its_digest_are_exactly_as_before(monkeypatch, movement) -> None:
    monkeypatch.delenv(mv.SETTING, raising=False)
    cards = [_card(price=EBAY), _card(price=EBAY, stock=["gid://shopify/Product/1"]), _card(price=NONE)]
    pages = [cp.card_fields(c, set_gid="gid://s/1", related=["a"], now=NOW, movement=movement) for c in cards]
    assert [p["data_digest"] for p in pages] == DIGESTS_BEFORE
    assert all(len(p) == 20 and not NEW_KEYS & set(p) for p in pages)


# --- The figures ---------------------------------------------------------------------------

@pytest.mark.parametrize(("earlier", "pct", "ago", "sentence"), [
    (3400, "25.0", "34.00", "Up 25.0% over 30 days."),
    (5000, "-15.0", "50.00", "Down 15.0% over 30 days."),
    (4250, "0.0", "42.50", "No change over 30 days."),
])
def test_up_down_and_unchanged(on, earlier, pct, ago, sentence) -> None:
    fields = _fields({30: earlier})
    assert (fields["change_30d_pct"], fields["price_30d_ago"]) == (pct, ago)
    assert (fields["change_90d_pct"], fields["price_90d_ago"]) == ("", "")
    assert f"UK price: £42.50. {sentence} None in stock" in fields["intro"]
    plain = _fields(None)
    assert {k: fields[k] for k in ("seo_title", "seo_description", "price_gbp", "noindex")} == \
        {k: plain[k] for k in ("seo_title", "seo_description", "price_gbp", "noindex")}


def test_a_move_too_small_to_show_is_not_called_no_change(on) -> None:
    fields = _fields({30: 100_000}, price={**EBAY, "market_value_minor": 99_990})
    assert fields["change_30d_pct"] == "0.0" and "over 30 days" not in fields["intro"]


def test_each_period_stands_alone(on) -> None:
    only_90 = _fields({90: 8500})
    assert only_90["change_30d_pct"] == only_90["price_30d_ago"] == ""
    assert (only_90["change_90d_pct"], only_90["price_90d_ago"]) == ("-50.0", "85.00")
    assert "Down 50.0% over 90 days." in only_90["intro"] and "30 days" not in only_90["intro"]
    both = _fields({30: 3400, 90: 8500})
    assert "Up 25.0% over 30 days. Down 50.0% over 90 days." in both["intro"]


def test_no_earlier_mark_leaves_the_fields_blank(on) -> None:
    fields = _fields({})
    assert {k: fields[k] for k in NEW_KEYS} == dict.fromkeys(NEW_KEYS, "")
    assert fields["intro"] == _fields(None)["intro"]


def test_a_card_under_a_pound_then_shows_no_movement(on) -> None:
    assert _fields({30: 99})["change_30d_pct"] == ""
    assert _fields({30: 100})["change_30d_pct"] == "4150.0"


def test_an_estimate_never_moves(on, monkeypatch) -> None:
    monkeypatch.setattr(cp, "page_amount", lambda _card: 420)
    fields = _fields({30: 300, 90: 300}, price=NONE)
    assert "UK price: £4.20." in fields["intro"] and "over" not in fields["intro"]
    assert {fields[k] for k in NEW_KEYS} == {""}


@pytest.mark.parametrize("price", [
    {**EBAY, "seller_count": 2},
    {"market_value_minor": 4250, "source": "CARDMARKET", "match_basis": "UNKNOWN"},
    {"market_value_minor": 4250, "source": None},
])
def test_a_price_that_is_not_firm_shows_no_movement(on, price) -> None:
    assert {_fields({30: 3400, 90: 3400}, price=price)[k] for k in NEW_KEYS} == {""}


@pytest.mark.parametrize("bad", [None, 0, -500, "abc", "3400", 3400.5, True, float("nan")])
def test_bad_amounts_give_blanks_and_never_raise(on, bad) -> None:
    assert {_fields({30: bad, 90: bad})[k] for k in NEW_KEYS} == {""}
    assert mv.change_pct(3400, bad) == ""
    assert mv.earlier_prices([_row(bad, TODAY - timedelta(days=30))], days=30, today=TODAY) == {}


def test_same_inputs_give_the_same_digest(on) -> None:
    first, second = _fields({30: 3400, 90: 5000}), _fields({90: 5000, 30: 3400})
    assert first == second
    assert first["data_digest"] != _fields({30: 3300, 90: 5000})["data_digest"]


def test_new_text_names_no_source_and_no_date(on) -> None:
    for movement in ({30: 3400, 90: 5000}, {30: 4250, 90: 4250}):
        fields = _fields(movement)
        for text in (fields["intro"], fields["seo_description"], *(fields[k] for k in NEW_KEYS)):
            assert not NO_SOURCE.search(text) and not PRICE_DATE.search(text), text


# --- The marks -----------------------------------------------------------------------------

@pytest.mark.parametrize(("days", "tolerance"), [(30, 3), (90, 7)])
def test_only_a_mark_close_to_the_day_counts(days, tolerance) -> None:
    target = TODAY - timedelta(days=days)
    for offset in (-tolerance, 0, tolerance):
        rows = [_row(500, target + timedelta(days=offset))]
        assert mv.earlier_prices(rows, days=days, today=TODAY) == {"k": 500}
    for offset in (-tolerance - 1, tolerance + 1):  # too old, or the first mark came later
        rows = [_row(500, target + timedelta(days=offset))]
        assert mv.earlier_prices(rows, days=days, today=TODAY) == {}
    assert mv.earlier_prices([_row(500, None)], days=days, today=TODAY) == {}


# --- The whole pass ------------------------------------------------------------------------

KEY = "Punk Records|ONE_PIECE_CARD_GAME|English|OP09-001"
PAGE = ("card", "card-1-op09-001-english")


class Shop(Shopify):
    def __init__(self, fields=mv.FIELDS, field_type="single_line_text_field"):
        super().__init__()
        self.definition = [{"key": k, "type": {"name": field_type}} for k in fields]
        self.definition_reads = 0

    async def graphql(self, *, query, variables=None):
        if "metaobjectDefinitionByType" in query:
            self.definition_reads += 1
            assert variables == {"type": "card"}
            if self.definition is None:
                raise RuntimeError("Shopify is down")
            return {"metaobjectDefinitionByType": {"fieldDefinitions": self.definition}}
        return await super().graphql(query=query, variables=variables)


@pytest.fixture
def marks(world, monkeypatch):  # noqa: F811
    reads = []

    async def between(_pool, _actor, system_code, start: date, end: date):
        reads.append((system_code, (end - start).days))
        return [_row(3400, start, KEY)]

    async def guide_marks(*_a, **_k):
        return {}

    monkeypatch.setattr(price_marks, "between", between)
    monkeypatch.setattr(set_guides, "prepare", guide_marks)
    return reads


def _pass(shop):
    return asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))["counts"]


def test_pass_writes_movement_with_two_reads_and_a_second_pass_writes_nothing(on, marks) -> None:
    shop = Shop()
    assert _pass(shop)["movement"] == "ON"
    assert marks == [("ONE_PIECE_CARD_GAME", 30), ("ONE_PIECE_CARD_GAME", 90)]  # not one per card
    page = shop.pages[PAGE]["fields"]
    assert (page["change_30d_pct"], page["price_90d_ago"]) == ("25.0", "34.00")
    assert shop.pages[("card", "card-2-op09-002-english")]["fields"]["change_30d_pct"] == ""  # no price
    _pass(shop)  # related cards fill in on the second pass, as before this feature
    writes = [w for w in shop.writes if w[0] == "card"]
    _pass(shop)
    assert [w for w in shop.writes if w[0] == "card"] == writes


def test_switched_off_the_pass_asks_and_reads_nothing_new(monkeypatch, marks) -> None:
    monkeypatch.delenv(mv.SETTING, raising=False)
    shop = Shop()
    assert "movement" not in _pass(shop)
    assert shop.definition_reads == 0 and marks == []
    assert not NEW_KEYS & set(shop.pages[PAGE]["fields"])


@pytest.mark.parametrize(("shop", "state"), [
    (Shop(fields=()), "DEFINITION_NOT_READY"),
    (Shop(fields=mv.FIELDS[:3]), "DEFINITION_NOT_READY"),
    (Shop(field_type="number_integer"), "DEFINITION_NOT_READY"),
    (Shop(), "DEFINITION_UNREADABLE"),
])
def test_page_type_without_the_fields_leaves_pages_as_before(on, marks, monkeypatch, caplog, shop, state) -> None:
    if state == "DEFINITION_UNREADABLE":
        shop.definition = None
    counts = _pass(shop)
    assert counts["movement"] == state and counts["errors"] == 0 and marks == []
    assert "CARD_PAGES_MOVEMENT_SKIPPED" in caplog.text
    on_page = shop.pages[PAGE]["fields"]
    assert not NEW_KEYS & set(on_page) and "over 30 days" not in on_page["intro"]
    monkeypatch.delenv(mv.SETTING)
    off = Shop()
    _pass(off)
    assert off.pages[PAGE]["digest"] == shop.pages[PAGE]["digest"]


def test_unreadable_marks_blank_the_fields_and_never_stop_the_pass(on, marks, monkeypatch) -> None:
    async def broken(*_a):
        raise RuntimeError("no database")

    monkeypatch.setattr(price_marks, "between", broken)
    shop = Shop()
    counts = _pass(shop)
    assert counts["movement"] == "MARKS_UNREADABLE" and counts["errors"] == 0
    assert {shop.pages[PAGE]["fields"][k] for k in NEW_KEYS} == {""}
