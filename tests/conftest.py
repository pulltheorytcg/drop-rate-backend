"""Run every test with no production settings in its environment.

Railway runs this suite as the deploy's pre-deploy step, inside the production
service, so the process starts with about 140 production variables: database
URL, Shopify/eBay/Stripe/OpenAI credentials and every feature flag. GitHub's
checks run with none of them. Any test that read a setting it did not set itself
therefore behaved differently on Railway, and deploys failed although every
check was green (20 failed deploys from 25 Oct to 2 Dec 2026; two of them timed
out). It is also unsafe: a test that forgot to stub a client could reach a real
service with real credentials.

So the test process starts clean, the same as CI: every variable with a
production prefix is removed before any test module is imported. Tests that need
a setting set it themselves with ``monkeypatch.setenv``. Only this pytest
process is affected; the API and the Stripe self-tests that the pre-deploy runs
afterwards are separate processes and keep their real settings.
"""
from __future__ import annotations

import os

import pytest

# Prefixes of the variables Railway sets on drop-rate-api-live (names checked
# 2 Dec 2026), plus Railway's own. CI and GITHUB_ACTIONS are kept.
PRODUCTION_PREFIXES = ("TCG_", "DROP_RATE_", "BASE44_", "LOVABLE_", "MARKET_API_", "RAILWAY_")


def production_variable_names(environ=None) -> list[str]:
    environ = os.environ if environ is None else environ
    return sorted(name for name in environ if name.startswith(PRODUCTION_PREFIXES))


REMOVED_AT_START = production_variable_names()
for _name in REMOVED_AT_START:
    os.environ.pop(_name, None)


def pytest_terminal_summary(terminalreporter):
    # Printed even with -q, so Railway's pre-deploy log shows the suite ran clean.
    if REMOVED_AT_START:
        terminalreporter.write_line(
            f"tests ran without production settings: {len(REMOVED_AT_START)} removed from this process")


@pytest.fixture(autouse=True)
def no_production_settings(monkeypatch):
    """Also per test, in case something earlier in the run set one and kept it."""
    for name in production_variable_names():
        monkeypatch.delenv(name, raising=False)
