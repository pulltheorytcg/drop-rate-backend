"""Every eBay Browse caller charges the shared daily ledger before its request."""
import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import book_ebay_context as books
from app import ebay_call_ledger as ledger
from app import ebay_official_client as official
from app import market_adapter_config, market_provider_probe
from app.ebay_official_client import EbayOfficialClient
from app.market_adapters import get_adapter
from app.reference_asking_backfill import MAX_DAILY

ROOT = Path(__file__).resolve().parents[1]
ACTOR = UUID("00000000-0000-0000-0000-0000000000aa")
EVENING = datetime(2026, 12, 2, 21, tzinfo=timezone.utc)
MORNING = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)


class Connection:
    """The ledger table as the helper sees it, including the daily trigger."""

    def __init__(self, used=0, *, admin=True, capacity=True, trigger_error=None, new_lines_used=0):
        self.used, self.admin, self.capacity, self.trigger_error = used, admin, capacity, trigger_error
        self.new_lines_used = new_lines_used
        self.rows, self.config, self.committed, self.open = {}, {}, [], None

    @asynccontextmanager
    async def transaction(self):
        self.open = {}
        try:
            yield
        except BaseException:
            self.open = None
            raise
        self.rows.update(self.open)
        self.committed.append(sorted(self.open))
        self.open = None

    async def execute(self, sql, *args):
        if sql.startswith("select set_config"):
            self.config[sql.split("'")[1]] = args[0]
        elif sql is ledger.OPEN_SQL:
            assert self.config["tcg.user_id"] == str(args[1])
            self.open[args[0]] = {"status": "RUNNING", "requests": 0, "actor": args[1], "report": json.loads(args[2])}
        else:
            assert sql is ledger.CLOSE_SQL
            self.open[args[0]]["status"] = "COMPLETE"

    async def fetchval(self, sql, *args):
        if sql is ledger.USED_TODAY_SQL:
            return self.used
        if sql is ledger.NEW_LINES_USED_TODAY_SQL:
            assert list(args[0]) == sorted(ledger.NEW_LINE_JOBS)
            return self.new_lines_used
        assert sql is ledger.RESERVE_SQL
        if self.trigger_error:
            raise self.trigger_error
        row = self.open[args[0]]
        assert row["status"] == "RUNNING"
        row["requests"] += 1
        return row["requests"]


@pytest.fixture(autouse=True)
def database_rules(monkeypatch):
    async def admin(connection):
        if not connection.admin:
            raise PermissionError("Platform administrator access required")

    async def capacity(connection):
        return SimpleNamespace(refresh_allowed=connection.capacity, reason="DATABASE_CAPACITY_URGENT")

    monkeypatch.setattr(ledger, "require_platform_admin", admin)
    monkeypatch.setattr(ledger, "check_database_capacity", capacity)
    yield
    ledger.use_pool(None)


def run(coroutine):
    return asyncio.run(coroutine)


def refused(coroutine):
    with pytest.raises(ledger.LedgerRefused) as error:
        run(coroutine)
    return error.value.code


@pytest.mark.parametrize("job", sorted(ledger.JOBS))
def test_a_reserved_call_writes_one_finished_run_row_of_its_own_kind(job):
    connection = Connection(used=1200)
    run_id = run(ledger.reserve_on(connection, ACTOR, job, now=MORNING))
    assert connection.rows == {run_id: {"status": "COMPLETE", "requests": 1, "actor": ACTOR,
                                        "report": {"version": 1, "job": job, "requests": 1}}}
    # Opened, charged and closed in one transaction, committed before return.
    assert connection.committed == [[run_id]]
    assert connection.config["tcg.user_id"] == str(ACTOR)


@pytest.mark.parametrize("used,now,code", [
    (MAX_DAILY, EVENING, "DAILY_BROWSE_BUDGET_EXHAUSTED"),
    (MAX_DAILY + 7, MORNING, "DAILY_BROWSE_BUDGET_EXHAUSTED"),
    # Before 20:00 UTC the last 900 calls are kept for asked-for cards.
    (MAX_DAILY - 900, MORNING, "HELD_FOR_ASKED_FOR"),
    (MAX_DAILY - 1, MORNING, "HELD_FOR_ASKED_FOR"),
])
def test_a_call_is_refused_when_the_day_is_spent_or_held_back(used, now, code):
    connection = Connection(used=used)
    assert refused(ledger.reserve_on(connection, ACTOR, ledger.BOOK_JOB, now=now)) == code
    assert connection.rows == {} and connection.committed == []


def test_the_last_calls_of_the_day_are_open_to_everyone_after_20_utc():
    connection = Connection(used=MAX_DAILY - 1)
    run(ledger.reserve_on(connection, ACTOR, ledger.MARKET_ADAPTER_JOB, now=EVENING))
    assert len(connection.rows) == 1
    assert run(ledger.reserve_on(Connection(used=MAX_DAILY - 901), ACTOR, ledger.BOOK_JOB, now=MORNING))


@pytest.mark.parametrize("connection,actor,job,code", [
    (Connection(trigger_error=RuntimeError("ASKING_DAILY_REQUEST_BUDGET_EXHAUSTED")), ACTOR,
     ledger.BOOK_JOB, "LEDGER_UNAVAILABLE"),
    (Connection(admin=False), ACTOR, ledger.BOOK_JOB, "LEDGER_UNAVAILABLE"),
    (Connection(capacity=False), ACTOR, ledger.BOOK_JOB, "DATABASE_CAPACITY_URGENT"),
    (Connection(), "not-a-user", ledger.BOOK_JOB, "LEDGER_NOT_CONFIGURED"),
    (Connection(), None, ledger.BOOK_JOB, "LEDGER_NOT_CONFIGURED"),
    (Connection(), ACTOR, "SOMETHING_ELSE", "UNKNOWN_LEDGER_JOB"),
])
def test_anything_that_stops_the_charge_refuses_the_call_and_leaves_no_row(connection, actor, job, code):
    assert refused(ledger.reserve_on(connection, actor, job, now=EVENING)) == code
    assert connection.rows == {} and connection.committed == []


class Pool:
    def __init__(self, connection=None, error=None):
        self.connection, self.error, self.acquired = connection, error, 0

    @asynccontextmanager
    async def _acquire(self):
        self.acquired += 1
        if self.error:
            raise self.error
        yield self.connection

    def acquire(self):
        return self._acquire()


def test_the_hook_refuses_without_an_actor_or_a_database_and_fails_closed_on_errors():
    assert refused(ledger.ledger_hook(ledger.BOOK_JOB, None, pool=Pool(Connection()))()) == "LEDGER_NOT_CONFIGURED"
    assert refused(ledger.ledger_hook(ledger.BOOK_JOB, "", pool=Pool(Connection()))()) == "LEDGER_NOT_CONFIGURED"
    assert refused(ledger.ledger_hook(ledger.BOOK_JOB, ACTOR)()) == "LEDGER_NOT_CONFIGURED"
    broken = Pool(error=ConnectionError("database down"))
    assert refused(ledger.ledger_hook(ledger.BOOK_JOB, ACTOR, pool=broken)()) == "LEDGER_UNAVAILABLE"


def test_the_hook_uses_the_registered_pool_or_a_given_connection():
    connection = Connection()
    pool = Pool(connection)
    ledger.use_pool(pool)
    run(ledger.ledger_hook(ledger.BOOK_JOB, ACTOR, clock=lambda: EVENING)())
    assert pool.acquired == 1 and len(connection.rows) == 1
    direct = Connection()
    run(ledger.ledger_hook(ledger.UK_EU_PROBE_JOB, ACTOR, connection=direct, clock=lambda: EVENING)())
    assert pool.acquired == 1 and len(direct.rows) == 1
    ledger.use_pool(None)
    assert refused(ledger.ledger_hook(ledger.BOOK_JOB, ACTOR)()) == "LEDGER_NOT_CONFIGURED"


# The real client: a refused reservation means no HTTP request at all.

class NoNetwork:
    def __init__(self, *args, **kwargs):
        raise AssertionError("eBay was called without a ledger reservation")


class OneAnswer:
    calls = 0

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        return False

    async def get(self, url, **kwargs):
        type(self).calls += 1
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {"itemSummaries": []})


def real_client(hook):
    client = EbayOfficialClient(client_id="id", client_secret="secret", before_browse_request=hook)
    client._access_token, client._token_expires_at = "token", float("inf")
    return client


def test_the_official_client_reserves_before_every_browse_request(monkeypatch):
    spent = Connection(used=MAX_DAILY)
    client = real_client(ledger.ledger_hook(ledger.MARKET_ADAPTER_JOB, ACTOR, connection=spent,
                                            clock=lambda: EVENING))
    monkeypatch.setattr(official.httpx, "AsyncClient", NoNetwork)
    for call in (client.search_items(query="Charizard"), client.get_item("v1|123456789012|0"),
                 client.get_items(["v1|123456789012|0"])):
        assert refused(call) == "DAILY_BROWSE_BUDGET_EXHAUSTED"
    assert spent.rows == {}

    room = Connection(used=10)
    client = real_client(ledger.ledger_hook(ledger.MARKET_ADAPTER_JOB, ACTOR, connection=room,
                                            clock=lambda: EVENING))
    OneAnswer.calls = 0
    monkeypatch.setattr(official.httpx, "AsyncClient", OneAnswer)
    run(client.search_items(query="Charizard"))
    assert OneAnswer.calls == 1 and len(room.rows) == 1
    assert next(iter(room.rows.values()))["report"]["job"] == ledger.MARKET_ADAPTER_JOB


def settings(**changes):
    values = dict(ebay_client_id="id", ebay_client_secret="secret", ebay_marketplace_id="EBAY_GB",
                  parse_api_key=None, cardtrader_api_token=None,
                  catalogue_maintenance_actor_user_id=str(ACTOR), book_ebay_context_daily_call_limit=500)
    values.update(changes)
    return SimpleNamespace(**values)


SPEC = json.dumps({"query": "Charizard 4/102", "required_title_terms": ["Charizard"]})


def with_token(client):
    client._access_token, client._token_expires_at = "token", float("inf")
    return client


@pytest.mark.parametrize("used,actor,pooled", [(MAX_DAILY, str(ACTOR), True), (0, None, True),
                                              (0, str(ACTOR), False)])
def test_the_market_adapter_makes_no_call_it_cannot_reserve(monkeypatch, used, actor, pooled):
    monkeypatch.setattr(official.httpx, "AsyncClient", NoNetwork)
    market_adapter_config.configure_market_adapters(settings(catalogue_maintenance_actor_user_id=actor))
    if pooled:
        ledger.use_pool(Pool(Connection(used=used)))
    adapter = get_adapter("EBAY")
    with_token(adapter._client)
    with pytest.raises(ledger.LedgerRefused):
        run(adapter.fetch_observations(catalogue_id="c", source_product_id=SPEC,
                                       source_variant_id=None))


def test_the_market_adapter_charges_its_own_kind_of_run_row(monkeypatch):
    connection = Connection(used=5)
    OneAnswer.calls = 0
    monkeypatch.setattr(official.httpx, "AsyncClient", OneAnswer)
    market_adapter_config.configure_market_adapters(settings())
    ledger.use_pool(Pool(connection))
    adapter = get_adapter("EBAY")
    with_token(adapter._client)
    monkeypatch.setattr(ledger, "datetime", SimpleNamespace(now=lambda tz: EVENING))
    assert run(adapter.fetch_observations(catalogue_id="c", source_product_id=SPEC,
                                          source_variant_id=None)) == []
    assert OneAnswer.calls == 1
    assert [row["report"]["job"] for row in connection.rows.values()] == [ledger.MARKET_ADAPTER_JOB]


@pytest.mark.parametrize("used,code", [(MAX_DAILY, "DAILY_BROWSE_BUDGET_EXHAUSTED"), (0, None)])
def test_the_provider_probe_reports_a_call_it_could_not_reserve(monkeypatch, used, code):
    connection = Connection(used=used)
    ledger.use_pool(Pool(connection))
    OneAnswer.calls = 0
    monkeypatch.setattr(official.httpx, "AsyncClient", OneAnswer)
    monkeypatch.setattr(ledger, "datetime", SimpleNamespace(now=lambda tz: EVENING))
    monkeypatch.setattr(market_provider_probe, "get_settings", lambda: settings())
    monkeypatch.setattr(market_provider_probe, "EbayOfficialClient",
                        lambda **options: with_token(EbayOfficialClient(**options)))
    monkeypatch.setattr(market_provider_probe, "SUPPORTING_PROBES", ())
    result = run(market_provider_probe.provider_probe(None))
    ebay = next(row for row in result["results"] if row["source"] == "EBAY" and "active" in row["label"])
    if code:
        assert ebay["status"] == "NOT_CALLED" and code in ebay["error"]["detail"]
        assert OneAnswer.calls == 0 and connection.rows == {}
    else:
        assert ebay["status"] in {"SUCCEEDED", "EMPTY"} and OneAnswer.calls == 1
        assert [row["report"]["job"] for row in connection.rows.values()] == [ledger.PROVIDER_PROBE_JOB]


# Book listings: off by default, their own limit kept, and the shared ledger on top.

def test_book_listings_stay_off_by_default():
    from app.settings import Settings
    assert Settings.__dataclass_fields__["book_ebay_context_enabled"].default is False


def book_service(used, *, now=EVENING, actor=str(ACTOR), limit=500):
    connection = Connection(used=used)
    service = books.service_from_settings(
        settings(catalogue_maintenance_actor_user_id=actor, book_ebay_context_daily_call_limit=limit),
        Pool(connection))
    service.ledger = ledger.ledger_hook(ledger.BOOK_JOB, actor, pool=Pool(connection), clock=lambda: now)
    return service, connection


def test_a_book_call_is_refused_when_the_day_is_spent(monkeypatch):
    monkeypatch.setattr(official.httpx, "AsyncClient", NoNetwork)
    service, connection = book_service(MAX_DAILY)
    with_token(service.client)
    with pytest.raises(books.ContextUnavailable, match="DAILY_CALL_LIMIT"):
        run(service.client.search_items(query="(9781427800022,1427800022)"))
    assert connection.rows == {}


def test_a_book_call_is_refused_without_a_ledger_or_an_actor(monkeypatch):
    monkeypatch.setattr(official.httpx, "AsyncClient", NoNetwork)
    service, connection = book_service(0, actor=None)
    with_token(service.client)
    with pytest.raises(books.ContextUnavailable, match="CALL_LEDGER_UNAVAILABLE"):
        run(service.client.search_items(query="(9781427800022,1427800022)"))
    bare = books.BookListingContextService(real_client(None))
    with pytest.raises(books.ContextUnavailable, match="CALL_LEDGER_REQUIRED"):
        run(bare.client.search_items(query="(9781427800022,1427800022)"))
    assert bare.calls_used == 0 and connection.rows == {}


def test_a_reserved_book_call_writes_its_run_row_and_keeps_its_own_limit(monkeypatch):
    OneAnswer.calls = 0
    monkeypatch.setattr(official.httpx, "AsyncClient", OneAnswer)
    service, connection = book_service(100, limit=1)
    with_token(service.client)
    run(service.client.search_items(query="(9781427800022,1427800022)"))
    assert OneAnswer.calls == 1 and service.calls_used == 1
    assert [row["report"]["job"] for row in connection.rows.values()] == [ledger.BOOK_JOB]
    # The feature's own daily limit still applies before the shared ledger is asked.
    with pytest.raises(books.ContextUnavailable, match="DAILY_CALL_LIMIT"):
        run(service.client.search_items(query="(9781427800022,1427800022)"))
    assert OneAnswer.calls == 1 and len(connection.rows) == 1


def test_the_book_service_built_from_settings_charges_the_book_job():
    service = books.service_from_settings(settings(), Pool(Connection()))
    assert service.ledger is not None and service.client._before_browse_request == service.reserve_call


# No eBay Browse caller may appear without a reservation in front of it.

CALL = re.compile(r"\.(?:search_items|get_item|get_items)\(")
RESERVES = {
    "backend/app/reference_asking_backfill.py": "await store.reserve(updated, reference)",
    "backend/app/graded_asking_schedule.py": "await store.reserve(run_id)",
    "backend/app/catalogue_asking.py": "await store.reserve(run_id)",
    "backend/app/figure_market.py": "await store.reserve(run_id)",
    "backend/app/football_listing_sweep.py": "await session.reserve()",
    "backend/app/naruto_set_sweep.py": "await session.reserve()",
    "backend/app/book_ebay_context.py": "await self.ledger()",
    "backend/app/ebay_official_adapter.py": None,  # its client is built in market_adapter_config
    "backend/app/market_adapter_config.py": "before_browse_request=ledger_hook(",
    "backend/app/market_provider_probe.py": "before_browse_request=ledger_hook(",
    "backend/scripts/probe_uk_eu_market.py": "before_browse_request=reserve",
}


def test_every_browse_caller_is_a_known_one_with_a_reservation():
    callers = set()
    for folder in ("backend/app", "backend/scripts", "scripts"):
        for path in (ROOT / folder).rglob("*.py"):
            name = path.relative_to(ROOT).as_posix()
            if name != "backend/app/ebay_official_client.py" and CALL.search(path.read_text(encoding="utf-8")):
                callers.add(name)
    assert callers == set(RESERVES) - {"backend/app/market_adapter_config.py"}, (
        "a new eBay Browse caller must reserve on the daily ledger and be listed here")
    for name, marker in RESERVES.items():
        if marker:
            assert marker in (ROOT / name).read_text(encoding="utf-8"), name
    built = [path.relative_to(ROOT).as_posix() for folder in ("backend/app", "backend/scripts", "scripts")
             for path in (ROOT / folder).rglob("*.py") if path.name != "ebay_call_ledger.py"
             and re.search(r"(?<![\w`])EbayOfficialClient\(", path.read_text(encoding="utf-8"))]
    # Every place a Browse client is built: reserving callers, or no Browse use at all.
    # book_asking.py builds the book listing service's client with the ledger's BOOK_ASKING_JOB hook.
    assert sorted(built) == [
        "backend/app/book_asking.py", "backend/app/book_ebay_context.py", "backend/app/ebay_sell_client.py",
        "backend/app/graded_asking_schedule.py", "backend/app/market_adapter_config.py",
        "backend/app/market_provider_probe.py", "backend/app/reference_asking_schedule.py",
        "backend/scripts/backfill_reference_asking.py", "backend/scripts/probe_uk_eu_market.py"]
    book_asking = (ROOT / "backend/app/book_asking.py").read_text(encoding="utf-8")
    assert "ledger_hook(BOOK_ASKING_JOB" in book_asking and "before_browse_request=service.reserve_call" in book_asking
    sell = (ROOT / "backend/app/ebay_sell_client.py").read_text(encoding="utf-8")
    assert "_application_client.application_token()" in sell and not CALL.search(sell)


def test_the_new_price_lines_share_500_calls_a_day_and_never_touch_the_rest():
    assert ledger.BOOK_ASKING_JOB in ledger.NEW_LINE_JOBS and ledger.NEW_LINE_DAILY_CAP == 500
    assert ledger.BOOK_JOB not in ledger.NEW_LINE_JOBS
    assert refused(ledger.reserve_on(Connection(used=100, new_lines_used=500), ACTOR, ledger.BOOK_ASKING_JOB,
                                     now=MORNING)) == "NEW_LINES_DAILY_CAP"
    assert run(ledger.reserve_on(Connection(used=100, new_lines_used=499), ACTOR, ledger.BOOK_ASKING_JOB, now=MORNING))
    # Other callers are not held back by the new lines' cap.
    assert run(ledger.reserve_on(Connection(used=100, new_lines_used=500), ACTOR, ledger.BOOK_JOB, now=MORNING))
