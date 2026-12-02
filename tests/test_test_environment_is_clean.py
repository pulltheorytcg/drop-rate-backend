"""The test process starts without production settings (see tests/conftest.py)."""
import os

import conftest


def test_no_production_setting_is_visible_to_a_test():
    assert conftest.production_variable_names() == []
    for name in ("TCG_DATABASE_URL", "TCG_RECOGNITION_MODEL", "DROP_RATE_SUPABASE_PLAN", "RAILWAY_ENVIRONMENT"):
        assert name not in os.environ


def test_a_test_can_still_set_what_it_needs(monkeypatch):
    monkeypatch.setenv("TCG_RECOGNITION_MODEL", "chosen-by-this-test")
    assert os.environ["TCG_RECOGNITION_MODEL"] == "chosen-by-this-test"


def test_the_prefixes_cover_every_kind_of_production_name():
    sample = {"TCG_STRIPE_SECRET_KEY": "x", "DROP_RATE_CATALOGUE_BULK_HOLD": "x", "BASE44_MARKET_API_KEY": "x",
              "LOVABLE_MARKET_API_URL": "x", "MARKET_API_KEY": "x", "RAILWAY_ENVIRONMENT": "x",
              "PATH": "x", "CI": "x", "GITHUB_ACTIONS": "x", "PYTHONUNBUFFERED": "x"}
    assert conftest.production_variable_names(sample) == sorted(
        ["TCG_STRIPE_SECRET_KEY", "DROP_RATE_CATALOGUE_BULK_HOLD", "BASE44_MARKET_API_KEY",
         "LOVABLE_MARKET_API_URL", "MARKET_API_KEY", "RAILWAY_ENVIRONMENT"])
