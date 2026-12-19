"""Sealed Cardmarket guides: daily refresh behind TCG_SEALED_PRICES_DAILY_ENABLED (19 Dec 2026).

Measured live on 19 Dec: the weekly run of Mon 14 Dec wrote 2,806 guides with a one-day expiry;
every screen shows a sealed guide only while unexpired, so none was shown from 15 Dec.
"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from app import catalogue_maintenance as jobs
from app import sealed_market as market
from app.fx import FxQuote
from app.settings import Settings

MONDAY_RUN = datetime(2026, 12, 14, 3, 22, tzinfo=timezone.utc)
REV = jobs.SEALED_MARKET_REVISION


def run(status="COMPLETE", started=MONDAY_RUN, **report):
    return {"status": status, "started_at": started, "report": {"importer_revision": REV, **report}}


def test_switch_is_off_by_default_and_fails_safe(monkeypatch):
    for name, value in {"TCG_DATABASE_URL": "postgresql://example", "TCG_AUTH_ISSUER": "https://example.test/auth/v1",
                        "TCG_AUTH_AUDIENCE": "authenticated", "TCG_SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TCG_SEALED_PRICES_DAILY_ENABLED", raising=False)
    assert Settings.from_env().sealed_prices_daily_enabled is False
    monkeypatch.setenv("TCG_SEALED_PRICES_DAILY_ENABLED", "true")
    assert Settings.from_env().sealed_prices_daily_enabled is True
    monkeypatch.setenv("TCG_SEALED_PRICES_DAILY_ENABLED", "maybe")
    assert Settings.from_env().sealed_prices_daily_enabled is False


def test_off_keeps_the_weekly_slot():
    saturday = datetime(2026, 12, 19, 17, tzinfo=timezone.utc)
    assert jobs.sealed_prices_due(run(), saturday) is False
    assert jobs.sealed_prices_due(run(), saturday, daily=False) is False
    next_monday = datetime(2026, 12, 21, 3, 5, tzinfo=timezone.utc)
    assert jobs.sealed_prices_due(run(), next_monday) is True


def test_daily_runs_once_per_0300_uk_slot():
    assert jobs.sealed_prices_due(None, MONDAY_RUN, daily=True) is True
    # Same day after a completed run: not again (duplicate tick).
    assert jobs.sealed_prices_due(run(), MONDAY_RUN + timedelta(hours=12), daily=True) is False
    assert jobs.sealed_prices_due(run(), datetime(2026, 12, 15, 2, 59, tzinfo=timezone.utc), daily=True) is False
    # Next 03:00 UK slot: due.
    assert jobs.sealed_prices_due(run(), datetime(2026, 12, 15, 3, 1, tzinfo=timezone.utc), daily=True) is True


def test_daily_failed_run_backs_off_an_hour_and_old_revision_runs_now():
    failed = run("INCOMPLETE", provider_failures=2)
    assert jobs.sealed_prices_due(failed, MONDAY_RUN + timedelta(minutes=30), daily=True) is False
    assert jobs.sealed_prices_due(failed, MONDAY_RUN + timedelta(minutes=61), daily=True) is True
    old = {"status": "COMPLETE", "started_at": MONDAY_RUN, "report": {"importer_revision": REV - 1}}
    assert jobs.sealed_prices_due(old, MONDAY_RUN + timedelta(minutes=5), daily=True) is True


NOW = datetime(2026, 12, 19, 3, 30, tzinfo=timezone.utc)
REFERENCE = {"product_type": "BOOSTER_BOX", "evidence": {"cardmarket_product_id": "12"}}
CATEGORY = {6: "Pokémon Display", 18: "One Piece Booster Boxes", 13: "Dragon Ball Super Booster Boxes"}


class FX:
    def __init__(self, **kwargs):
        pass

    async def quote(self, **kwargs):
        return FxQuote("EUR", "GBP", Decimal(".8"), NOW, NOW, "ECB_EURO_REFERENCE_RATES")


async def refresh(monkeypatch, *, daily, prices=None, fail_games=(), bad_rows=False):
    writes, receipts = [], []
    prices = {"12": {"idProduct": 12, "idCategory": 53, "trend": 100}} if prices is None else prices

    class Connection:
        async def fetch(self, sql, system):
            rows = [dict(REFERENCE, provider="CardTrader", system_code=system, language="Unknown",
                         provider_id="a", name="Box", set_id="S")]
            if bad_rows:
                rows.append(dict(rows[0], provider_id="b", evidence="{not json"))
                rows.append(dict(rows[0], provider_id="c", evidence={"cardmarket_product_id": "999"}))
            return rows

        async def executemany(self, sql, values):
            if sql == market.WRITE_SQL:
                writes.extend(values)

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    async def download(client, path, **kwargs):
        if any(path.endswith(f"_{game}.json") for game in fail_games):
            raise httpx.ReadTimeout("fixture outage")
        game = int(path.rsplit("_", 1)[1].split(".")[0])
        product = {"idProduct": 12, "idCategory": 53, "categoryName": CATEGORY[game]}
        return ({"12": product} if kwargs["rows_key"] == "products" else prices), NOW - timedelta(hours=2)

    async def receipt(*args):
        receipts.append(args)
        return "run"

    monkeypatch.setattr(market, "user_connection", connection)
    monkeypatch.setattr(market, "download", download)
    monkeypatch.setattr(market, "EcbHistoricalFxProvider", FX)
    monkeypatch.setattr(jobs, "receipt", receipt)
    report = await (market.refresh_sealed_prices(None, "actor", daily=True) if daily
                    else market.refresh_sealed_prices(None, "actor"))
    return report, writes, receipts


def life(write):
    return write[9] - write[8]  # expires_at - checked_at


@pytest.mark.asyncio
async def test_weekly_default_writes_exactly_as_before(monkeypatch):
    report, writes, receipts = await refresh(monkeypatch, daily=False)
    assert report["schedule"] == "WEEKLY" and report["priced"] == 4 and receipts[-1][3] == "COMPLETE"
    assert {life(w) for w in writes} == {timedelta(days=1)}


@pytest.mark.asyncio
async def test_daily_guide_outlives_a_late_or_missed_run(monkeypatch):
    report, writes, receipts = await refresh(monkeypatch, daily=True)
    assert report["schedule"] == "DAILY" and receipts[-1][3] == "COMPLETE"
    assert {life(w) for w in writes} == {timedelta(days=2)}
    # The price date stays the file's own date, never the run time.
    assert {w[7] for w in writes} == {NOW - timedelta(hours=2)}
    # Run again the same day (retry): the same rows are offered again; the upsert keeps one row each.
    again, writes_again, _ = await refresh(monkeypatch, daily=True)
    assert [w[:4] for w in writes_again] == [w[:4] for w in writes] and again["priced"] == report["priced"]


@pytest.mark.asyncio
async def test_daily_provider_failure_writes_nothing_and_reports_incomplete(monkeypatch):
    report, writes, receipts = await refresh(monkeypatch, daily=True, fail_games=(6, 18, 13))
    assert not writes and report["provider_failures"] == 4 and receipts[-1][3] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_daily_partial_failure_keeps_the_games_that_answered(monkeypatch):
    report, writes, receipts = await refresh(monkeypatch, daily=True, fail_games=(13,))
    assert {w[1] for w in writes} == {"POKEMON_TCG", "ONE_PIECE_CARD_GAME"}
    assert report["provider_failures"] == 2 and receipts[-1][3] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_daily_invalid_rows_and_prices_are_left_unpriced_never_overwritten(monkeypatch):
    # Unreadable mapping and an ID the file does not carry: skipped, nothing written for them.
    report, writes, _ = await refresh(monkeypatch, daily=True, bad_rows=True)
    assert {w[3] for w in writes} == {"a"} and report["unmatched"] == 8
    # A file with no usable trend: no write at all, so yesterday's guide is not replaced by a blank.
    for bad in (0, "NaN", None, -5):
        report, writes, _ = await refresh(
            monkeypatch, daily=True, prices={"12": {"idProduct": 12, "idCategory": 53, "trend": bad}})
        assert not writes and report["priced"] == 0
