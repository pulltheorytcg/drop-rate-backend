"""eBay US look-ups get their turn (20 Dec 2026).

Production, 20 Dec 2026 02:45 UTC: 204 comic/manga editions had "no exact UK listing" and none had
ever been asked on eBay US. The pass ran the UK queue first; while more than 60 UK editions were due
the UK part used the whole per-pass bound (the US step got limit 0 and logged "NOTHING_DUE" with 159
waiting), and the 500-call day was spent by the UK part within twenty minutes of midnight. These
tests pin the fix: an edition the UK just found nothing for is asked on eBay US in the same pass, the
older US queue takes turns with the UK queue, and a provider refusal is remembered between passes.

All provider payloads are synthetic; no eBay, exchange-rate, database or other network call is made.
"""
import asyncio
import json
from datetime import timedelta
from uuid import UUID

import pytest

from app import book_asking as asking
from app import book_ebay_context as context
from app.ebay_call_ledger import LedgerRefused
from app.ebay_official_client import EbayApiError
from test_book_asking_us import (ACTOR, MISSING, NOW, SETTINGS, UK_FOUND, Db, Fx, Service, both, quote, row,  # noqa: F401
                                 us_detail, us_items, us_service)
from test_book_ebay_context_service import FakeClient, reserved


def cid(n):
    return str(UUID(int=0x607ab7c54e335bd08725000000000000 + n))


def waiting_row(days=3):
    return {"status": "NO_EXACT_LISTINGS", "marketplace": "EBAY_GB", "expires_at": NOW + timedelta(days=days)}


def run_at(uk, us, when=NOW, fx=None):
    fx = fx or Fx(quote("0.80"))
    report = asyncio.run(asking.auto_pass(object(), SETTINGS, ACTOR, service=uk, us_service=us, fx_provider=fx,
                                          clock=lambda: when))
    return report, fx


US_429 = {"status": "UNAVAILABLE", "reason": "PROVIDER_RATE_LIMIT", "currency": "USD"}


def test_a_long_uk_queue_no_longer_starves_the_us_look_up(both):
    """The production shape: more UK editions due than one pass may ask, and a US queue waiting."""
    new = [cid(i) for i in range(1, 81)]
    old = [cid(i) for i in range(101, 121)]
    db = both([row(c) for c in new + old], asking_rows={c: waiting_row() for c in old})
    uk = Service({c: MISSING for c in new})
    us = Service({c: us_items(1000, 1500, 2000) for c in new + old})
    report, fx = run_at(uk, us)
    # One bound for both markets, and both markets get look-ups in the same pass.
    assert len(uk.asked) + len(us.asked) == asking.AUTO_MAX_EDITIONS
    assert fx.asked == 1                                             # one rate per pass, not one per book
    # Turns: UK edition, its own US look-up straight after, then one from the older US queue.
    assert (uk.asked[:2], us.asked[:4]) == (new[:2], [new[0], old[0], new[1], old[1]])
    assert report["us"]["after_uk"] == len(uk.asked) and report["us"]["found"] == len(us.asked)
    assert report["us"]["due"] == len(old) and "reason" not in report["us"]
    assert all(db.table[c]["marketplace"] == "EBAY_US" for c in us.asked)
    assert all(db.table[c]["status"] == "AVAILABLE" for c in us.asked)


def test_uk_empty_then_us_found_in_the_same_pass_and_shown_as_a_plain_gbp_price(both):
    db = both([row(cid(1))])
    uk, us = Service({cid(1): MISSING}), Service({cid(1): us_items(1000, 1500, 2000)})
    report, _ = run_at(uk, us)
    assert report["not_found"] == 1 and report["us"]["after_uk"] == 1 and report["us"]["found"] == 1
    saved = db.table[cid(1)]
    assert (saved["status"], saved["marketplace"], saved["median"]) == ("AVAILABLE", "EBAY_US", 1200)
    # The screens read the same columns as for a UK price and name no market or date.
    from app.catalogue_display_prices import BOOK_ASKING_SQL
    assert "marketplace" not in BOOK_ASKING_SQL and "status='AVAILABLE'" in BOOK_ASKING_SQL


def test_us_with_fewer_than_three_sellers_is_both_markets_empty_and_not_asked_again(both):
    db = both([row(cid(1))], asking_rows={cid(1): waiting_row()})
    us = Service({cid(1): us_items(1000, 1500)})
    report, _ = run_at(Service({}), us)
    assert report["us"]["not_found"] == 1
    assert (db.table[cid(1)]["status"], db.table[cid(1)]["marketplace"]) == ("NO_EXACT_LISTINGS", "EBAY_US")
    again, _ = run_at(Service({}), us, NOW + timedelta(hours=1))
    assert us.asked == [cid(1)] and again["us"]["reason"] == "NOTHING_DUE"


def test_a_us_429_is_not_saved_as_no_listings_and_both_markets_wait(both):
    db = both([row(cid(1)), row(cid(2))])
    uk = Service({cid(1): MISSING, cid(2): MISSING})
    us = Service({cid(1): US_429, cid(2): us_items(1000, 1500, 2000)})
    report, _ = run_at(uk, us)
    assert report["stopped"] == "PROVIDER_RATE_LIMIT" and report["us"]["stopped"] == "PROVIDER_RATE_LIMIT"
    assert uk.asked == [cid(1)] and us.asked == [cid(1)]
    assert db.table[cid(1)]["marketplace"] == "EBAY_GB"             # still waiting for a US answer
    assert not any(w[0] == asking.SAVE_US_SQL for w in db.writes)
    # Ten minutes later neither market is asked; after the wait the book is asked again.
    later, _ = run_at(uk, us, NOW + timedelta(minutes=10))
    assert later["reason"] == "PROVIDER_BACKOFF" and later["provider"] == "PROVIDER_RATE_LIMIT"
    assert uk.asked == [cid(1)] and us.asked == [cid(1)]
    us.answers[cid(1)] = us_items(1000, 1500, 2000)
    # 20 Dec 2026: a 429 with no Retry-After waits for eBay's reset (08:00 UTC), not one hour.
    assert run_at(uk, us, NOW + timedelta(minutes=61))[0]["reason"] == "PROVIDER_BACKOFF"
    run_at(uk, us, NOW + timedelta(hours=14, minutes=1))
    assert us.asked[1:] == [cid(2), cid(1)]                         # B's own turn after its UK look-up, then A
    assert db.table[cid(1)]["marketplace"] == db.table[cid(2)]["marketplace"] == "EBAY_US"


def test_a_real_429_from_ebay_us_keeps_ebays_own_wait(both):
    both([row(cid(1))], asking_rows={cid(1): waiting_row()})
    client = FakeClient(error=EbayApiError("rate limited", status_code=429, retry_after_seconds=7200))
    clock = {"t": 1000.0}
    svc = context.BookListingContextService(client, ledger=reserved, currency="USD", country="US",
                                            distinct_sellers=True, monotonic=lambda: clock["t"],
                                            utcnow=lambda: NOW)
    report, _ = run_at(Service({}), svc)
    assert report["us"]["stopped"] == "PROVIDER_RATE_LIMIT"
    assert asking._backoff["until"] == NOW + timedelta(seconds=7200)
    assert run_at(Service({}), svc, NOW + timedelta(hours=1, minutes=30))[0]["reason"] == "PROVIDER_BACKOFF"


def test_no_ecb_rate_keeps_the_uk_going_and_asks_nothing_on_ebay_us(both):
    db = both([row(cid(1)), row(cid(2)), row(cid(3))], asking_rows={cid(3): waiting_row()})
    uk = Service({cid(1): MISSING, cid(2): UK_FOUND})
    us = Service({c: us_items(1000, 1500, 2000) for c in (cid(1), cid(2), cid(3))})
    report, fx = run_at(uk, us, fx=Fx(RuntimeError("ECB FX request failed")))
    assert uk.asked == [cid(1), cid(2)] and us.asked == [] and fx.asked == 1
    assert report["us"]["reason"] == "FX_RATE_UNAVAILABLE" and report["found"] == 1
    assert db.table[cid(1)]["marketplace"] == db.table[cid(3)]["marketplace"] == "EBAY_GB"


class RaceDb(Db):
    """The UK row changed between the look-up and the save (a UK price was found meanwhile)."""

    async def execute(self, sql, *r):
        if sql == asking.SAVE_US_SQL:
            self.writes.append((sql, r))
            return "UPDATE 0"
        return await super().execute(sql, *r)


def test_a_us_save_that_matches_no_waiting_row_overwrites_nothing_and_counts_nothing(both, monkeypatch):
    db = both([row(cid(1))])
    race = RaceDb(db.rows, asking_rows={cid(1): waiting_row()})
    monkeypatch.setattr(asking, "user_connection", race.connection)
    report, _ = run_at(Service({}), Service({cid(1): us_items(1000, 1500, 2000)}))
    assert report["us"]["found"] == 0 and report["us"]["not_saved"] == 1
    assert race.table[cid(1)]["marketplace"] == "EBAY_GB"


def test_a_retry_the_same_day_asks_nothing_again_and_writes_nothing(both):
    db = both([row(cid(1)), row(cid(2))], asking_rows={cid(2): waiting_row()})
    uk = Service({cid(1): MISSING})
    us = Service({cid(1): us_items(1000, 1500, 2000), cid(2): {"status": "UNAVAILABLE", "reason": "BUSY",
                                                              "currency": "USD"}})
    run_at(uk, us)
    writes = len(db.writes)
    again, _ = run_at(uk, us, NOW + timedelta(minutes=6))
    assert uk.asked == [cid(1)] and sorted(us.asked) == sorted([cid(1), cid(2)]) and len(db.writes) == writes
    assert again["reason"] == "NOTHING_DUE"


@pytest.mark.asyncio
async def test_another_volume_a_lot_a_signed_copy_or_another_isbn_is_never_counted_on_ebay_us():
    wrong = [us_detail(1, title="+Anima Volume 2 Paperback"),
             us_detail(2, title="+Anima Volume 1-3 Paperback Lot"),
             us_detail(3, title="+Anima Volume 1 Paperback Signed"),
             us_detail(4, product={"gtins": ["9781598163476"]})]
    svc, _, target = us_service(wrong + [us_detail(5), us_detail(6)])
    result = await svc.get(target)
    assert [i["price_minor"] for i in result["items"]] == [1500, 1600]     # only the two exact copies
    fx = {"rate": __import__("decimal").Decimal("0.8"), "source": "x", "effective_at": "", "retrieved_at": ""}
    row_ = asking.us_stored(result, target, fx, now=NOW)
    assert row_[2] == "NO_EXACT_LISTINGS" and row_[4:7] == (None, None, None)   # two sellers: no price


def test_the_older_us_queue_puts_books_in_stock_first(both):
    stocked = {**row(cid(2)), "in_stock": True}
    both([row(cid(1)), stocked], uk_switch=False, asking_rows={cid(1): waiting_row(), cid(2): waiting_row()})
    us = Service({cid(1): us_items(1000, 1500, 2000), cid(2): us_items(1000, 1500, 2000)})
    run_at(Service({}), us)
    assert us.asked == [cid(2), cid(1)]


def test_with_the_us_switch_off_nothing_is_asked_on_ebay_us(both):
    db = both([row(cid(1))], us_switch=False, asking_rows={})
    uk, us = Service({cid(1): MISSING}), Service({cid(1): us_items(1000, 1500, 2000)})
    report, fx = run_at(uk, us)
    assert us.asked == [] and fx.asked == 0 and "us" not in report and db.table[cid(1)]["marketplace"] == "EBAY_GB"


@pytest.mark.asyncio
async def test_the_book_lines_own_day_being_spent_reads_as_the_days_limit():
    async def spent():
        raise LedgerRefused("NEW_LINES_DAILY_CAP")
    svc = context.BookListingContextService(FakeClient(), ledger=spent)
    with pytest.raises(context.ContextUnavailable, match="DAILY_CALL_LIMIT"):
        await svc.reserve_call()


def test_the_reports_say_why_the_us_did_nothing(both):
    both([row(cid(1))])
    report, _ = run_at(Service({cid(1): UK_FOUND}), Service({}))
    assert report["us"]["reason"] == "NOTHING_DUE"
    assert json.dumps(report)                                         # the log line is plain JSON
