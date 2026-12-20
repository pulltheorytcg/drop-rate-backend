"""20 Dec 2026: the football sweep plans by eBay's own window (cards first), cools down after a 429,
rests lines that never yield, and the checklist crawl backs off after a block (never works round it)."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import football_checklist as fc
from app import football_listing_sweep as sweep
from app.catalogue_asking import StopPass
from app.ebay_official_client import EbayApiError
from test_football_listing_sweep import INDEX, LINE, Client, Session, full_page, line, listing

ACTOR = "11111111-1111-1111-1111-111111111111"
RESET = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)  # eBay's reset seen on 20 Dec
KEY = ("2024-25", INDEX.line_slug)


def window(remaining, *, now, limit=5000, reset=RESET):
    return {"limit": limit, "remaining": remaining, "reset": reset, "seconds": 86400}


def quota_payload(remaining, *, limit=5000, reset=RESET):
    return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
        {"name": "buy.browse", "rates": [{"limit": limit, "remaining": remaining, "count": limit - remaining,
                                          "timeWindow": 86400, "reset": reset.isoformat()}]}]}]}


# --- plan_budget: eBay's window, cards first ----------------------------------------------------------

def test_replay_of_20_december_leaves_the_allowance_to_the_cards():
    # 00:15 UTC on 20 Dec: eBay had 440 calls left until 08:00 (5,000 limit). The old plan counted
    # the UTC day (0 used) and swept 211 calls, then eBay answered 429 and cards stopped.
    now = datetime(2026, 12, 20, 0, 15, tzinfo=timezone.utc)
    budget, plan = sweep.plan_budget(window(440, now=now), 0, 300, now)
    assert budget == 0 and plan["reason"] == "CARDS_FIRST"
    assert plan["reserve_for_others"] == -(-4700 * int((RESET - now).total_seconds()) // 86400)


def test_share_used_inside_ebays_window_is_budget_exhausted():
    now = RESET - timedelta(hours=2)
    budget, plan = sweep.plan_budget(window(4000, now=now), 300, 300, now)
    assert (budget, plan["reason"]) == (0, "DAILY_CALLS_USED")


def test_share_is_spread_across_the_window_not_spent_at_the_reset():
    start = RESET - timedelta(days=1)
    budget, plan = sweep.plan_budget(window(5000, now=start), 0, 300, start)
    assert budget == 5  # 300 * 1200 / 86400 = 4.2 -> one loop's worth, rounded up
    budget, plan = sweep.plan_budget(window(5000, now=start), 5, 300, start)
    assert (budget, plan["reason"]) == (0, "PACED")
    noon = start + timedelta(hours=12)
    budget, _ = sweep.plan_budget(window(2600, now=noon), 100, 300, noon)
    assert budget == sweep.PASS_MAX_CALLS  # behind its pace by 55 calls: catches up 30 at a time


def test_never_takes_ebay_below_the_card_collectors_headroom():
    from app.reference_asking_backfill import HEADROOM
    assert sweep.CARDS_FLOOR == HEADROOM
    late = RESET - timedelta(minutes=10)
    budget, plan = sweep.plan_budget(window(510, now=late), 290, 300, late)
    assert budget == 10 and plan["reserve_for_others"] == 500
    budget, plan = sweep.plan_budget(window(500, now=late), 290, 300, late)
    assert (budget, plan["reason"]) == (0, "CARDS_FIRST")


def test_other_consumers_overspending_makes_football_wait():
    # The book job's 500-call burst left eBay behind the others' level pace: football yields.
    now = RESET - timedelta(hours=12)
    budget, plan = sweep.plan_budget(window(2300, now=now), 100, 300, now)
    assert (budget, plan["reason"]) == (0, "CARDS_FIRST")


# --- 429: honour Retry-After, otherwise eBay's reset --------------------------------------------------

def throttled(after=None):
    return EbayApiError("eBay Browse request was rejected", status_code=429, retryable=True,
                        retry_after_seconds=after)


def test_resume_after_retry_after_when_given():
    now = datetime(2026, 12, 20, 2, 17, tzinfo=timezone.utc)
    assert sweep.resume_after(throttled(900.0), now, RESET) == now + timedelta(seconds=900)
    assert sweep.resume_after(throttled(0.0), now, RESET) == now + sweep.MIN_COOL_DOWN


def test_resume_after_without_retry_after_waits_for_ebays_reset():
    now = datetime(2026, 12, 20, 2, 17, tzinfo=timezone.utc)
    assert sweep.resume_after(throttled(), now, RESET) == RESET
    # eBay's answer unknown: the next 08:00 UTC (an hour late in summer, never early).
    assert sweep.resume_after(throttled(), now, None) == RESET
    assert sweep.resume_after(throttled(), datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc), None) == \
        datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)


class Throttled(Client):
    def __init__(self, pages, *, after_calls, retry_after=None, total=None):
        super().__init__(pages, total=total)
        self.after_calls, self.retry_after = after_calls, retry_after

    async def search_items(self, **kwargs):
        if len(self.calls) >= self.after_calls:
            self.calls.append(kwargs)
            raise throttled(self.retry_after)
        return await super().search_items(**kwargs)


NOW = datetime(2026, 12, 20, 2, 17, tzinfo=timezone.utc)


def run_pass(session, client, state=None, max_calls=30, reset=RESET):
    return asyncio.run(sweep.sweep_pass(session, client, [INDEX], state or {}, max_calls,
                                        clock=lambda: NOW, reset=reset))


def test_429_without_retry_after_stops_until_the_reset_and_keeps_saved_pages():
    session = Session()
    client = Throttled([full_page(1), full_page(1000), full_page(2000)], after_calls=2, total=5000)
    report = run_pass(session, client)
    assert (report["status"], report["provider_status"], report["resume_after"]) == (
        "STOPPED", 429, RESET.isoformat())
    assert "retry_after_seconds" not in report
    assert (report["requests"], report["stored"], session.pages[-1][1]["next_offset"]) == (3, 400, 400)


def test_429_with_retry_after_is_honoured():
    report = run_pass(Session(), Throttled([full_page(1)], after_calls=0, retry_after=120.0))
    assert report["retry_after_seconds"] == 120.0
    assert report["resume_after"] == (NOW + timedelta(seconds=120)).isoformat()


def test_a_server_error_is_not_a_cool_down():
    report = run_pass(Session(), Client([full_page(1)], total=5000, fail_at=0))
    assert report["provider_status"] == 500 and "resume_after" not in report


def test_resume_after_a_stop_asks_from_the_saved_offset_not_again():
    session = Session()
    run_pass(session, Throttled([full_page(1), full_page(1000), full_page(2000)], after_calls=2, total=5000))
    saved = session.pages[-1][1]["next_offset"]
    resumed = Client([full_page(1), full_page(1000), full_page(2000)], total=600)
    run_pass(session, resumed, state={KEY: {"next_offset": saved}})
    assert [call["offset"] for call in resumed.calls] == [400]


# --- low-yield lines are rested; the matcher is unchanged --------------------------------------------

def junk_page(start):
    return [listing(f"Topps football card lot {start + i}", seller=f"j{start + i}", item=start + i)
            for i in range(sweep.PAGE_SIZE)]


def test_a_line_that_never_yields_is_rested_after_a_thousand_listings():
    session = Session()
    report = run_pass(session, Client([junk_page(i * 1000) for i in range(50)], total=10_000))
    assert report["requests"] == 5 and report["matched"] == 0
    assert report["lines"][f"2024-25/{INDEX.line_slug}"]["low_yield"] is True
    assert session.pages[-1][1] == {"next_offset": 0, "completed": True, "total": 10_000, "truncated": False,
                                    "listings": 200, "matched": 0}
    # a week later the same line costs one call
    again = Session()
    report = run_pass(again, Client([junk_page(1)], total=10_000),
                      state={KEY: {"next_offset": 0, "listings_seen": 1000, "listings_matched": 0}})
    assert report["requests"] == 1 and again.pages[-1][1]["completed"] is True


def test_a_line_that_yields_is_not_rested():
    session = Session()
    report = run_pass(session, Client([full_page(i * 1000) for i in range(20)], total=9000))
    assert report["requests"] == sweep.LINE_MAX_CALLS_PER_PASS and session.pages[-1][1]["completed"] is False


# --- run_once: cool-down, unreadable allowance, duplicate run, the plan in the receipt -----------------

class Db:
    def __init__(self, *, cooling=None, used=0, lock=True):
        self.cooling, self.used, self.lock = cooling, used, lock
        self.sql = []

    async def fetchval(self, sql, *args):
        self.sql.append(sql)
        if sql == sweep.READY_SQL:
            return True
        if sql == sweep.COOL_DOWN_SQL:
            assert args[0] == sweep.JOB
            return self.cooling
        if sql == sweep.USED_SQL:
            assert args == (RESET - timedelta(days=1), sweep.JOB)  # eBay's window, not the UTC day
            return self.used
        if "pg_try_advisory_lock" in sql:
            return self.lock
        if "pg_advisory_unlock" in sql:
            return True
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        assert sql == sweep.STATE_SQL
        return []


class Pool:
    def __init__(self, db):
        self.db = db

    @asynccontextmanager
    async def acquire(self):
        yield self.db


class Stage:
    async def seasons_state(self):
        return {"2024-25": {"status": "PUBLISHED", "line_slugs": [INDEX.line_slug]}}

    async def staged_lines(self, seasons):
        return [line()]


class FakeRunSession(Session):
    receipts = []

    def __init__(self, connection, actor, run_id):
        super().__init__()
        outer = self

        class Store:
            async def open_run(self, run_id, report):
                outer.receipts.append(("open", dict(report)))

            async def finish(self, run_id, status, report):
                outer.receipts.append(("finish", dict(report)))
        self.store = Store()


@pytest.fixture
def env(monkeypatch):
    from app import db as db_module
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)
    database = Db()

    @asynccontextmanager
    async def user_connection(*_args, **_kwargs):
        yield database
    monkeypatch.setattr(db_module, "user_connection", user_connection)
    monkeypatch.setattr(fc, "publishable_lines", lambda lines: lines)
    monkeypatch.setattr(sweep, "PgSession", FakeRunSession)
    FakeRunSession.receipts = []
    settings = SimpleNamespace(football_listing_sweep_enabled=True, football_listing_sweep_daily_calls=300)
    reads = []

    def run(client, *, remaining=5000, now=RESET - timedelta(hours=12), quota=None):
        async def reader(_client):
            reads.append(1)
            if isinstance(quota, Exception):
                raise quota
            return quota if quota is not None else quota_payload(remaining)
        return asyncio.run(sweep.run_once(Pool(database), ACTOR, settings, client=client, stage=Stage(),
                                          clock=lambda: now, quota_reader=reader))
    return database, run, reads


def test_cool_down_asks_nothing_not_even_the_allowance(env):
    database, run, reads = env
    database.cooling = RESET
    client = Client([full_page(1)])
    report = run(client, now=RESET - timedelta(hours=5))
    assert report == {"status": "COOLING_DOWN", "resume_after": RESET.isoformat()}
    assert client.calls == [] and reads == []


def test_after_the_cool_down_the_pass_runs_with_its_plan_in_the_receipt(env):
    database, run, reads = env
    database.cooling = RESET - timedelta(hours=13)  # passed
    client = Client([full_page(1), full_page(1000)], total=400)
    report = run(client)
    assert report["status"] == "COMPLETE" and report["requests"] == 2 and reads == [1]
    assert report["plan"]["ebay_remaining"] == 5000 and report["plan"]["used_in_window"] == 0
    assert [kind for kind, _ in FakeRunSession.receipts] == ["open", "finish"]


@pytest.mark.parametrize("quota", [{"rateLimits": "x"}, quota_payload(0) | {"rateLimits": [{"apiContext": "buy",
                         "apiName": "browse", "resources": [{"name": "buy.browse", "rates": [{"limit": 5000}]}]}]},
                         RuntimeError("analytics down")])
def test_an_unreadable_allowance_fails_closed(env, quota):
    _, run, _ = env
    client = Client([full_page(1)])
    report = run(client, quota=quota)
    assert report["status"] == "SKIPPED" and report["stop_reason"] == "BROWSE_QUOTA_UNREADABLE"
    assert client.calls == [] and FakeRunSession.receipts == []


def test_no_room_for_football_makes_no_call_and_no_receipt(env):
    database, run, _ = env
    client = Client([full_page(1)])
    report = run(client, remaining=400, now=datetime(2026, 12, 20, 0, 15, tzinfo=timezone.utc))
    assert report["status"] == "CARDS_FIRST" and client.calls == [] and FakeRunSession.receipts == []
    database.used = 300
    report = run(client)
    assert report["status"] == "DAILY_CALLS_USED" and client.calls == []


def test_a_duplicate_run_while_the_collector_holds_the_lock_asks_nothing(env):
    database, run, _ = env
    database.lock = False
    client = Client([full_page(1)])
    report = run(client)
    assert report == {"status": "SKIPPED", "stop_reason": "ASKING_COLLECTOR_RUNNING"} and client.calls == []


def test_a_429_receipt_carries_the_reset_for_the_next_pass(env):
    _, run, _ = env
    report = run(Throttled([full_page(1)], after_calls=1, total=5000), now=RESET - timedelta(hours=6))
    assert report["status"] == "STOPPED" and report["resume_after"] == RESET.isoformat()
    assert FakeRunSession.receipts[-1][1]["resume_after"] == RESET.isoformat()


# --- checklist crawl: back off after a block ------------------------------------------------------------

DAY = datetime(2026, 12, 20, 0, 5, tzinfo=timezone.utc)


def history(*blocked):
    return [{"started_at": DAY - timedelta(days=i), "blocked": b} for i, b in enumerate(blocked)]


def test_block_backoff_doubles_per_block_in_a_row_and_is_capped():
    assert fc.block_backoff([], DAY) == (0, None)
    assert fc.block_backoff(history(False, True), DAY) == (0, None)
    assert fc.block_backoff(history(True, False), DAY) == (1, DAY + timedelta(days=1))
    # 17-20 Dec: four blocks in a row -> 8 days from the last one
    assert fc.block_backoff(history(True, True, True, True, False), DAY) == (4, DAY + timedelta(days=8))
    assert fc.block_backoff(history(*[True] * 9), DAY) == (9, DAY + timedelta(days=30))
    # the back-off has run out: the crawl may try once more
    assert fc.block_backoff(history(True), DAY + timedelta(days=2)) == (1, None)


def test_our_own_request_budget_is_not_a_block():
    async def go():
        fetcher = fc.PoliteFetcher(object(), max_requests=0)
        await fetcher._get(fc.ROBOTS_URL, 100)
    with pytest.raises(fc.RequestBudgetReached):
        asyncio.run(go())
    assert not issubclass(fc.RequestBudgetReached, fc.CrawlBlocked)
    assert "Request budget for this run reached" in fc.BLOCK_HISTORY_SQL  # old receipts are not counted


@pytest.fixture
def crawl_job(monkeypatch):
    from app import job_database
    from test_football_checklist import FakeClock, JobConn, default_pages, site
    monkeypatch.setenv(fc.LOAD_FLAG, "true")
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)
    conn = JobConn()

    @asynccontextmanager
    async def connection(*_args, **_kwargs):
        yield conn
    monkeypatch.setattr(fc, "_admin_connection", connection)
    monkeypatch.setattr(job_database, "lock_session", connection)
    published = []

    async def publish(pool, actor, *, store):
        published.append(sorted(s for s, v in store.seasons.items() if v["status"] == "COMPLETE"))
        return {"status": "PUBLISHED"}

    def run(store=None, now=DAY):
        import httpx
        handler, seen = site(default_pages())
        store = store or fc.MemoryStageStore()

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await fc.run_job_once(object(), ACTOR, client=client, store=store,
                                             sleep=FakeClock().sleep, publish=publish, now=now)
        return asyncio.run(go()), store, seen
    return conn, run, published


def test_a_blocked_crawl_rests_and_does_not_hammer_the_site_each_night(crawl_job):
    conn, run, published = crawl_job
    conn.history = history(True, True, True, True)  # 17-20 Dec
    result, _, seen = run(now=DAY + timedelta(days=1))  # 21 Dec: a new UTC day
    assert seen == [] and result["status"] == "BLOCKED_BACKOFF"
    assert result["crawl"] == {"status": "BLOCKED_BACKOFF", "blocks_in_a_row": 4, "crawl_resumes_at": (DAY + timedelta(days=8)).isoformat()}


def test_staged_seasons_still_publish_while_the_crawl_rests(crawl_job):
    conn, run, published = crawl_job
    _, store, _ = run()  # stage a season first (no block yet)
    published.clear()
    store.seasons["2025-26"]["status"] = "COMPLETE"
    conn.history = history(True)
    result, _, seen = run(store, now=DAY + timedelta(hours=1))
    assert seen == [] and published == [["2025-26"]]
    assert result["crawl"]["status"] == "BLOCKED_BACKOFF" and result["published"] == {"status": "PUBLISHED"}


def test_after_the_back_off_the_crawl_tries_again(crawl_job):
    conn, run, _ = crawl_job
    conn.history = history(True)
    result, _, seen = run(now=DAY + timedelta(days=1, minutes=1))
    assert seen and result["status"] == "RAN" and result["crawl"]["status"] in {"COMPLETE", "INCOMPLETE"}
