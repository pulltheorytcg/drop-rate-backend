"""eBay US step for comic and manga asking prices (owner decision 19 Dec 2026).

All provider payloads are synthetic; no eBay, exchange-rate, database or other network call is made.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import book_asking as asking
from app import book_ebay_context as context
from app.fx import ECB_SOURCE, FxQuote
from test_book_ebay_context_matching import canonical_row
from test_book_ebay_context_service import FakeClient, ROW, detail, reserved

NOW = datetime(2026, 12, 19, 18, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]
ACTOR = "00000000-0000-4000-8000-000000000003"
SETTINGS = SimpleNamespace(ebay_client_id="id", ebay_client_secret="secret", ebay_marketplace_id="EBAY_GB")
A, B, C, D = (f"607ab7c5-4e33-5bd0-8725-640ccb506c9{i}" for i in range(4))
MISSING = {"status": "UNAVAILABLE", "reason": "NO_EXACT_ACTIVE_LISTINGS", "currency": "GBP"}
US_MISSING = {**MISSING, "currency": "USD"}


def us_items(*cents):
    return {"status": "AVAILABLE", "currency": "USD", "items": [
        {"price_minor": c, "seller_ref": f"seller{i}", "url": f"https://www.ebay.com/itm/{i}", "title": "x"}
        for i, c in enumerate(cents)]}


# --- the look-up itself, on the US market ---------------------------------------------------------

def us_detail(number=1, seller=None, **updates):
    row = detail(number)
    row.update(itemLocation={"country": "US"}, price={"currency": "USD", "value": str(10 + number)},
               itemWebUrl=f"https://www.ebay.com/itm/12345678901{number}",
               shippingOptions=[{"shippingCost": {"currency": "USD", "value": "25.00"}}],
               seller={"username": seller or f"shop{number}"})
    row.update(updates)
    return row


def us_service(details):
    client = FakeClient(details=details)
    svc = context.BookListingContextService(client, utcnow=lambda: datetime(2026, 10, 27, 21, tzinfo=timezone.utc),
                                            ledger=reserved, currency="USD", country="US", distinct_sellers=True)
    return svc, client, context.edition_target(ROW)


@pytest.mark.asyncio
async def test_the_us_look_up_searches_us_items_and_keeps_usd_item_prices_without_postage():
    svc, client, target = us_service([us_detail(i) for i in range(1, 4)])
    result = await svc.get(target)
    assert client.calls[0][1]["item_location_country"] == "US"
    assert result["status"] == "AVAILABLE" and result["currency"] == "USD"
    assert [i["price_minor"] for i in result["items"]] == [1100, 1200, 1300]      # $25 postage is not added
    assert len({i["seller_ref"] for i in result["items"]}) == 3
    assert "shop1" not in json.dumps(result)                                       # no seller name is kept


@pytest.mark.asyncio
async def test_a_uk_item_a_gbp_price_or_another_edition_is_rejected_on_the_us_market():
    wrong = [us_detail(1, itemLocation={"country": "GB"}),
             us_detail(2, price={"currency": "GBP", "value": "12.00"}),
             us_detail(3, product={"gtins": ["9781598163476"]}),                     # another edition's ISBN
             us_detail(4, title="+Anima Volume 2 Paperback")]                        # another volume
    svc, _, target = us_service(wrong)
    result = await svc.get(target, diagnostics=True)
    assert result["status"] == "UNAVAILABLE" and result["items"] == []
    reasons = [c["reason"] for c in result["diagnostics"]["candidates"]]
    assert reasons[:2] == ["MARKET_LISTING_REQUIRED", "INVALID_MARKET_PRICE"] and "MATCHED" not in reasons


@pytest.mark.asyncio
async def test_two_listings_from_one_seller_count_once_and_a_nameless_seller_not_at_all():
    svc, _, target = us_service([us_detail(1, seller="Same"), us_detail(2, seller="same "),
                                 {**us_detail(3), "seller": {}}, us_detail(4)])
    result = await svc.get(target)
    assert [i["price_minor"] for i in result["items"]] == [1100, 1400]


@pytest.mark.asyncio
async def test_the_uk_look_up_is_unchanged_by_the_market_setting():
    client = FakeClient()
    svc = context.BookListingContextService(client, utcnow=lambda: datetime(2026, 10, 27, 21, tzinfo=timezone.utc),
                                            ledger=reserved)
    result = await svc.get(context.edition_target(ROW))
    assert client.calls[0][1]["item_location_country"] == "GB" and result["currency"] == "GBP"
    assert result["item_count"] == 3 and all("seller_ref" not in i for i in result["items"])
    assert context._MARKET.get() == ("GBP", "GB")                                   # nothing leaks out of a look-up
    us, _, target = us_service([detail(1)])                                         # a UK listing on the US service
    assert (await us.get(target))["status"] == "UNAVAILABLE"


# --- conversion ------------------------------------------------------------------------------------

def quote(rate="0.80", *, at=None, source=ECB_SOURCE, base="USD"):
    at = at or NOW - timedelta(days=1)
    return FxQuote(base_currency=base, quote_currency="GBP", rate=Decimal(rate), effective_at=at,
                   retrieved_at=NOW, source=source)


class Fx:
    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    async def quote(self, **_kw):
        self.asked += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def rate(answer):
    return asyncio.run(asking.usd_rate(Fx(answer), now=NOW))


def test_only_a_fresh_plausible_ecb_rate_is_used():
    assert rate(quote())["rate"] == Decimal("0.80")
    for bad in (quote("0"), quote("12"), quote(at=NOW - timedelta(days=8)), quote(at=NOW + timedelta(hours=1)),
                quote(source="SOMEWHERE"), quote(base="EUR"), RuntimeError("ECB FX request failed")):
        if isinstance(bad, FxQuote) and bad.rate <= 0:
            bad = RuntimeError("invalid")
        assert rate(bad) is None


def test_a_us_price_needs_three_sellers_and_is_the_converted_middle_with_its_proof():
    target = asking.plan([{**canonical_row(catalogue_id=A), "in_stock": False, "asking_expires_at": None}],
                         now=NOW)["queue"][0]["target"]
    fx = rate(quote("0.80"))
    row = asking.us_stored(us_items(1999, 1000, 1500), target, fx, now=NOW)
    assert row[:7] == (A, target.isbn, "AVAILABLE", 3, 800, 1200, 1599)              # 19.99 * 0.8 = 15.992 -> 1599
    assert row[9] == NOW + timedelta(days=asking.FOUND_DAYS) and row[10] == 1500
    proof = json.loads(row[11])
    assert proof["rate"] == "0.80" and proof["source"] == ECB_SOURCE and proof["figure"] == "ITEM_PRICE_ONLY"
    listing = json.loads(row[7])[0]
    assert listing["source_price_minor"] == 1999 and listing["source_currency"] == "USD" and listing["price_minor"] == 1599
    # Two sellers, or none: saved as nothing found, never as a thinner price.
    for thin in (us_items(1000, 1500), US_MISSING):
        nothing = asking.us_stored(thin, target, fx, now=NOW)
        assert nothing[2:7] == ("NO_EXACT_LISTINGS", 0, None, None, None) and nothing[10:] == (None, None)
    # A GBP answer, a repeated seller, a bad price or provider trouble concludes nothing.
    repeated = us_items(1000, 1500, 1700); repeated["items"][2]["seller_ref"] = "seller0"
    for bad in ({**us_items(1000, 1500, 1700), "currency": "GBP"}, repeated, us_items(1000, 0, 1700),
                us_items(1000, True, 1700), {"status": "UNAVAILABLE", "reason": "DAILY_CALL_LIMIT", "currency": "USD"}):
        assert asking.us_stored(bad, target, fx, now=NOW) is None


# --- the pass: UK first, then US -------------------------------------------------------------------

def row(cid, *, expires=None, **updates):
    return {**canonical_row(catalogue_id=cid, **updates), "in_stock": False, "asking_expires_at": expires}


class Db:
    """Stand-in table: editions plus the asking rows, with the migration applied or not."""

    def __init__(self, rows, *, migrated=True, used=0, asking_rows=None):
        self.rows, self.migrated, self.used = rows, migrated, used
        self.table = dict(asking_rows or {})          # catalogue_id -> {"status","marketplace","expires_at",...}
        self.writes = []

    @asynccontextmanager
    async def connection(self, _pool, _actor, _request_id, **_kw):
        yield self

    async def fetch(self, sql, *args):
        if sql == asking.US_QUEUE_SQL:
            return [{"catalogue_id": c} for c, r in self.table.items()
                    if r["status"] == "NO_EXACT_LISTINGS" and r["marketplace"] == "EBAY_GB" and r["expires_at"] > args[0]]
        assert sql == asking.EDITIONS_SQL
        return [{**r, "asking_expires_at": self.table.get(r["catalogue_id"], {}).get("expires_at")} for r in self.rows]

    async def fetchval(self, sql, *_a):
        return self.migrated if sql == asking.US_READY_SQL else self.used

    async def execute(self, sql, *r):
        self.writes.append((sql, r))
        if sql == asking.SAVE_US_SQL:
            current = self.table.get(r[0])
            if current and current["status"] == "NO_EXACT_LISTINGS" and current["marketplace"] == "EBAY_GB":
                self.table[r[0]] = {"status": r[2], "marketplace": "EBAY_US", "median": r[5], "expires_at": r[9],
                                    "source_median": r[10], "fx": r[11]}
        else:
            assert sql == (asking.SAVE_UK_OVER_US_SQL if self.migrated else asking.SAVE_SQL)
            self.table[r[0]] = {"status": r[2], "marketplace": "EBAY_GB", "median": r[5], "expires_at": r[9]}


class Service:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    async def get(self, target):
        self.asked.append(target.catalogue_id)
        answer = self.answers[target.catalogue_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def fake_quota(_settings, now):
    """eBay's allowance, plenty left (20 Dec 2026: every pass reads it before any call). Synthetic."""
    from app.ebay_window import next_fallback_reset
    return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
        {"name": "buy.browse", "rates": [{"limit": 5000, "remaining": 5000, "count": 0, "timeWindow": 86400,
                                          "reset": next_fallback_reset(now).isoformat()}]}]}]}


@pytest.fixture
def both(monkeypatch):
    def start(rows, *, uk_switch=True, us_switch=True, **kw):
        db = Db(rows, **kw)
        monkeypatch.setattr(asking, "user_connection", db.connection)
        monkeypatch.setattr(asking, "require_platform_admin", AsyncMock())
        monkeypatch.setattr(asking, "operator_bulk_hold_requested", lambda: False)
        monkeypatch.setattr(asking, "read_quota", fake_quota)
        monkeypatch.setenv(asking.AUTO_FLAG, "true" if uk_switch else "false")
        monkeypatch.setenv(asking.US_FLAG, "true" if us_switch else "false")
        asking._auto_unconcluded.clear(); asking._us_unconcluded.clear(); asking._backoff.update(until=None, reason=None)
        return db
    yield start
    asking._auto_unconcluded.clear(); asking._us_unconcluded.clear()


def run(uk, us, fx=None):
    fx = fx or Fx(quote("0.80"))
    return asyncio.run(asking.auto_pass(object(), SETTINGS, ACTOR, service=uk, us_service=us, fx_provider=fx,
                                        clock=lambda: NOW)), fx


UK_FOUND = {"status": "AVAILABLE", "currency": "GBP", "items": [{"price_minor": 900}]}


def test_a_uk_price_means_the_us_is_never_asked(both):
    db = both([row(A)])
    uk, us = Service({A: UK_FOUND}), Service({})
    report, fx = run(uk, us)
    assert uk.asked == [A] and us.asked == [] and fx.asked == 0
    assert db.table[A]["marketplace"] == "EBAY_GB" and db.table[A]["median"] == 900
    assert report["us"]["reason"] == "NOTHING_DUE"


def test_uk_empty_then_us_found_saves_the_converted_figure_with_its_origin(both):
    db = both([row(A)])
    uk, us = Service({A: MISSING}), Service({A: us_items(1000, 1500, 2000)})
    report, _ = run(uk, us)
    assert uk.asked == [A] and us.asked == [A]
    saved = db.table[A]
    assert (saved["status"], saved["marketplace"], saved["median"], saved["source_median"]) == ("AVAILABLE", "EBAY_US", 1200, 1500)
    assert json.loads(saved["fx"])["rate"] == "0.80"
    assert report["found"] == 0 and report["us"]["found"] == 1 and report["us"]["fx_rate"] == "0.80"


def test_both_empty_is_saved_once_and_a_re_run_asks_nobody_again(both):
    db = both([row(A)])
    uk, us = Service({A: MISSING}), Service({A: us_items(1000, 1500)})          # two sellers are not enough
    run(uk, us)
    assert db.table[A]["status"] == "NO_EXACT_LISTINGS" and db.table[A]["marketplace"] == "EBAY_US"
    writes = len(db.writes)
    report, fx = run(uk, us)
    assert uk.asked == [A] and us.asked == [A] and len(db.writes) == writes and fx.asked == 0
    assert report["reason"] == "NOTHING_DUE" and report["us"]["reason"] == "NOTHING_DUE"


def test_a_found_us_price_is_not_asked_for_again_until_it_lapses(both):
    db = both([row(A)])
    uk, us = Service({A: MISSING}), Service({A: us_items(1000, 1500, 2000)})
    run(uk, us); run(uk, us)
    assert uk.asked == [A] and us.asked == [A] and len(db.writes) == 2


def test_no_exchange_rate_means_no_us_call_and_no_price(both):
    for answer in (RuntimeError("ECB FX request failed"), quote(at=NOW - timedelta(days=9)), quote("9")):
        db = both([row(A)])
        uk, us = Service({A: MISSING}), Service({A: us_items(1000, 1500, 2000)})
        report, _ = run(uk, us, Fx(answer))
        assert us.asked == [] and report["us"]["reason"] == "FX_RATE_UNAVAILABLE"
        assert db.table[A] == {"status": "NO_EXACT_LISTINGS", "marketplace": "EBAY_GB", "median": None,
                               "expires_at": NOW + timedelta(days=asking.NOT_FOUND_DAYS)}


def test_the_day_running_out_mid_pass_stops_and_keeps_what_was_saved(both):
    db = both([row(A), row(B), row(C)])
    uk = Service({A: MISSING, B: MISSING, C: MISSING})
    us = Service({A: us_items(1000, 1500, 2000), B: {"status": "UNAVAILABLE", "reason": "DAILY_CALL_LIMIT", "currency": "USD"},
                  C: us_items(1000, 1500, 2000)})
    report, _ = run(uk, us)
    assert us.asked == [A, B] and report["us"]["stopped"] == "DAILY_CALL_LIMIT" and report["us"]["found"] == 1
    # Each edition is asked on eBay US right after its UK look-up, so the stop leaves C for the next day.
    assert uk.asked == [A, B] and report["stopped"] == "DAILY_CALL_LIMIT"
    assert db.table[A]["marketplace"] == "EBAY_US" and db.table[B]["marketplace"] == "EBAY_GB" and C not in db.table
    # The UK part stopping on the day's calls stops the pass for both markets.
    db = both([row(A)], asking_rows={B: {"status": "NO_EXACT_LISTINGS", "marketplace": "EBAY_GB", "expires_at": NOW + timedelta(days=3)}})
    us = Service({})
    report, _ = run(Service({A: {"status": "UNAVAILABLE", "reason": "DAILY_CALL_LIMIT"}}), us)
    assert report["stopped"] == "DAILY_CALL_LIMIT" and us.asked == [] and report["us"]["looked_up"] == 0


def test_no_calls_left_today_asks_nothing_on_either_market(both):
    both([row(A)], used=asking.NEW_LINE_DAILY_CAP,
         asking_rows={A: {"status": "NO_EXACT_LISTINGS", "marketplace": "EBAY_GB", "expires_at": NOW + timedelta(days=3)}})
    uk, us = Service({}), Service({})
    report, fx = run(uk, us)
    assert uk.asked == [] and us.asked == [] and fx.asked == 0


def test_a_us_provider_error_never_raises_and_keeps_the_uk_results(both):
    db = both([row(A), row(B)])
    uk = Service({A: UK_FOUND, B: MISSING})
    report, _ = run(uk, Service({B: RuntimeError("eBay US is down")}))
    assert report["found"] == 1 and report["us"]["reason"] == "RuntimeError"
    assert db.table[A]["median"] == 900 and db.table[B]["marketplace"] == "EBAY_GB"
    # An answer that concludes nothing (bad data) is not saved and not asked again today.
    db = both([row(A)])
    us = Service({A: {"status": "UNAVAILABLE", "reason": "PROVIDER_DATA_INVALID", "currency": "USD"}})
    uk = Service({A: MISSING})
    run(uk, us); report, _ = run(uk, us)
    assert us.asked == [A] and db.table[A]["marketplace"] == "EBAY_GB" and report["us"]["reason"] == "NOTHING_DUE"


def test_a_hidden_book_a_changed_edition_or_a_book_with_no_isbn_is_never_asked_about(both):
    waiting = {"status": "NO_EXACT_LISTINGS", "marketplace": "EBAY_GB", "expires_at": NOW + timedelta(days=3)}
    both([row(A, profile_status="HIDDEN_OUT_OF_SCOPE"), row(B, barcode_gtin=None),
          row(C, identity_status="NEEDS_REVIEW")],
         asking_rows={A: dict(waiting), B: dict(waiting), C: dict(waiting), D: dict(waiting)})
    uk, us = Service({}), Service({})
    report, fx = run(uk, us)
    assert uk.asked == [] and us.asked == [] and fx.asked == 0 and report["us"]["due"] == 0


def test_the_us_switch_is_separate_and_off_by_default(both, monkeypatch):
    waiting = {"status": "NO_EXACT_LISTINGS", "marketplace": "EBAY_GB", "expires_at": NOW + timedelta(days=3)}
    db = both([row(A)], us_switch=False)
    uk, us = Service({A: MISSING}), Service({A: us_items(1000, 1500, 2000)})
    report, _ = run(uk, us)
    assert us.asked == [] and "us" not in report and db.table[A]["marketplace"] == "EBAY_GB"
    # US on, UK automatic off: only what an earlier UK look-up left empty is asked, on the US alone.
    db = both([row(A), row(B)], uk_switch=False, asking_rows={A: dict(waiting)})
    uk, us = Service({}), Service({A: us_items(1000, 1500, 2000)})
    report, _ = run(uk, us)
    assert uk.asked == [] and us.asked == [A] and db.table[A]["marketplace"] == "EBAY_US" and B not in db.table
    monkeypatch.delenv(asking.US_FLAG); monkeypatch.delenv(asking.AUTO_FLAG)
    assert asking.us_enabled() is False and asyncio.run(asking.auto_pass(object(), SETTINGS, ACTOR)) is None


def test_without_the_migration_the_us_step_asks_nothing_and_the_uk_save_is_the_old_one(both):
    db = both([row(A)], migrated=False)
    uk, us = Service({A: MISSING}), Service({A: us_items(1000, 1500, 2000)})
    report, fx = run(uk, us)
    assert report["us"]["reason"] == "MIGRATION_MISSING" and us.asked == [] and fx.asked == 0
    assert [w[0] for w in db.writes] == [asking.SAVE_SQL]


def test_a_later_uk_price_clears_the_us_origin_and_a_us_result_never_overwrites_a_uk_price(both):
    db = both([row(A)], asking_rows={A: {"status": "AVAILABLE", "marketplace": "EBAY_US", "median": 1200,
                                         "expires_at": NOW - timedelta(days=1)}})
    run(Service({A: UK_FOUND}), Service({}))
    assert db.writes[0][0] == asking.SAVE_UK_OVER_US_SQL and db.table[A]["marketplace"] == "EBAY_GB"
    assert "marketplace='EBAY_GB',source_currency='GBP',source_median_minor=null,fx=null" in asking.SAVE_UK_OVER_US_SQL
    assert "status='NO_EXACT_LISTINGS' and marketplace='EBAY_GB'" in asking.SAVE_US_SQL.split("where")[1]


def test_the_founder_measuring_run_is_confirmed_bounded_and_founder_only():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        asking.UsRunRequest(confirm="RUN_BOOK_ASKING")
    with pytest.raises(ValidationError):
        asking.UsRunRequest(confirm="RUN_BOOK_ASKING_US", limit=51)
    assert asking.UsRunRequest(confirm="RUN_BOOK_ASKING_US").limit == 30
    assert "/api/v1/founder/book-asking/us-run" in {r.path for r in asking.router.routes}
    assert asking.US_MIN_SELLERS == 3
    us = asking._service(SETTINGS, ACTOR, object(), us=True)
    assert (us.currency, us.country, us.distinct_sellers, us.client.marketplace_id) == ("USD", "US", True, "EBAY_US")
    uk = asking._service(SETTINGS, ACTOR, object())
    assert (uk.currency, uk.country, uk.distinct_sellers, uk.client.marketplace_id) == ("GBP", "GB", False, "EBAY_GB")


def test_the_migration_keeps_the_origin_and_adds_no_rows():
    sql = (ROOT / "database/migrations/20261219170000_book_asking_us_market.sql").read_text(encoding="utf-8")
    body = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    assert body.strip().startswith("begin;") and body.strip().endswith("commit;")
    for rule in ("marketplace in ('EBAY_GB', 'EBAY_US')", "item_count >= 3", "fx ? 'rate'",
                 "(marketplace = 'EBAY_US') = (source_currency = 'USD')"):
        assert rule in body
    for word in ("insert into", "delete from", "update tcg", "drop table", "disable row level"):
        assert word not in body.lower()
    # Asking prices from either market are never written to the sold snapshots.
    source = (ROOT / "backend/app/book_asking.py").read_text(encoding="utf-8")
    assert "catalogue_market_snapshots" not in source and "market_observations" not in source
