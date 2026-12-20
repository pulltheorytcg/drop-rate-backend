"""20 Dec 2026: the book asking job plans by eBay's own window, cards first, paced, and keeps a 429's
wait across a restart (the football sweep's rule, shared through ``ebay_window``).

Production, 19-20 Dec 2026: eBay's Browse allowance is 5,000 calls a window that resets at 08:00 UTC;
our ledger's day starts at 00:00 UTC. The book job spent its 500 at 18:54 UTC and again at 00:06 UTC,
1,000 calls in one eBay window, and the card asking collector stopped on BROWSE_QUOTA_HEADROOM from
00:15. All payloads are synthetic; no eBay, database or other network call is made.
"""
import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app import book_asking as asking
from app import book_ebay_context as context
from app import ebay_window
from app import football_listing_sweep as sweep
from app.ebay_call_ledger import LedgerRefused
from app.ebay_official_client import EbayApiError
from test_book_asking_us import ACTOR, MISSING, SETTINGS, Fx, quote, row
from test_book_ebay_context_service import FakeClient

RESET = datetime(2026, 12, 20, 8, tzinfo=timezone.utc)          # eBay's reset seen on 20 Dec
WINDOW_START = RESET - timedelta(days=1)
FOUND = {"status": "AVAILABLE", "currency": "GBP", "items": [{"price_minor": 900}]}


def cid(n):
    return str(UUID(int=0x607ab7c54e335bd08725000000000000 + n))


def quota(remaining=5000, *, limit=5000, reset=RESET):
    async def reader(_settings, _now):
        reader.reads += 1
        if isinstance(remaining, Exception):
            raise remaining
        return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
            {"name": "buy.browse", "rates": [{"limit": limit, "remaining": remaining, "count": limit - remaining,
                                              "timeWindow": 86400, "reset": reset.isoformat()}]}]}]}
    reader.reads = 0
    return reader


class Db:
    """Editions, the asking rows, the shared ledger (one row per call) and this job's receipts."""

    def __init__(self, rows, *, ledger=(), used_today=0, migrated=True, waiting=()):
        self.rows, self.migrated, self.used_today = rows, migrated, used_today
        self.ledger = list(ledger)                    # (started_at, requests) of BOOK_ASKING_PRICE_V1
        self.receipts = []                            # back-off receipts: {"started_at", "status", "report"}
        self.opened = {}
        self.table = {c: {"status": "NO_EXACT_LISTINGS", "marketplace": "EBAY_GB",
                          "expires_at": RESET + timedelta(days=3)} for c in waiting}
        self.window_starts = []
        self.now = None

    @asynccontextmanager
    async def connection(self, _pool, _actor, _request_id, **_kw):
        yield self

    async def charge(self):
        """The shared ledger: a call is one row, committed before the request."""
        self.ledger.append((self.now, 1))

    async def fetch(self, sql, *args):
        if sql == asking.US_QUEUE_SQL:
            return [{"catalogue_id": c} for c, r in self.table.items()
                    if r["status"] == "NO_EXACT_LISTINGS" and r["marketplace"] == "EBAY_GB" and r["expires_at"] > args[0]]
        assert sql == asking.EDITIONS_SQL
        return [{**r, "asking_expires_at": self.table.get(r["catalogue_id"], {}).get("expires_at")} for r in self.rows]

    async def fetchval(self, sql, *args):
        if sql == asking.US_READY_SQL:
            return self.migrated
        if sql == asking.NEW_LINES_USED_TODAY_SQL:
            return self.used_today
        if sql == asking.WINDOW_USED_SQL:
            assert args[1] == ["BOOK_ASKING_PRICE_V1"]
            self.window_starts.append(args[0])
            return sum(n for at, n in self.ledger if at >= args[0])
        if sql == asking.COOL_DOWN_SQL:
            assert args[0] == "BOOK_ASKING_PRICE_V1"
            found = [r for r in self.receipts if r["started_at"] >= args[1] and "resume_after" in r["report"]]
            if not found:
                return None
            return json.dumps(max(found, key=lambda r: r["report"]["resume_after"])["report"])  # jsonb as text
        raise AssertionError(sql)

    async def execute(self, sql, *r):
        if sql == asking.RECEIPT_OPEN_SQL:
            assert json.loads(r[2])["job"] == "BOOK_ASKING_PRICE_V1"
            self.opened[r[0]] = {"actor": r[1]}
            return "INSERT 0 1"
        if sql == asking.RECEIPT_STOP_SQL:
            assert r[0] in self.opened
            self.receipts.append({"started_at": self.now, "status": "STOPPED", "report": json.loads(r[1])})
            return "UPDATE 1"
        if sql == asking.SAVE_US_SQL:
            self.table[r[0]] = {"status": r[2], "marketplace": "EBAY_US", "expires_at": r[9]}
            return "UPDATE 1"
        assert sql in (asking.SAVE_SQL, asking.SAVE_UK_OVER_US_SQL)
        self.table[r[0]] = {"status": r[2], "marketplace": "EBAY_GB", "expires_at": r[9]}
        return "INSERT 0 1"


class Costly:
    """A look-up service that charges ``cost`` calls through its ledger, as the real one does."""

    def __init__(self, db, answers, cost=4):
        self.db, self.answers, self.cost, self.asked = db, answers, cost, []
        self.ledger = db.charge

    async def get(self, target):
        self.asked.append(target.catalogue_id)
        for _ in range(self.cost):
            try:
                await self.ledger()
            except LedgerRefused as exc:
                return {"status": "UNAVAILABLE", "reason": exc.code}
        return self.answers[target.catalogue_id]


@pytest.fixture
def books(monkeypatch):
    def start(rows, *, uk=True, us=False, **kw):
        db = Db(rows, **kw)
        monkeypatch.setattr(asking, "user_connection", db.connection)
        monkeypatch.setattr(asking, "require_platform_admin", AsyncMock())
        monkeypatch.setattr(asking, "operator_bulk_hold_requested", lambda: False)
        monkeypatch.setattr(asking, "read_quota", lambda *_: (_ for _ in ()).throw(AssertionError("eBay asked")))
        monkeypatch.setenv(asking.AUTO_FLAG, "true" if uk else "false")
        monkeypatch.setenv(asking.US_FLAG, "true" if us else "false")
        asking._auto_unconcluded.clear(); asking._us_unconcluded.clear()
        asking._backoff.update(until=None, reason=None); asking._in_flight["on"] = False
        return db
    yield start
    asking._auto_unconcluded.clear(); asking._us_unconcluded.clear()
    asking._backoff.update(until=None, reason=None); asking._in_flight["on"] = False


def auto(db, service, when, reader, us_service=None):
    db.now = when
    return asyncio.run(asking.auto_pass(object(), SETTINGS, ACTOR, service=service, us_service=us_service,
                                        fx_provider=Fx(quote("0.80")), clock=lambda: when, quota_reader=reader))


def restart():
    """A redeploy or crash: everything kept in this process is gone."""
    asking._backoff.update(until=None, reason=None)
    asking._auto_unconcluded.clear(); asking._us_unconcluded.clear()
    asking._in_flight["on"] = False


# --- 1. the share is counted inside eBay's window, not the UTC day ---------------------------------------

def test_replay_of_20_december_the_share_spent_before_utc_midnight_is_still_spent(books):
    # 500 calls at 18:54 UTC on 19 Dec; at 00:06 UTC the ledger's UTC day says 0 used, eBay's window
    # (08:00 to 08:00) still holds all 500.
    db = books([row(cid(i)) for i in range(1, 4)], ledger=[(datetime(2026, 12, 19, 18, 54, tzinfo=timezone.utc), 500)])
    service = Costly(db, {cid(i): FOUND for i in range(1, 4)})
    report = auto(db, service, datetime(2026, 12, 20, 0, 6, tzinfo=timezone.utc), quota(3000))
    assert report["reason"] == "DAILY_CALL_LIMIT" and service.asked == []
    assert db.window_starts == [WINDOW_START] and report["ebay_window"]["used_in_window"] == 500
    assert len(db.ledger) == 1                                        # no call charged


def test_after_ebays_reset_the_share_is_there_again(books):
    db = books([row(cid(1))], ledger=[(datetime(2026, 12, 19, 18, 54, tzinfo=timezone.utc), 500)])
    service = Costly(db, {cid(1): FOUND})
    after = RESET + timedelta(minutes=5)
    report = auto(db, service, after, quota(4900, reset=RESET + timedelta(days=1)))
    assert service.asked == [cid(1)] and report["found"] == 1 and db.window_starts[0] == RESET


# --- 2. cards first ---------------------------------------------------------------------------------------

def test_cards_first_no_call_that_takes_ebay_below_the_floor(books):
    # 00:15 UTC on 20 Dec: eBay had 440 left to 08:00, under the card collector's own 500 headroom.
    db = books([row(cid(1))])
    service = Costly(db, {cid(1): FOUND})
    report = auto(db, service, datetime(2026, 12, 20, 0, 15, tzinfo=timezone.utc), quota(440))
    assert report["reason"] == "CARDS_FIRST" and service.asked == [] and db.ledger == []
    # Twelve hours from the reset the others need (5,000 - 500) / 2 = 2,250 at a level pace:
    # 2,255 left is room for five calls, not one whole look-up (seven), so nothing is asked.
    noon = RESET - timedelta(hours=12)
    report = auto(db, service, noon, quota(2255))
    assert report["reason"] == "CARDS_FIRST" and report["ebay_window"]["reserve_for_others"] == 2250
    assert service.asked == []
    report = auto(db, service, noon, quota(2300))
    assert service.asked == [cid(1)] and report["found"] == 1


def test_the_floor_is_the_football_and_card_collector_rule():
    from app.reference_asking_backfill import HEADROOM
    assert ebay_window.CARDS_FLOOR == HEADROOM == sweep.CARDS_FLOOR
    late = RESET - timedelta(minutes=10)
    window = {"limit": 5000, "remaining": 510, "reset": RESET, "seconds": 86400}
    assert sweep.plan_budget(window, 290, 300, late) == ebay_window.plan_budget(
        window, 290, 300, late, pass_max_calls=sweep.PASS_MAX_CALLS, pace_seconds=sweep.LOOP_SECONDS)


@pytest.mark.parametrize("answer", [RuntimeError("analytics down"), {"rateLimits": "x"}, "bad-rate"])
def test_an_unreadable_allowance_makes_no_call(books, answer):
    db = books([row(cid(1))])
    service = Costly(db, {cid(1): FOUND})
    if answer == "bad-rate":
        async def reader(_s, _n):
            return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
                {"name": "buy.browse", "rates": [{"limit": 5000}]}]}]}
    elif isinstance(answer, Exception):
        reader = quota(answer)
    else:
        async def reader(_s, _n):
            return answer
    report = auto(db, service, RESET - timedelta(hours=6), reader)
    assert report["reason"] == "BROWSE_QUOTA_UNREADABLE" and service.asked == [] and db.ledger == []


def test_nothing_due_does_not_even_read_the_allowance(books):
    db = books([])
    reader = quota()
    assert auto(db, Costly(db, {}), RESET - timedelta(hours=6), reader)["reason"] == "NOTHING_DUE"
    assert reader.reads == 0


# --- 3. paced across the window -----------------------------------------------------------------------

def test_the_share_is_spread_across_the_window_not_spent_in_twenty_minutes(books):
    db = books([row(cid(i)) for i in range(1, 61)])
    service = Costly(db, {cid(i): FOUND for i in range(1, 61)}, cost=4)
    # Just after eBay's reset: 500 x 1,800 / 86,400 = 10.4 -> 11 calls may be spent now.
    start = WINDOW_START + timedelta(minutes=1)
    report = auto(db, service, start, quota(5000, reset=RESET))
    assert report["pass_call_budget"] == 11
    # 4 calls a look-up: two look-ups (8 calls); a third would need 7 with only 3 left.
    assert service.asked == [cid(1), cid(2)] and report["pass_calls"] == 8 and report["pass_call_limit_reached"]
    # Six minutes later nothing more is due yet.
    report = auto(db, service, start + timedelta(minutes=6), quota(4992, reset=RESET))
    assert report["reason"] == "PACED" and len(service.asked) == 2
    # Behind the pace (half the window gone, nothing spent): one pass is still capped.
    db.ledger.clear()
    report = auto(db, service, RESET - timedelta(hours=12), quota(4000))
    assert report["pass_call_budget"] == asking.PASS_MAX_CALLS == 35


def test_a_whole_window_of_passes_never_spends_more_than_the_share(books, monkeypatch):
    # Reading an edition re-reads the reviewed-hold registry each time (about 1 ms); 240 passes over
    # 130 editions would take a minute, so each edition is read once here. Nothing else is replaced.
    real, seen = asking.edition_target, {}

    def once(r):
        if r["catalogue_id"] not in seen:
            seen[r["catalogue_id"]] = real(r)
        return seen[r["catalogue_id"]]
    monkeypatch.setattr(asking, "edition_target", once)
    db = books([row(cid(i)) for i in range(1, 131)])                 # 500 / 4 = 125 look-ups at most
    service = Costly(db, {cid(i): FOUND for i in range(1, 131)}, cost=4)
    spent_by_hour = []
    for minutes in range(1, 24 * 60, 6):                             # the maintenance pass, every six minutes
        when = WINDOW_START + timedelta(minutes=minutes)
        before = len(db.ledger)
        auto(db, service, when, quota(5000 - len(db.ledger), reset=RESET))
        spent_by_hour.append(len(db.ledger) - before)
    assert len(db.ledger) <= asking.WINDOW_SHARE
    assert len(db.ledger) >= asking.WINDOW_SHARE - asking.CALLS_PER_EDITION - 4
    # Never a burst: at most one pass cap at once, and no hour above 11 + 21 calls.
    assert max(spent_by_hour) <= asking.PASS_MAX_CALLS
    hours = [sum(spent_by_hour[i:i + 10]) for i in range(0, len(spent_by_hour), 10)]
    assert max(hours) <= 32


# --- 4. a 429 is kept across a restart --------------------------------------------------------------------

def real_service(db, error):
    clock = {"t": 1000.0}
    svc = context.BookListingContextService(FakeClient(error=error), ledger=db.charge,
                                            monotonic=lambda: clock["t"], utcnow=lambda: db.now or RESET)
    return svc


def throttled(after=None):
    return EbayApiError("eBay Browse request was rejected", status_code=429, retryable=True, retry_after_seconds=after)


def test_429_without_retry_after_waits_for_ebays_reset_even_after_a_restart(books):
    db = books([row(cid(1)), row(cid(2))])
    when = datetime(2026, 12, 20, 2, 17, tzinfo=timezone.utc)
    report = auto(db, real_service(db, throttled()), when, quota(1500))
    assert report["stopped"] == "PROVIDER_RATE_LIMIT" and report["resume_after"] == RESET.isoformat()
    assert report["backoff_stored"] is True
    receipt = db.receipts[-1]
    assert receipt["status"] == "STOPPED" and receipt["report"]["provider_stop"] == "PROVIDER_RATE_LIMIT"
    assert receipt["report"]["retry_after_seconds"] is None
    restart()
    reader, service = quota(1500), Costly(db, {cid(1): FOUND, cid(2): FOUND})
    later = auto(db, service, when + timedelta(hours=3), reader)
    assert later["reason"] == "PROVIDER_BACKOFF" and later["until"] == RESET.isoformat()
    assert service.asked == [] and reader.reads == 0                  # not even the allowance is asked
    restart()
    after = auto(db, service, RESET + timedelta(minutes=1), quota(5000, reset=RESET + timedelta(days=1)))
    assert after.get("reason") is None and service.asked


def test_429_with_retry_after_is_honoured_and_kept_across_a_restart(books):
    db = books([row(cid(1))])
    when = datetime(2026, 12, 20, 2, 17, tzinfo=timezone.utc)
    report = auto(db, real_service(db, throttled(900.0)), when, quota(1500))
    assert report["resume_after"] == (when + timedelta(seconds=900)).isoformat()
    assert db.receipts[-1]["report"]["retry_after_seconds"] == 900.0
    restart()
    service = Costly(db, {cid(1): FOUND})
    assert auto(db, service, when + timedelta(minutes=10), quota(1500))["reason"] == "PROVIDER_BACKOFF"
    restart()
    assert auto(db, service, when + timedelta(minutes=16), quota(1500))["found"] == 1


def test_a_server_error_is_a_short_wait_also_kept(books):
    db = books([row(cid(1))])
    when = RESET - timedelta(hours=6)
    error = EbayApiError("eBay unavailable", status_code=503, retryable=True)
    report = auto(db, real_service(db, error), when, quota(3000))
    assert report["stopped"] == "PROVIDER_UNAVAILABLE"
    assert report["resume_after"] == (when + timedelta(seconds=context.NEGATIVE_TTL)).isoformat()


def test_the_receipt_charges_no_call_and_is_not_a_successful_run():
    assert "requests" not in asking.RECEIPT_STOP_SQL and "status='STOPPED'" in asking.RECEIPT_STOP_SQL
    assert "status" not in asking.RECEIPT_OPEN_SQL.split("values")[0]      # opens RUNNING and empty
    assert "'resume_after'" in asking.COOL_DOWN_SQL and "report->>'job'=$1" in asking.COOL_DOWN_SQL


def test_a_receipt_that_cannot_be_stored_still_keeps_the_wait_in_this_process(books, monkeypatch):
    db = books([row(cid(1))])

    async def refuse(sql, *r):
        raise RuntimeError("database refused")
    when = RESET - timedelta(hours=6)
    original = db.execute

    async def execute(sql, *r):
        if sql == asking.RECEIPT_OPEN_SQL:
            await refuse(sql)
        return await original(sql, *r)
    db.execute = execute
    report = auto(db, real_service(db, throttled()), when, quota(3000))
    assert report["backoff_stored"] is False and asking._backoff["until"] == RESET
    assert auto(db, Costly(db, {cid(1): FOUND}), when + timedelta(minutes=6), quota(3000))["reason"] == "PROVIDER_BACKOFF"


# --- 5. the founder runs follow the same rules ----------------------------------------------------------

def founder(db, service, when, reader, limit=10):
    db.now = when
    return asyncio.run(asking.founder_run(object(), SETTINGS, ACTOR, limit=limit, clock=lambda: when,
                                          service=service, quota_reader=reader))


def test_founder_run_respects_the_share_in_ebays_window(books):
    db = books([row(cid(1))], ledger=[(datetime(2026, 12, 19, 18, 54, tzinfo=timezone.utc), 500)])
    service = Costly(db, {cid(1): FOUND})
    out = founder(db, service, datetime(2026, 12, 20, 0, 6, tzinfo=timezone.utc), quota(3000))
    assert out["stopped"] == "DAILY_CALL_LIMIT" and out["saved"] == 0 and service.asked == []


def test_founder_run_respects_cards_first_and_an_unreadable_allowance(books):
    db = books([row(cid(1))])
    service = Costly(db, {cid(1): FOUND})
    assert founder(db, service, datetime(2026, 12, 20, 0, 15, tzinfo=timezone.utc), quota(440))["stopped"] == "CARDS_FIRST"
    assert founder(db, service, RESET - timedelta(hours=6), quota(RuntimeError("down")))["stopped"] == \
        "BROWSE_QUOTA_UNREADABLE"
    assert service.asked == [] and db.ledger == []


def test_founder_run_respects_a_stored_back_off(books):
    db = books([row(cid(1))])
    when = datetime(2026, 12, 20, 2, 17, tzinfo=timezone.utc)
    auto(db, real_service(db, throttled()), when, quota(1500))
    restart()
    service = Costly(db, {cid(1): FOUND})
    out = founder(db, service, when + timedelta(minutes=30), quota(1500))
    assert out["stopped"] == "PROVIDER_BACKOFF" and out["until"] == RESET.isoformat() and service.asked == []


def test_founder_run_is_not_paced_but_never_spends_past_the_share_left(books):
    # 480 of the 500 already spent in this eBay window: 20 left, two look-ups of 7 at most.
    db = books([row(cid(i)) for i in range(1, 11)], ledger=[(WINDOW_START + timedelta(hours=1), 480)])
    service = Costly(db, {cid(i): FOUND for i in range(1, 11)}, cost=7)
    out = founder(db, service, WINDOW_START + timedelta(hours=2), quota(4600), limit=10)
    assert service.asked == [cid(1), cid(2)] and out["stopped"] == "PASS_CALL_LIMIT" and out["saved"] == 2
    assert sum(n for _, n in db.ledger) <= asking.WINDOW_SHARE and out["calls_this_run"] == 14


def test_founder_run_429_is_stored_like_the_automatic_pass(books):
    db = books([row(cid(1))])
    when = RESET - timedelta(hours=6)
    out = founder(db, real_service(db, throttled(600.0)), when, quota(3000))
    assert out["stopped"] == "PROVIDER_RATE_LIMIT" and out["backoff_stored"] is True
    assert db.receipts[-1]["report"]["resume_after"] == (when + timedelta(seconds=600)).isoformat()


def test_the_founder_route_goes_through_the_guarded_run():
    source = inspect.getsource(asking.book_asking_run)
    assert "await founder_run(" in source and "service.get" not in source


def test_founder_us_run_respects_the_window_too(books):
    db = books([row(cid(1))], ledger=[(datetime(2026, 12, 19, 18, 54, tzinfo=timezone.utc), 500)], us=True,
               waiting=[cid(1)])
    service = Costly(db, {cid(1): FOUND})
    db.now = datetime(2026, 12, 20, 0, 6, tzinfo=timezone.utc)
    report = asyncio.run(asking.us_step(object(), SETTINGS, ACTOR, limit=5, clock=lambda: db.now, service=service,
                                        fx_provider=Fx(quote("0.80")), quota_reader=quota(3000)))
    assert report["reason"] == "DAILY_CALL_LIMIT" and service.asked == []


# --- duplicate / concurrent passes ------------------------------------------------------------------------

def test_a_second_pass_while_one_runs_asks_nothing(books):
    db = books([row(cid(1))])
    service = Costly(db, {cid(1): FOUND})
    asking._in_flight["on"] = True
    report = auto(db, service, RESET - timedelta(hours=6), quota(3000))
    assert report["reason"] == "BOOK_ASKING_RUNNING" and service.asked == []
    assert founder(db, service, RESET - timedelta(hours=6), quota(3000))["stopped"] == "BOOK_ASKING_RUNNING"


def test_another_process_spending_the_share_mid_pass_stops_the_next_call(books):
    db = books([row(cid(i)) for i in range(1, 6)], ledger=[(WINDOW_START + timedelta(hours=1), 370)])
    service = Costly(db, {cid(i): FOUND for i in range(1, 6)}, cost=4)
    original = db.charge

    async def charge():
        await original()
        db.ledger.append((db.now, 129))                               # someone else spends the rest
    service.ledger = charge
    report = auto(db, service, RESET - timedelta(hours=6), quota(3000))
    assert report["stopped"] == "EBAY_WINDOW_SHARE_USED" and service.asked == [cid(1)]
    assert "resume_after" not in report                                # our own cap, not eBay's refusal


def test_the_guard_refuses_before_the_ledger_and_the_service_reports_it_by_name():
    charged = []

    async def ledger():
        charged.append(1)

    async def used():
        return 0
    guard = asking.PassGuard(None, ACTOR, budget=1, start=WINDOW_START, used_reader=used)
    svc = context.BookListingContextService(None, ledger=guard.wrap(ledger))
    asyncio.run(svc.reserve_call())
    with pytest.raises(context.ContextUnavailable, match="PASS_CALL_LIMIT"):
        asyncio.run(svc.reserve_call())
    assert charged == [1]

    async def broken():
        raise RuntimeError("db down")
    guard = asking.PassGuard(None, ACTOR, budget=5, start=WINDOW_START, used_reader=broken)
    svc = context.BookListingContextService(None, ledger=guard.wrap(ledger))
    with pytest.raises(context.ContextUnavailable, match="EBAY_WINDOW_UNREADABLE"):
        asyncio.run(svc.reserve_call())
    assert charged == [1]


def test_an_injected_service_gets_its_own_ledger_back_after_the_pass(books):
    db = books([row(cid(1))])
    service = Costly(db, {cid(1): MISSING})
    auto(db, service, RESET - timedelta(hours=6), quota(3000))
    assert service.ledger == db.charge


# --- no cap was raised ------------------------------------------------------------------------------------

def test_no_cap_was_raised():
    from app.ebay_call_ledger import NEW_LINE_DAILY_CAP
    assert asking.WINDOW_SHARE == NEW_LINE_DAILY_CAP == 500
    assert asking.AUTO_MAX_EDITIONS == 60 and asking.CALLS_PER_EDITION == context.MAX_LOOKUP_CALLS == 7
