"""24 Dec 2026: fair shares of eBay's Browse window (``ebay_shares``, switch off by default).

Every consumer (cards, books, football, other) has a guaranteed minimum inside eBay's window; the
unspent part is protected until the release point and then released to all in a straight line to the
reset. Off: every job plans exactly as before. All payloads are synthetic: no eBay, database or other
network call is made.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import book_asking as asking
from app import ebay_call_ledger as ledger
from app import ebay_shares as shares
from app import ebay_window
from app import football_listing_sweep as sweep
from app import reference_asking_backfill as backfill

RESET = datetime(2026, 12, 25, 8, tzinfo=timezone.utc)
START = RESET - timedelta(days=1)
EARLY = START + timedelta(hours=2)                   # 10:00 UTC: protected
RELEASE = START + timedelta(hours=18)                # 75% of the window: 02:00 UTC
LATE = START + timedelta(hours=21)                   # 05:00 UTC: half way down the release slope
CONFIG = {"shares": {shares.BOOKS: 500, shares.FOOTBALL: 300, shares.OTHER: 150}, "release_percent": 75}
ACTOR = "11111111-1111-1111-1111-111111111111"


def window(remaining=5000, limit=5000):
    return {"limit": limit, "remaining": remaining, "reset": RESET, "seconds": 86400}


def used(**kw):
    return {name: kw.get(name.lower(), 0) for name in shares.CONSUMERS}


@pytest.fixture
def switch(monkeypatch):
    for name in (shares.FLAG, "TCG_EBAY_SHARE_BOOKS", "TCG_EBAY_SHARE_FOOTBALL", "TCG_EBAY_SHARE_OTHER",
                 "TCG_EBAY_SHARE_RELEASE_PERCENT"):
        monkeypatch.delenv(name, raising=False)

    def on(value="true", **env):
        monkeypatch.setenv(shares.FLAG, value)
        for key, val in env.items():
            monkeypatch.setenv(key, val)
    return on


# --- settings -----------------------------------------------------------------------------------------

def test_switch_is_off_by_default(switch):
    assert shares.enabled() is False
    switch("false")
    assert shares.enabled() is False
    switch("true")
    assert shares.enabled() is True


def test_defaults_are_todays_caps(switch):
    assert shares.configured() == CONFIG


@pytest.mark.parametrize("raw,expected", [("9999", 500), ("-4", 0), ("abc", 500), ("", 500), ("320", 320)])
def test_book_share_is_bounded(switch, raw, expected):
    switch(TCG_EBAY_SHARE_BOOKS=raw)
    assert shares.configured()["shares"][shares.BOOKS] == expected


@pytest.mark.parametrize("raw,expected", [("10", 50), ("99", 95), ("x", 75), ("80", 80)])
def test_release_point_is_bounded(switch, raw, expected):
    switch(TCG_EBAY_SHARE_RELEASE_PERCENT=raw)
    assert shares.configured()["release_percent"] == expected


def test_jobs_map_to_consumers():
    assert shares.consumer_of(None) == shares.CARDS            # the collector's rows carry no job
    assert shares.consumer_of("GRADED_ASKING_V1") == shares.CARDS
    assert shares.consumer_of("BOOK_ASKING_PRICE_V1") == shares.BOOKS
    assert shares.consumer_of("FOOTBALL_LISTING_SWEEP_V1") == shares.FOOTBALL
    assert shares.consumer_of("BOOK_LISTING_CONTEXT_V1") == shares.OTHER
    assert shares.consumer_of("SOMETHING_NEW_V1") == shares.OTHER


def test_minimums_add_up_to_the_limit_less_the_margin_and_cards_keep_half():
    mins = shares.minimums(5000, CONFIG["shares"])
    assert mins == {shares.CARDS: 4025, shares.BOOKS: 500, shares.FOOTBALL: 300, shares.OTHER: 150}
    small = shares.minimums(1000, {shares.BOOKS: 500, shares.FOOTBALL: 1500, shares.OTHER: 500})
    assert sum(small.values()) == 975 and small[shares.CARDS] >= 975 // 2


# --- allowance: happy path, protection, release, racing -----------------------------------------------

def test_happy_path_each_consumer_gets_its_own_minimum_before_release():
    for name, expected in ((shares.BOOKS, 500), (shares.FOOTBALL, 300), (shares.OTHER, 150), (shares.CARDS, 4025)):
        budget, detail = shares.allowance(name, window(), used(), EARLY, CONFIG)
        assert budget == expected and detail["extra"] == 0 and not detail["released"]


def test_starvation_replay_cards_cannot_spend_the_books_share():
    # 21 Dec shape: the cards have spent 3,800 and eBay has 700 left early in the window.
    w = window(remaining=700)
    cards, detail = shares.allowance(shares.CARDS, w, used(cards=3800), EARLY, CONFIG)
    books, _ = shares.allowance(shares.BOOKS, w, used(cards=3800), EARLY, CONFIG)
    football, _ = shares.allowance(shares.FOOTBALL, w, used(cards=3800), EARLY, CONFIG)
    # Every unspent minimum (cards 225, books 500, football 300, other 150) shrinks alike to fit 675.
    assert books == 500 * 675 // 1175 and football == 300 * 675 // 1175
    assert cards == 225 * 675 // 1175 and detail["protected_others"] == 287 + 172 + 86


def test_own_minimum_spent_and_nothing_released_yet():
    budget, detail = shares.allowance(shares.BOOKS, window(remaining=4000), used(books=500), EARLY, CONFIG)
    assert budget == 0 and detail["reason"] == "SHARE_USED"


def test_unused_share_rolls_to_the_others_after_release():
    w = window(remaining=1000)
    before, _ = shares.allowance(shares.CARDS, w, used(cards=4000), RELEASE - timedelta(minutes=1), CONFIG)
    after, detail = shares.allowance(shares.CARDS, w, used(cards=4000), LATE, CONFIG)
    assert detail["released"] and after > before
    # Half way down the slope: football and other are idle, books has spent nothing.
    assert detail["protected_others"] == 250 + 150 + 75


def test_calls_spent_off_the_ledger_shrink_every_protection_alike():
    # eBay says 3,000 spent; the ledger shows none: nobody overspends, nobody is shut out.
    budgets = {n: shares.allowance(n, window(2000), used(), EARLY, CONFIG)[0] for n in shares.CONSUMERS}
    assert sum(budgets.values()) <= 1975 and min(budgets.values()) > 0


def test_at_the_reset_nothing_is_protected():
    w = window(remaining=900)
    budget, detail = shares.allowance(shares.CARDS, w, used(cards=4000), RESET - timedelta(seconds=1), CONFIG)
    assert detail["protected_others"] == 0 and budget == (900 - 25) // 4 + 0


def test_two_consumers_racing_from_one_snapshot_never_overspend():
    for now in (EARLY, RELEASE, LATE, RESET - timedelta(minutes=5)):
        for remaining in (5000, 2000, 700, 120, 26, 0):
            for spent in (used(), used(cards=4200), used(books=500, football=300, other=150), used(other=900)):
                total = sum(shares.allowance(n, window(remaining), spent, now, CONFIG)[0] for n in shares.CONSUMERS)
                assert total <= max(0, remaining - shares.SAFETY_MARGIN)


def test_never_more_than_ebay_has():
    budget, detail = shares.allowance(shares.BOOKS, window(remaining=10), used(), EARLY, CONFIG)
    assert budget == 0 and detail["reason"] == "NO_ALLOWANCE"


def test_pacing_spreads_the_own_minimum_but_not_released_calls():
    budget, detail = shares.paced_allowance(shares.BOOKS, window(), used(), EARLY, pass_max_calls=35,
                                            pace_seconds=1800, config=CONFIG)
    assert detail["paced_share"] == -(-500 * (7200 + 1800) // 86400) == 53 and budget == 35   # pass size
    budget, detail = shares.paced_allowance(shares.BOOKS, window(), used(books=60), EARLY, pass_max_calls=35,
                                            pace_seconds=1800, config=CONFIG)
    assert budget == 0 and detail["reason"] == "PACED"


def test_bad_counter_rows_fail_closed():
    with pytest.raises(shares.ShareRefused):
        shares.usage_by_consumer([{"job": "", "calls": -1}])
    with pytest.raises((shares.ShareRefused, ValueError)):
        shares.usage_by_consumer([{"job": "", "calls": "lots"}])
    assert shares.usage_by_consumer([{"job": None, "calls": "7"}, ("GRADED_ASKING_V1", 3)])[shares.CARDS] == 10


def test_read_usage_wraps_any_database_error():
    class Broken:
        async def fetch(self, *_):
            raise OSError("connection reset")
    with pytest.raises(shares.ShareRefused) as caught:
        asyncio.run(shares.read_usage(Broken(), START))
    assert caught.value.code == "SHARE_COUNTER_UNREADABLE"


# --- books ---------------------------------------------------------------------------------------------

class BookDb:
    def __init__(self, rows=(), books_in_window=0, broken=False):
        self.rows, self.books, self.broken = list(rows), books_in_window, broken

    @asynccontextmanager
    async def connection(self, *_a, **_k):
        yield self

    async def fetch(self, sql, *args):
        assert sql == shares.USAGE_SQL and args == (START,)
        if self.broken:
            raise OSError("down")
        return self.rows

    async def fetchval(self, sql, *args):
        assert sql == asking.WINDOW_USED_SQL
        return self.books


def quota_reader(remaining=5000):
    async def read(_settings, _now):
        return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
            {"name": "buy.browse", "rates": [{"limit": 5000, "remaining": remaining, "count": 5000 - remaining,
                                              "timeWindow": 86400, "reset": RESET.isoformat()}]}]}]}
    return read


@pytest.fixture
def books(monkeypatch):
    async def admin(_c):
        return None
    monkeypatch.setattr(asking, "require_platform_admin", admin)

    def run(db, *, now=EARLY, remaining=5000, paced=True):
        monkeypatch.setattr(asking, "user_connection", db.connection)
        return asyncio.run(asking.window_plan(None, ACTOR, SimpleNamespace(), now=now,
                                              quota_reader=quota_reader(remaining), paced=paced))
    return run


def test_switch_off_books_plan_is_exactly_todays(books, switch):
    db = BookDb(books_in_window=40)
    gate = books(db, remaining=3000)
    w = window(3000)
    expected, detail = ebay_window.plan_budget(w, 40, asking.WINDOW_SHARE, EARLY, pass_max_calls=asking.PASS_MAX_CALLS,
                                               pace_seconds=asking.PACE_SECONDS)
    assert gate["budget"] == expected and "shares" not in gate["plan"]
    assert gate["plan"]["reserve_for_others"] == detail["reserve_for_others"]


def test_books_get_their_share_when_cards_have_spent_most_of_the_window(books, switch):
    switch()
    db = BookDb([{"job": "", "calls": 3800}])
    gate = books(db, remaining=700, paced=False)
    # Switch off, the same moment reads CARDS_FIRST (700 - reserve < 7) and the books get nothing.
    assert gate["reason"] is None and gate["budget"] == asking.PASS_MAX_CALLS
    assert gate["plan"]["consumer"] == "BOOKS"


def test_books_counter_unreadable_fails_closed(books, switch):
    switch()
    gate = books(BookDb(broken=True))
    assert gate["budget"] == 0 and gate["reason"] == "SHARE_COUNTER_UNREADABLE"


def test_books_share_used_reads_daily_call_limit(books, switch):
    switch()
    gate = books(BookDb([{"job": "BOOK_ASKING_PRICE_V1", "calls": 500}]))
    assert gate["budget"] == 0 and gate["reason"] == "DAILY_CALL_LIMIT"


def test_books_never_pass_their_own_500_a_window_even_after_release(books, switch):
    switch(TCG_EBAY_SHARE_BOOKS="300")
    gate = books(BookDb([{"job": "BOOK_ASKING_PRICE_V1", "calls": 498}]), now=LATE, paced=False)
    assert gate["budget"] <= 2 and gate["reason"] == "DAILY_CALL_LIMIT"


def test_books_others_protected(books, switch):
    switch()
    rows = [{"job": "", "calls": 4500}, {"job": "BOOK_ASKING_PRICE_V1", "calls": 500}]
    gate = books(BookDb(rows), remaining=300)
    assert gate["budget"] == 0 and gate["reason"] == "DAILY_CALL_LIMIT"


# --- the card collector --------------------------------------------------------------------------------

def collector_windows(remaining):
    return [{"limit": 5000, "remaining": remaining, "count": 5000 - remaining, "time_window_seconds": 86400,
             "reset": RESET.isoformat()}]


class CollectorStore:
    def __init__(self, rows=(), broken=False):
        self.rows, self.broken = list(rows), broken

    async def share_usage(self, start):
        assert start == START
        if self.broken:
            raise shares.ShareRefused("SHARE_COUNTER_UNREADABLE")
        return shares.usage_by_consumer(self.rows)


def test_collector_switch_off_keeps_the_500_headroom():
    windows = collector_windows(1000)
    backfill.allow_quota_request(windows, 498, EARLY)
    with pytest.raises(backfill.BackfillStop):
        backfill.allow_quota_request(windows, 500, EARLY)


def test_collector_with_shares_stops_short_of_the_others_protected_calls(switch):
    switch()
    windows = collector_windows(1200)
    detail = asyncio.run(backfill.shared_headroom(CollectorStore([{"job": "", "calls": 3800}]), windows, EARLY))
    # Books 500 + football 300 + other 150 unspent, plus the safety margin: 975 held for them.
    assert windows[0]["headroom"] == 975 and detail[0]["consumer"] == "CARDS"
    backfill.allow_quota_request(windows, 224, EARLY)
    with pytest.raises(backfill.BackfillStop):
        backfill.allow_quota_request(windows, 225, EARLY)


def test_collector_counter_unreadable_stops_the_run(switch):
    switch()
    for store in (CollectorStore(broken=True), SimpleNamespace()):
        with pytest.raises(backfill.BackfillStop) as caught:
            asyncio.run(backfill.shared_headroom(store, collector_windows(3000), EARLY))
        assert caught.value.code == "SHARE_COUNTER_UNREADABLE"


def test_collector_refresh_records_shares_only_when_on(switch):
    class Store(CollectorStore):
        async def quota_budget(self, windows):
            return {"total_requests": 0, "receipts": []}

    async def reader(_client):
        return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
            {"name": "buy.browse", "rates": [{"limit": 5000, "remaining": 2000, "count": 3000,
                                              "timeWindow": 86400, "reset": RESET.isoformat()}]}]}]}
    store = Store([{"job": "", "calls": 3000}])
    off = asyncio.run(backfill.refreshed_quota(store, None, quota_reader=reader, clock=lambda: EARLY))
    assert "shares" not in off and "headroom" not in off["windows"][0]
    switch()
    on = asyncio.run(backfill.refreshed_quota(store, None, quota_reader=reader, clock=lambda: EARLY))
    assert on["shares"]["enabled"] and on["windows"][0]["headroom"] == 975


# --- the other ledger jobs -----------------------------------------------------------------------------

class LedgerConn:
    def __init__(self, rows=(), broken=False):
        self.rows, self.broken, self.executed = list(rows), broken, []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, *args):
        self.executed.append(sql)

    async def fetch(self, sql, *args):
        assert sql == shares.USAGE_SQL
        if self.broken:
            raise OSError("down")
        return self.rows

    async def fetchval(self, sql, *args):
        if sql == ledger.USED_TODAY_SQL:
            return 0
        if sql == ledger.RESERVE_SQL:
            return 1
        raise AssertionError(sql)


@pytest.fixture
def reserve(monkeypatch):
    async def admin(_c):
        return None

    async def capacity(_c):
        return SimpleNamespace(refresh_allowed=True, reason=None)
    monkeypatch.setattr(ledger, "require_platform_admin", admin)
    monkeypatch.setattr(ledger, "check_database_capacity", capacity)

    def run(conn, job=ledger.BOOK_JOB):
        return asyncio.run(ledger.reserve_on(conn, ACTOR, job, now=datetime(2026, 12, 24, 21, tzinfo=timezone.utc)))
    return run


def test_other_job_switch_off_reads_no_share_counter(reserve, switch):
    conn = LedgerConn(broken=True)
    assert reserve(conn)                       # the broken counter is never read
    assert ledger.OPEN_SQL in conn.executed


def test_other_job_capped_at_its_minimum_with_shares_on(reserve, switch):
    switch()
    assert reserve(LedgerConn([{"job": "BOOK_LISTING_CONTEXT_V1", "calls": 149}]))
    with pytest.raises(ledger.LedgerRefused) as caught:
        reserve(LedgerConn([{"job": "BOOK_LISTING_CONTEXT_V1", "calls": 150}]))
    assert caught.value.code == "SHARE_USED"


def test_other_job_counter_unreadable_refuses(reserve, switch):
    switch()
    conn = LedgerConn(broken=True)
    with pytest.raises(ledger.LedgerRefused) as caught:
        reserve(conn)
    assert caught.value.code == "SHARE_COUNTER_UNREADABLE" and ledger.OPEN_SQL not in conn.executed


# --- football ------------------------------------------------------------------------------------------

def test_football_counter_unreadable_fails_closed(monkeypatch, switch):
    from app import db as db_module
    from test_football_listing_sweep import Client, full_page
    switch()
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)

    class Db:
        async def fetchval(self, sql, *args):
            if sql == sweep.READY_SQL:
                return True
            if sql == sweep.COOL_DOWN_SQL:
                return None
            raise AssertionError(sql)

        async def fetch(self, sql, *args):
            if sql == sweep.STATE_SQL:
                return []
            assert sql == shares.USAGE_SQL
            raise OSError("down")

    @asynccontextmanager
    async def user_connection(*_a, **_k):
        yield Db()
    monkeypatch.setattr(db_module, "user_connection", user_connection)

    async def reader(_client):
        return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
            {"name": "buy.browse", "rates": [{"limit": 5000, "remaining": 4000, "count": 1000,
                                              "timeWindow": 86400, "reset": RESET.isoformat()}]}]}]}
    client = Client([full_page(1)])
    settings = SimpleNamespace(football_listing_sweep_enabled=True, football_listing_sweep_daily_calls=300)
    report = asyncio.run(sweep.run_once(None, ACTOR, settings, client=client, clock=lambda: EARLY,
                                        quota_reader=reader))
    assert report == {"status": "SKIPPED", "stop_reason": "SHARE_COUNTER_UNREADABLE"} and client.calls == []


def test_football_paced_allowance_matches_its_pass_size():
    budget, detail = shares.paced_allowance(shares.FOOTBALL, window(), used(), EARLY,
                                            pass_max_calls=sweep.PASS_MAX_CALLS, pace_seconds=sweep.LOOP_SECONDS)
    assert budget == min(sweep.PASS_MAX_CALLS, detail["paced_share"]) and detail["minimum"] == 300


# --- cap reached mid-pass, retry ------------------------------------------------------------------------

def test_cap_reached_mid_pass_refuses_the_next_call(books, switch):
    switch()
    gate = books(BookDb([{"job": "BOOK_ASKING_PRICE_V1", "calls": 493}]), paced=False)
    assert gate["budget"] == 7 and gate["reason"] is None
    spent = {"n": 493}

    async def used_reader():
        return spent["n"]

    async def inner():
        spent["n"] += 1
    guard = asking.PassGuard(None, ACTOR, budget=gate["budget"], start=gate["start"], used_reader=used_reader)
    call = guard.wrap(inner)
    for _ in range(7):
        asyncio.run(call())
    with pytest.raises(ledger.LedgerRefused) as caught:
        asyncio.run(call())
    assert caught.value.code == "PASS_CALL_LIMIT" and spent["n"] == 500


def test_a_retry_plans_the_same_and_after_spending_plans_less():
    first = shares.allowance(shares.FOOTBALL, window(4900), used(football=100), EARLY, CONFIG)
    assert shares.allowance(shares.FOOTBALL, window(4900), used(football=100), EARLY, CONFIG) == first
    later, _ = shares.allowance(shares.FOOTBALL, window(4880), used(football=120), EARLY, CONFIG)
    assert later == first[0] - 20
