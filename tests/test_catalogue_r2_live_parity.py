"""Live catalogue parity: bounded per-case budget, honest value case, fail closed.

1 Dec 2026: every hourly publication stopped because a read-only database
baseline passed its fixed 30 s limit (and the value case re-ran the same
database query a second time under the pool's 15 s limit). These tests pin
the replacement rules without a database: every case that the snapshot can
serve is still compared, a slow baseline refuses publication by name, and the
value case is compared exactly when production would use the snapshot for it.
"""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest

from app import catalogue_r2_live as live
from app import catalogue_r2_market
from app.catalogue_browser import product_query

OWNER = uuid4()
ROW = [{'value': 1}]


def baseline(**options):
    return product_query(owner_id=OWNER, limit=9, **options)[0]


VALUE_BASELINE = baseline(sort='value_desc')
BROWSE_BASELINE = baseline()
OWNED_BASELINE = baseline(owned='owned')


class Connection:
    def __init__(self, *, verified=(), slow=None, slow_error=TimeoutError, value_rows=ROW):
        self.verified = list(verified)
        self.slow = slow
        self.slow_error = slow_error
        self.value_rows = value_rows
        self.queries = []
        self.timeouts = []
        self.statement_timeouts = []

    @asynccontextmanager
    async def transaction(self, **options):
        yield

    async def fetchrow(self, sql, *args):
        return {'generation': 7}

    async def fetchval(self, sql, *args):
        return '15s'

    async def execute(self, sql, *args):
        if 'statement_timeout=' in sql:
            self.statement_timeouts.append(sql)

    async def fetch(self, sql, *args, timeout=None):
        self.queries.append(sql)
        if sql.endswith(' select key from entries'):
            return [{'key': 'k1'}]
        if 'catalogue_id::text as catalogue_id' in sql:
            return self.verified
        if sql == 'INDEXED':
            return ROW
        if sql == 'VALUE_INDEXED':
            return self.value_rows
        self.timeouts.append(timeout)
        if sql == self.slow:
            raise self.slow_error()
        return ROW


@pytest.fixture
def harness(monkeypatch):
    holder = {}

    @asynccontextmanager
    async def user_connection(pool, actor, request_id, readonly_snapshot=False):
        assert readonly_snapshot is True
        yield holder['connection']

    async def admin(connection):
        return {'owner_id': OWNER}

    async def owned(connection, owner):
        return None

    async def market_read(connection):
        return holder.get('market')

    navigation = SimpleNamespace(games=lambda: ROW, sets=lambda **kw: ROW)
    monkeypatch.setattr(live, 'user_connection', user_connection)
    monkeypatch.setattr(live, 'require_platform_admin', admin)
    monkeypatch.setattr(live, 'owned_navigation', owned)
    monkeypatch.setattr(live, 'build_navigation', lambda *a, **kw: navigation)
    monkeypatch.setattr(live, 'build_browse_index',
                        lambda *a, **kw: SimpleNamespace(entries=[{'key': 'k1'}]))
    monkeypatch.setattr(live, 'indexed_catalogue_query', lambda q, a, i, **kw: ('INDEXED', [], 'MODE'))
    monkeypatch.setattr(catalogue_r2_market, 'read', market_read)
    monkeypatch.delenv('TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED', raising=False)
    monkeypatch.delenv('TCG_R2_LIVE_PARITY_CASE_SECONDS', raising=False)
    return holder


async def run(holder, connection, *, market=None):
    holder['connection'] = connection
    holder['market'] = market
    return await live.verify(object(), uuid4(), SimpleNamespace(generation=7, rows={}))


def by_case(report):
    return {case['case']: case for case in report['cases']}


@pytest.mark.asyncio
async def test_value_page_the_snapshot_never_serves_is_not_rerun_against_itself(harness):
    connection = Connection()
    report = await run(harness, connection)
    assert report['status'] == 'MATCH'
    cases = by_case(report)
    assert list(cases) == ['games', 'sets', 'browse', 'search', 'books', 'sealed', 'owned', 'value']
    assert cases['value'] == {'case': 'value', 'compared': False, 'equal': None,
                              'delivery': 'POSTGRES_DYNAMIC_VALUE',
                              'reason': 'R2_NOT_USED_FOR_THIS_PAGE'}
    # Neither the 30 s+ whole-catalogue value query nor its duplicate runs.
    assert VALUE_BASELINE not in connection.queries
    # Every case the snapshot does serve is still compared with live SQL.
    for name in ('games', 'sets', 'browse', 'search', 'books', 'sealed', 'owned'):
        assert cases[name]['equal'] is True and cases[name]['delivery'] == 'R2'


@pytest.mark.asyncio
async def test_unfiltered_value_sort_is_refused_by_the_real_shortlist(harness, monkeypatch):
    # Even with extended browse and a market, the real indexed_value_sql
    # refuses a value sort without a system filter, exactly as fetch() does.
    monkeypatch.setenv('TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED', 'true')
    connection = Connection()
    report = await run(harness, connection, market=SimpleNamespace(generation=1))
    assert by_case(report)['value']['compared'] is False
    assert VALUE_BASELINE not in connection.queries


@pytest.mark.asyncio
async def test_value_page_the_snapshot_serves_is_compared_with_live_sql(harness, monkeypatch):
    monkeypatch.setenv('TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED', 'true')
    calls = []

    def shortlist(query, args, index, *, filter_system, market):
        calls.append((query, filter_system, market))
        return 'VALUE_INDEXED', []

    monkeypatch.setattr(live, 'indexed_value_sql', shortlist)
    market = SimpleNamespace(generation=42)
    connection = Connection()
    report = await run(harness, connection, market=market)
    assert report['status'] == 'MATCH'
    value = by_case(report)['value']
    assert value['equal'] is True and value['delivery'] == 'R2'
    assert value['r2_market_generation'] == 42
    assert calls == [(VALUE_BASELINE, True, market)]
    assert connection.queries.index(VALUE_BASELINE) < connection.queries.index('VALUE_INDEXED')


@pytest.mark.asyncio
async def test_value_difference_still_refuses_publication(harness, monkeypatch):
    monkeypatch.setenv('TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED', 'true')
    monkeypatch.setattr(live, 'indexed_value_sql', lambda *a, **kw: ('VALUE_INDEXED', []))
    report = await run(harness, Connection(value_rows=[{'value': 2}]), market=SimpleNamespace(generation=1))
    assert report['status'] == 'MISMATCH'
    assert by_case(report)['value']['equal'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('extended,market,verified', [
    (False, SimpleNamespace(generation=1), ()),                       # extended browse off
    (True, None, ()),                            # no current market generation
    (True, SimpleNamespace(generation=1), [{'match_status': 'VERIFIED'}]),  # verified links bypass R2
], ids=['extended-off', 'no-market', 'verified-links'])
async def test_value_case_follows_the_same_gates_as_fetch(harness, monkeypatch, extended, market, verified):
    if extended:
        monkeypatch.setenv('TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED', 'true')
    monkeypatch.setattr(live, 'indexed_value_sql',
                        lambda *a, **kw: pytest.fail('shortlist must not be consulted'))
    connection = Connection(verified=verified)
    report = await run(harness, connection, market=market)
    assert by_case(report)['value']['compared'] is False
    assert VALUE_BASELINE not in connection.queries


@pytest.mark.asyncio
@pytest.mark.parametrize('slow,error', [
    (BROWSE_BASELINE, TimeoutError),                 # client-side budget
    (OWNED_BASELINE, asyncpg.QueryCanceledError),    # server statement_timeout
], ids=['browse-client-timeout', 'owned-statement-timeout'])
async def test_slow_baseline_fails_closed_and_names_the_case(harness, caplog, slow, error):
    connection = Connection(slow=slow, slow_error=error)
    report = await run(harness, connection)
    name = 'browse' if slow == BROWSE_BASELINE else 'owned'
    assert report['status'] == 'PARITY_TIMEOUT'
    assert report['case'] == name and report['equal'] is None
    assert report['budget_seconds'] == 60
    assert name not in by_case(report)
    # Nothing after the slow case runs; the publication stops there.
    assert connection.queries[-1] == slow
    assert f'CATALOGUE_R2_LIVE_PARITY_TIMEOUT case={name} budget_seconds=60' in caplog.text


@pytest.mark.asyncio
async def test_budget_bounds_every_baseline_on_both_sides(harness, monkeypatch):
    monkeypatch.setenv('TCG_R2_LIVE_PARITY_CASE_SECONDS', '90')
    connection = Connection()
    await run(harness, connection)
    assert connection.timeouts and set(connection.timeouts) == {90}
    assert set(connection.statement_timeouts) == {"set local statement_timeout='90s'"}


@pytest.mark.parametrize('value,expected', [
    (None, 60), ('45', 45), ('120', 120), ('121', 60), ('9', 60), ('0', 60), ('soon', 60)])
def test_parity_budget_setting_is_bounded(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv('TCG_R2_LIVE_PARITY_CASE_SECONDS', raising=False)
    else:
        monkeypatch.setenv('TCG_R2_LIVE_PARITY_CASE_SECONDS', value)
    assert live.parity_case_seconds() == expected


@pytest.mark.asyncio
async def test_source_change_before_parity_still_stops_without_queries(harness):
    class Changed(Connection):
        async def fetchrow(self, sql, *args):
            return {'generation': 8}
    connection = Changed()
    report = await run(harness, connection)
    assert report == {'status': 'SOURCE_CHANGED', 'equal': None}
    assert connection.queries == []
