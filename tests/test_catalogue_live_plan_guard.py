"""Live SQL plan guard (catalogue_r2_live.fetch_current, 19 Dec 2026): hash joins for whole-catalogue reads."""
from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from app import catalogue_r2_live as live
from app.catalogue_browser import REFERENCE_VALUES_CTE

PAGE = "with reference_base as not materialized (select 1) select * from reference_base"


class Connection:
    def __init__(self, fail=False):
        self.calls, self.fail, self.rolled_back, self.depth = [], fail, False, 0

    @asynccontextmanager
    async def transaction(self):
        self.depth += 1
        try:
            yield
        except Exception:
            self.rolled_back = True
            raise
        finally:
            self.depth -= 1

    async def fetchrow(self, sql):
        self.calls.append(("fetchrow", sql))
        return dict(nestloop="on", mergejoin="on", jit="off")

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql, args, self.depth))

    async def fetch(self, sql, *args):
        self.calls.append(("fetch", sql, args, self.depth))
        if self.fail:
            raise RuntimeError("provider failure")
        return ["row"]


@pytest.mark.asyncio
async def test_switch_off_by_default_sends_the_one_unchanged_statement(monkeypatch):
    monkeypatch.delenv("TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED", raising=False)
    connection = Connection()
    assert await live.fetch(connection, PAGE, ["a"], None) == ["row"]
    assert connection.calls == [("fetch", PAGE, ("a",), 0)]


@pytest.mark.asyncio
async def test_guard_sets_local_settings_inside_a_savepoint_and_restores_them(monkeypatch):
    monkeypatch.setenv("TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED", "true")
    connection = Connection()
    assert await live.fetch(connection, PAGE, ["a"], None) == ["row"]
    kinds = [call[0] for call in connection.calls]
    assert kinds == ["fetchrow", "execute", "fetch", "execute"]
    assert "set local enable_nestloop=off" in connection.calls[1][1] and "jit=off" in connection.calls[1][1]
    assert "set session" not in connection.calls[1][1].lower()
    assert connection.calls[2] == ("fetch", PAGE, ("a",), 1)          # the same statement, inside the savepoint
    assert connection.calls[3][2] == ("on", "on", "off")              # restored to what they were
    # A retry does the same again: nothing is remembered between calls.
    assert await live.fetch(connection, PAGE, ["a"], None) == ["row"]
    assert [call[0] for call in connection.calls[4:]] == kinds


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [REFERENCE_VALUES_CTE, live.COLLECTOR_NUMBER_FILTER, live.TEXT_REFERENCE_FILTER])
async def test_bounded_searches_and_value_ranking_keep_their_index_plans(monkeypatch, marker):
    monkeypatch.setenv("TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED", "true")
    connection = Connection()
    query = PAGE + marker
    assert await live.fetch(connection, query, [], None) == ["row"]
    assert connection.calls == [("fetch", query, (), 0)]


@pytest.mark.asyncio
async def test_a_failed_statement_rolls_the_savepoint_back_and_raises(monkeypatch):
    monkeypatch.setenv("TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED", "true")
    connection = Connection(fail=True)
    with pytest.raises(RuntimeError):
        await live.fetch(connection, PAGE, [], None)
    assert connection.rolled_back                                     # set local dies with the savepoint
    assert [call[0] for call in connection.calls] == ["fetchrow", "execute", "fetch"]


@pytest.mark.asyncio
async def test_invalid_switch_value_fails_closed_to_the_unchanged_statement(monkeypatch):
    monkeypatch.setenv("TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED", "maybe")
    connection = Connection()
    await live.fetch(connection, PAGE, [], None)
    assert connection.calls == [("fetch", PAGE, (), 0)]
