"""Plan 17 WP-A: a search can never run a whole-catalogue query again.

On 29 Nov 2026 the scanner's manual search sent a text query for every
half-typed card number ("Eb", "Eb0", "Eb01-0" ...). Each fell through to the
snapshot path that ships all 70k reference cards as one parameter; five timed
out in 30 s and the production database restarted mid-test.
"""
from __future__ import annotations

import subprocess
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
from fastapi import HTTPException

from app import catalogue_browser
from app import catalogue_r2_live as live
from app.catalogue_browser import (HINT_FULL_NUMBER, HINT_MORE_LETTERS, product_query,
                                   retry_broken_catalogue_read, search_hint)

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "app" / "static"
OWNER = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


@pytest.mark.parametrize("q,expected", [
    ("Eb", HINT_MORE_LETTERS), ("Eb0", HINT_FULL_NUMBER), ("Eb01", HINT_FULL_NUMBER),
    ("Eb01-", HINT_FULL_NUMBER), ("Eb01-0", HINT_FULL_NUMBER), ("Eb01-00", HINT_FULL_NUMBER),
    ("OP15", HINT_FULL_NUMBER), ("fb05-03", HINT_FULL_NUMBER), ("P-0", HINT_FULL_NUMBER),
    ("N", HINT_MORE_LETTERS), ("ve", HINT_MORE_LETTERS), ("' %", HINT_MORE_LETTERS),
    ("Eb01-003", None), ("eb01 003", None), ("FB05-039", None), ("OP15024", None), ("P-001", None),
    ("020/108", None), ("020", None), ("TG12/TG30", None), ("151", None),
    ("veg", None), ("Vegeta", None), ("Luffy OP15", None), ("sv3", None), ("", None), ("   ", None),
])
def test_incomplete_queries_get_a_hint_and_complete_ones_run(q, expected):
    assert search_hint(q) == expected


@pytest.mark.parametrize("q", ["020/108", "020", "TG12/TG30", "151"])
def test_plain_printed_numbers_use_the_indexed_number_key(q):
    query, params = product_query(owner_id=OWNER, q=q, product_type="CARD")
    assert live.COLLECTOR_NUMBER_FILTER in query
    assert "r.number_key like" in query
    assert catalogue_browser.collector_key(q) in params
    # The number is bound, never interpolated.
    assert q not in query


def test_plain_number_keys_match_how_reference_cards_are_keyed():
    assert catalogue_browser.collector_key("020/108") == "20:/:108"
    assert catalogue_browser.collector_key("020") == "20"  # prefix of 20:/:108 via like key||':/:%'


def test_default_name_query_text_is_unchanged_for_the_r2_indexed_browse():
    query, _ = product_query(owner_id=OWNER, q="Vegeta", product_type="CARD")
    assert query.startswith(catalogue_browser.SOURCE_CTE)
    assert live.TEXT_REFERENCE_FILTER not in query


@pytest.mark.parametrize("q", ["Vegeta", "Kid Killer", "Luffy OP15", "o'brien 50%_"])
def test_bounded_name_query_filters_reference_cards_before_the_joins(q):
    query, params = product_query(owner_id=OWNER, q=q, product_type="CARD", bound_reference_text=True)
    assert live.TEXT_REFERENCE_FILTER in query
    base = query[:query.index("), links as (")]
    assert live.TEXT_REFERENCE_FILTER in base, "the filter must sit inside reference_base"
    assert q.split() in params and q not in query  # terms are bound literals


def test_bounded_form_is_only_for_name_searches():
    for q in ("EB01-003", "020/108", ""):
        query, _ = product_query(owner_id=OWNER, q=q, product_type="CARD", bound_reference_text=True)
        assert live.TEXT_REFERENCE_FILTER not in query


class Connection:
    def __init__(self):
        self.fetched = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetch(self, sql, *args):
        self.fetched.append((sql, args))
        return [{"key": "r:1"}]

    async def fetchval(self, sql, *args):
        return True  # verified provider links exist: the indexed shortcut is refused

    async def fetchrow(self, sql, *args):
        return {"nestloop": "on", "mergejoin": "on", "jit": "on"}

    async def execute(self, sql, *args):
        raise AssertionError("planner settings are only changed for the snapshot path")


class Snapshot:
    generation = 1

    def sql(self, query, params, **scope):
        raise AssertionError("A search must never ship the whole catalogue snapshot")


@pytest.mark.asyncio
async def test_name_search_falls_back_to_bounded_live_sql_not_the_snapshot(monkeypatch):
    monkeypatch.setattr(live, "navigation_enabled", lambda: False)
    monkeypatch.setattr(live, "indexed_browse_enabled", lambda: True)
    monkeypatch.setattr(live, "extended_browse_enabled", lambda: True)
    query, params = product_query(owner_id=OWNER, q="Vegeta", product_type="CARD")
    bounded = product_query(owner_id=OWNER, q="Vegeta", product_type="CARD", bound_reference_text=True)
    connection = Connection()
    rows = await live.fetch(connection, query, params, Snapshot(), bounded=bounded)
    assert rows == [{"key": "r:1"}]
    assert connection.fetched == [(bounded[0], tuple(bounded[1]))]


@pytest.mark.asyncio
async def test_bounded_marker_alone_keeps_fetch_snapshot_on_live_sql():
    bounded, params = product_query(owner_id=OWNER, q="Vegeta", product_type="CARD", bound_reference_text=True)
    connection = Connection()
    assert await live.fetch_snapshot(connection, bounded, params, Snapshot()) == [{"key": "r:1"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError("slow"), asyncpg.QueryCanceledError("statement timeout")])
async def test_a_slow_search_is_answered_503_once_and_never_retried(error):
    calls = []

    @retry_broken_catalogue_read
    async def read():
        calls.append(1)
        raise error

    with pytest.raises(HTTPException) as caught:
        await read()
    assert caught.value.status_code == 503 and caught.value.headers == {"Retry-After": "5"}
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_broken_connection_is_still_retried_once():
    calls = []

    @retry_broken_catalogue_read
    async def read():
        calls.append(1)
        if len(calls) == 1:
            raise asyncpg.InterfaceError("connection is closed")
        return "ok"

    assert await read() == "ok" and len(calls) == 2


def test_endpoint_answers_a_hint_before_opening_a_connection():
    source = (ROOT / "backend" / "app" / "catalogue_browser.py").read_text(encoding="utf-8")
    body = source[source.index("async def products("):]
    assert body.index("hint = search_hint(q)") < body.index("async with user_connection(")
    assert '"search_hint": hint' in body
    assert "bounded=bounded" in body


def test_phone_search_waits_for_a_full_number_and_never_hangs():
    js = (STATIC / "scanner-flow.js").read_text(encoding="utf-8")
    subprocess.run(["node", "--check", str(STATIC / "scanner-flow.js")], check=True)
    assert "SEARCH_DEBOUNCE_MS = 400" in js and "SEARCH_TIMEOUT_MS = 8000" in js
    assert "const hint = searchHint(state.query);" in js
    assert ", 180);" not in js[js.index("openSearch()"):js.index("searchFilters()")]
    assert "timedOut = true; controller.abort();" in js and '"Try again"' in js
    assert "data.search_hint ||" in js
    browser = (STATIC / "catalogue-browser.js").read_text(encoding="utf-8")
    assert "data.search_hint||" in browser


def test_phone_hint_rules_match_the_server():
    script = r"""
const fs=require('fs');const src=fs.readFileSync(process.argv[1],'utf8');
const start=src.indexOf('const SEARCH_DEBOUNCE_MS'),end=src.indexOf('const button = (label');
const searchHint=new Function(src.slice(start,end)+';return searchHint;')();
const cases=JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(q=>searchHint(q))));
"""
    cases = ["Eb", "Eb0", "Eb01-00", "Eb01-003", "FB05-039", "OP15", "020/108", "020", "ve", "veg",
             "Luffy OP15", "sv3", "N", "", "P-001", "TG12/TG30"]
    import json
    out = subprocess.run(["node", "-e", script, str(STATIC / "scanner-flow.js"), json.dumps(cases)],
                         check=True, capture_output=True, text=True).stdout
    assert json.loads(out) == [search_hint(q) or "" for q in cases]


def test_a_bounded_name_search_computes_its_reference_cards_once():
    """5 Dec 2026: "Luffy" across all games took 8.0 s with the inlined CTE; materialized, 298 ms."""
    from uuid import UUID
    from app.catalogue_browser import product_query
    options = dict(owner_id=UUID(int=1), q="Luffy", system_code="", language="", category="", set_id="",
                   provider=None, product_type="CARD", owned="all", sort="newest", keys=None, limit=30, offset=0,
                   shared_prices={})
    bounded, _ = product_query(**options, bound_reference_text=True)
    assert bounded.startswith("\nwith reference_base as materialized (") and "/*bounded-text*/" in bounded
    plain, _ = product_query(**options)
    assert plain.startswith("\nwith reference_base as not materialized (")     # every other page keeps pushdown
    number, _ = product_query(**{**options, "q": "OP15-024"}, bound_reference_text=True)
    assert "as not materialized (" in number or "/*bounded-text*/" in number
