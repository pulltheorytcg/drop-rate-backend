"""Owner decision 12 Dec 2026 (delegated): a mixed-language Cardmarket guide is a labelled guide only, never the
price. Behind TCG_MIXED_GUIDE_LABEL_ONLY, off by default."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import market_price
from app.inventory_reference_values import GUIDE, resolve_reference_value

NOW = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
CAT = str(uuid4())


def item():
    return dict(catalogue_id=CAT, product_type="CARD", language="English", catalogue_language="English",
                condition="Near Mint", grading_company=None, grade=None, seal_status=None)


def guide(role):
    return dict(snapshot_id=uuid4(), catalogue_id=CAT, basis_language="English", basis_condition=None,
                grading_company=None, grade=None, seal_status=None, market_value_minor=450, method=GUIDE,
                algorithm_version="drop-rate-market-v4", reference_current=True, guide_role=role,
                evidence_checked_at=NOW - timedelta(days=1), calculated_at=NOW - timedelta(hours=1))


def quote(role, eligible=None):
    q = {"source": "CARDMARKET_BULK_SINGLES", "finish": "Printing guide", "price_gbp_minor": 450,
         "valuation_role": role}
    if eligible is not None:
        q["physical_valuation_eligible"] = eligible
    return q


@pytest.fixture
def switch(monkeypatch):
    def set_to(value):
        if value is None:
            monkeypatch.delenv(market_price.MIXED_GUIDE_SETTING, raising=False)
        else:
            monkeypatch.setenv(market_price.MIXED_GUIDE_SETTING, value)
    return set_to


@pytest.mark.parametrize("role", ["MIXED_LANGUAGE_REFERENCE", "MIXED_NON_ENGLISH_REFERENCE", "UK_REFERENCE", None])
def test_switch_off_changes_nothing(switch, role):
    switch(None)
    assert not market_price.mixed_guide_label_only()
    assert resolve_reference_value(item(), [guide(role)], now=NOW)["market_value_minor"] == 450
    assert market_price.cardmarket_quote([quote(role)], finish="Foil", language="English",
                                         checked=NOW - timedelta(days=1), now=NOW) == 450


@pytest.mark.parametrize("role", ["MIXED_LANGUAGE_REFERENCE", "MIXED_NON_ENGLISH_REFERENCE"])
def test_switch_on_a_mixed_language_guide_is_never_the_value(switch, role):
    switch("true")
    resolved = resolve_reference_value(item(), [guide(role)], now=NOW)
    assert resolved["market_value_minor"] is None and resolved["method"] is None
    # physical_valuation_eligible missing (Dragon Ball, some One Piece quotes): the role alone excludes it.
    assert market_price.cardmarket_quote([quote(role)], finish="Foil", language="English",
                                         checked=NOW - timedelta(days=1), now=NOW) is None
    # No value: the one-price rule says so; eBay asking from 3+ sellers still prices the card.
    assert market_price.decide(asking=None, cardmarket_minor=None)["label"] == "No value yet"
    asking = {"seller_count": 3, "estimate_minor": 600, "observed_at": NOW}
    assert market_price.decide(asking=asking, cardmarket_minor=None)["market_value_minor"] == 600


@pytest.mark.parametrize("role", ["UK_REFERENCE", None])
def test_switch_on_a_single_language_guide_still_prices(switch, role):
    switch("on")
    assert resolve_reference_value(item(), [guide(role)], now=NOW)["market_value_minor"] == 450
    assert market_price.cardmarket_quote([quote(role)], finish="Foil", language="English",
                                         checked=NOW - timedelta(days=1), now=NOW) == 450


def test_switch_on_a_stale_mixed_guide_is_not_a_last_known_value_either(switch):
    switch("1")
    old = guide("MIXED_LANGUAGE_REFERENCE")
    old["evidence_checked_at"] = NOW - timedelta(days=9)
    resolved = resolve_reference_value(item(), [old], now=NOW)
    assert resolved["market_value_minor"] is None and resolved["last_known_minor"] is None


def test_the_snapshot_query_reads_the_guide_role():
    from app.inventory_reference_values import REFERENCE_VALUES_SQL
    assert "s.evidence->'quote'->>'valuation_role' as guide_role" in REFERENCE_VALUES_SQL
    assert "d.guide_role" in REFERENCE_VALUES_SQL
