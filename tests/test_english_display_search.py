"""Typing an English name finds Japanese printings (owner decision 19 Dec 2026: "typing an English
name like Charizard won't find the Japanese card yet ... It should still come up").

The stored Japanese text stays searchable exactly as before; English matches are only ADDED. Switch
off, tables missing or a failed read: every search query is the one it was before. The published R2
index is never asked to answer an English match it cannot see: such a query no longer has the shape
its shortcut recognises, so it runs as the bounded live SQL (database and index logic stay identical;
tests/english_display_postgres.py runs the SQL on PostgreSQL).
"""
from __future__ import annotations

import asyncio
import re
import uuid
from datetime import date

import pytest

from app import catalogue_browser, english_display as ed
from app import catalogue_r2_live as live
from app.catalogue_browser import product_query
from app.catalogue_r2_browse import build_browse_index, indexed_catalogue_query

OWNER = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
KEYS = ["r:" + "a" * 32, "r:" + "b" * 32]


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(ed, "_missing_until", 0.0)


class Conn:
    def __init__(self, rows=None, fail=False):
        self.rows, self.fail, self.calls = rows or [], fail, []

    def transaction(self):
        conn = self

        class Tx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False
        return Tx()

    async def fetch(self, sql, *params):
        self.calls.append((sql, params))
        if self.fail:
            raise RuntimeError("relation tcg.reference_display_text does not exist")
        return self.rows


# --- the English matches --------------------------------------------------------------------------

def test_switch_off_reads_nothing_and_adds_nothing(monkeypatch):
    monkeypatch.delenv(ed.DISPLAY_FLAG, raising=False)
    conn = Conn([{"key": KEYS[0], "exact": True}])
    assert asyncio.run(ed.search_keys(conn, "Charizard")) == ([], [])
    assert asyncio.run(ed.catalogue_search_ids(conn, "Charizard")) == ([], [])
    assert asyncio.run(ed.tables_ready(conn)) is False
    assert conn.calls == []


def test_switch_on_finds_keys_with_literal_terms(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    conn = Conn([{"key": KEYS[0], "exact": True}, {"key": KEYS[1], "exact": False}])
    assert asyncio.run(ed.search_keys(conn, "  Charizard   ex ")) == (KEYS, KEYS[:1])
    sql, params = conn.calls[0]
    assert sql == ed.SEARCH_KEYS_SQL
    assert params == (["Charizard", "ex"], ["%Charizard%", "%ex%"], "Charizard ex", ed.SEARCH_KEYS_LIMIT)
    # % and _ typed by a person are literal, never wildcards
    asyncio.run(ed.search_keys(conn, "100%_x"))
    assert conn.calls[-1][1][1] == ["%100\\%\\_x%"]


def test_missing_table_or_failed_read_adds_nothing_and_is_remembered(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    conn = Conn(fail=True)
    assert asyncio.run(ed.search_keys(conn, "Charizard")) == ([], [])
    calls = len(conn.calls)
    assert asyncio.run(ed.catalogue_search_ids(conn, "Charizard")) == ([], [])
    assert asyncio.run(ed.tables_ready(conn)) is False
    assert len(conn.calls) == calls          # not asked again for a few minutes


def test_search_sql_reads_only_current_text_and_released_sets():
    for sql in (ed.SEARCH_KEYS_SQL, ed.CATALOGUE_SEARCH_SQL):
        assert "r.name=d.source_name" in sql and "d.name_en ilike any($2::text[])" in sql
        assert "unnest($1::text[])" in sql and "limit $4" in sql
    assert "s.release_date is null or s.release_date<=current_date" in ed.SEARCH_KEYS_SQL
    # the entry key is built exactly as the catalogue builds it
    assert "'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id))" in ed.SEARCH_KEYS_SQL
    assert "'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id))" in catalogue_browser.SOURCE_CTE
    # a catalogue card with two verified links is never matched (the rule of the display lookup)
    assert ")=1" in ed.CATALOGUE_SEARCH_SQL
    assert "d.source_name" in ed.reference_match_sql("c", "$1") and "c.name" in ed.reference_match_sql("c", "$1")


# --- catalogue browser ------------------------------------------------------------------------------

def test_without_english_keys_the_query_is_exactly_todays():
    for options in (dict(q="Charizard"), dict(q="Charizard ex", system_code="POKEMON_TCG"), dict(q="OP01-001")):
        assert product_query(owner_id=OWNER, **options) == product_query(owner_id=OWNER, **options, english_keys=[],
                                                                          english_exact_keys=[])
        assert product_query(owner_id=OWNER, **options) == product_query(owner_id=OWNER, **options, english_keys=None)


def test_english_keys_are_added_to_the_text_search_and_ranked_as_exact_names():
    query, params = product_query(owner_id=OWNER, q="Charizard", english_keys=KEYS, english_exact_keys=KEYS[:1])
    index = params.index(KEYS) + 1
    assert f"or e.key=any(${index}::text[])" in query
    exact = params.index(KEYS[:1]) + 1
    assert re.search(rf"when lower\(e\.name\)=\$\d+ then 1 when e\.key=any\(\${exact}::text\[\]\) then 1 else 2 end", query)
    # the Japanese text is still searched exactly as before
    assert "strpos(lower(concat_ws(' ',e.name,e.set_name" in query
    bounded, bounded_params = product_query(owner_id=OWNER, q="Charizard", english_keys=KEYS, bound_reference_text=True)
    assert live.TEXT_REFERENCE_FILTER in bounded
    i = bounded_params.index(KEYS) + 1
    assert f"'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id))=any(${i}::text[])" in bounded


def test_a_number_search_never_carries_english_keys():
    plain = product_query(owner_id=OWNER, q="OP01-001")
    assert product_query(owner_id=OWNER, q="OP01-001", english_keys=KEYS, english_exact_keys=KEYS) == plain
    plain = product_query(owner_id=OWNER, q="020/108")
    assert product_query(owner_id=OWNER, q="020/108", english_keys=KEYS, english_exact_keys=KEYS) == plain


def fixture():
    return dict(
        reference_sets=[dict(provider="TCGdex", system_code="POKEMON_TCG", language="Japanese", set_id="SV2a",
                             name="ポケモンカード151", release_date="2023-06-16")],
        reference_cards=[dict(provider="TCGdex", system_code="POKEMON_TCG", language="Japanese", set_id="SV2a",
                              provider_id="SV2a-006", name="リザードンex", card_number="006/165", rarity="RR",
                              image_url=None, source_url=None)],
        reference_sealed_products=[], catalogue_products=[], catalogue_product_profiles=[])


def test_index_parity_unchanged_and_english_queries_leave_the_index_shortcut():
    idx = build_browse_index(fixture(), today=date(2026, 12, 19))
    # Japanese text: the published index still answers, as before.
    query, params = product_query(owner_id=OWNER, q="リザードンex", limit=9)
    with pytest.raises(ValueError):  # non-ASCII text was never an index shortcut; unchanged
        indexed_catalogue_query(query, params, idx)
    # An English search with no Japanese match keeps today's shape and the index shortcut.
    query, params = product_query(owner_id=OWNER, q="Charizard", limit=9)
    assert indexed_catalogue_query(query, params, idx)[2] == "SEARCH_TEXT"
    # With English matches the shape changes: the index cannot see them, so it refuses (the live
    # bounded SQL answers, with both the Japanese text and the English matches).
    query, params = product_query(owner_id=OWNER, q="Charizard", limit=9, english_keys=KEYS, english_exact_keys=KEYS)
    with pytest.raises(ValueError):
        indexed_catalogue_query(query, params, idx)
    query, params = product_query(owner_id=OWNER, q="Charizard", system_code="POKEMON_TCG", limit=9,
                                  english_keys=KEYS)
    with pytest.raises(ValueError):
        indexed_catalogue_query(query, params, idx)
    # The parity check publishes with the unchanged query, so publication is unaffected.
    assert "english_keys" not in live.verify.__code__.co_names


# --- library, scanner, collection, mobile ----------------------------------------------------------

def test_library_search_sql_is_todays_when_english_is_off():
    from app import reference_library
    off = reference_library.LIBRARY_CARDS_SQL.replace("/*english*/", "")
    assert "name ilike '%' || $3 || '%' or number_key=$4)" in off
    on = reference_library.LIBRARY_CARDS_SQL.replace("/*english*/", " or " + ed.reference_match_sql("c", "'%' || $3 || '%'"))
    assert "tcg.reference_display_text d where d.name_en ilike '%' || $3 || '%'" in on


def test_scanner_collection_and_mobile_searches_take_english_matches():
    import inspect
    from app import api, inventory_intake, owner_portal_api
    for module, needles in ((owner_portal_api, ["catalogue_search_ids", "reference_match_sql", "/*english*/"]),
                            (inventory_intake, ["catalogue_search_ids", "p.id = any($5::uuid[])"]),
                            (api, ["catalogue_search_ids"])):
        source = inspect.getsource(module)
        assert all(needle in source for needle in needles), module.__name__
