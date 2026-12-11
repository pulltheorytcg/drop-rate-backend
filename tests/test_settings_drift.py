"""Founder read: switches whose live value differs from the code default (settings_drift.py, 11 Dec 2026)."""
from __future__ import annotations

import inspect
from types import SimpleNamespace

from app import main, settings_drift


def _defaults():
    return {row["env"]: row for row in settings_drift.settings_defaults()}


def test_settings_defaults_are_read_from_from_env():
    rows = _defaults()
    assert rows["TCG_EBAY_MARKET_REFRESH_ENABLED"] == {
        "field": "ebay_market_refresh_enabled", "env": "TCG_EBAY_MARKET_REFRESH_ENABLED", "kind": "bool", "default": False}
    assert rows["TCG_ROUTE_ERROR_WATCH_ENABLED"]["default"] is True
    assert rows["TCG_EBAY_MARKET_REFRESH_MAX_GROUPS"] == {
        "field": "ebay_market_refresh_max_groups", "env": "TCG_EBAY_MARKET_REFRESH_MAX_GROUPS", "kind": "int", "default": 500}
    assert len(rows) > 100


def test_direct_switches_are_found_with_their_defaults():
    rows = {row["env"]: row for row in settings_drift.direct_switches()}
    assert rows["TCG_ONE_MARKET_PRICE"]["default"] is False and rows["TCG_ONE_MARKET_PRICE"]["where"] == "market_price.py"
    assert rows["TCG_SELLER_LISTING_CHECK_ENABLED"]["default"] is False
    assert "TCG_SCAN_BENCH_ENABLED" in rows


def _settings(**changes):
    values = {row["field"]: row["default"] for row in settings_drift.settings_defaults()}
    values.update(database_url="postgresql://secret@example.invalid/db", trawl_api_key="never-shown")
    values.update(changes)
    return SimpleNamespace(**values)


def test_a_switch_on_against_its_default_off_is_listed_and_nothing_else():
    result = settings_drift.drift(_settings(ebay_market_refresh_enabled=True), environ={})
    assert result["differences"] == [{"env": "TCG_EBAY_MARKET_REFRESH_ENABLED", "field": "ebay_market_refresh_enabled",
                                      "kind": "bool", "default": False, "live": True, "source": "settings.py"}]
    assert result["checked"] > 100


def test_direct_switches_compare_the_environment():
    result = settings_drift.drift(_settings(), environ={"TCG_ONE_MARKET_PRICE": "true", "TCG_SCAN_BENCH_ENABLED": " "})
    assert [row["env"] for row in result["differences"]] == ["TCG_ONE_MARKET_PRICE"]
    assert result["differences"][0]["live"] is True and result["differences"][0]["source"] == "market_price.py"


def test_text_values_are_never_returned():
    result = settings_drift.drift(_settings(ebay_market_refresh_enabled=True), environ={"TCG_ONE_MARKET_PRICE": "on"})
    text = repr(result)
    assert "secret" not in text and "never-shown" not in text and "example.invalid" not in text
    assert all(row["kind"] in {"bool", "int", "choice"} for row in result["differences"])


def test_the_route_is_founder_only_and_wired():
    source = inspect.getsource(settings_drift)
    assert 'prefix="/api/v1/founder/settings-drift"' in source
    assert "dependencies=[Depends(require_platform_admin_request)]" in source
    assert "app.include_router(settings_drift_router)" in inspect.getsource(main)
