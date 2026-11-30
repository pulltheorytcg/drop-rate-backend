"""Plan 20 WP-A: the owner home computes the reference portfolio once per load.

/owner/overview and /owner/insights arrive together and both need the same
portfolio. Concurrent callers for the same owner and signed-in user share one
computation; nothing is kept after it finishes.
"""
import asyncio
from pathlib import Path

import pytest

from app import inventory_reference_values as values

ROOT = Path(__file__).resolve().parents[1]


class Calls:
    def __init__(self, *, fail=False, delay=0.05):
        self.count = 0
        self.fail = fail
        self.delay = delay
        self.release = asyncio.Event()

    async def __call__(self, connection, owner_ids):
        self.count += 1
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("database unavailable")
        return [{"id": f"{owner_ids[0]}-{self.count}", "market_value_minor": 100, "reference_value": {"status": "AVAILABLE"}}]


@pytest.fixture(autouse=True)
def _clean():
    values._PORTFOLIO_IN_FLIGHT.clear()
    yield
    assert values._PORTFOLIO_IN_FLIGHT == {}, "No entry may outlive its computation"


def run(coro):
    return asyncio.run(coro)


def test_concurrent_overview_and_insights_compute_once(monkeypatch):
    calls = Calls()
    monkeypatch.setattr(values, "reference_portfolio", calls)

    async def page_load():
        return await asyncio.gather(values.shared_owner_portfolio("conn-a", "owner", "user"),
                                    values.shared_owner_portfolio("conn-b", "owner", "user"))

    first, second = run(page_load())
    assert calls.count == 1
    assert first == second


def test_each_caller_gets_its_own_copy(monkeypatch):
    monkeypatch.setattr(values, "reference_portfolio", Calls())

    async def page_load():
        first_task = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        second_task = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        first = await first_task
        # Insights annotates its items straight away; overview must not see it.
        first[0]["inventory_id"] = "changed"
        first[0]["reference_value"]["status"] = "CHANGED"
        return first, await second_task

    first, second = run(page_load())
    assert "inventory_id" not in second[0]
    assert second[0]["reference_value"]["status"] == "AVAILABLE"


def test_next_load_recomputes_fresh_values(monkeypatch):
    calls = Calls()
    monkeypatch.setattr(values, "reference_portfolio", calls)
    first = run(values.shared_owner_portfolio("c", "owner", "user"))
    second = run(values.shared_owner_portfolio("c", "owner", "user"))
    assert calls.count == 2
    assert first[0]["id"] != second[0]["id"]


def test_different_owner_or_user_is_never_shared(monkeypatch):
    calls = Calls()
    monkeypatch.setattr(values, "reference_portfolio", calls)

    async def load():
        return await asyncio.gather(values.shared_owner_portfolio("c", "owner-a", "user-1"),
                                    values.shared_owner_portfolio("c", "owner-b", "user-1"),
                                    values.shared_owner_portfolio("c", "owner-a", "user-2"))

    results = run(load())
    assert calls.count == 3
    assert results[0][0]["id"].startswith("owner-a") and results[1][0]["id"].startswith("owner-b")


def test_failure_is_raised_to_the_first_caller_and_waiter_recomputes(monkeypatch):
    calls = Calls(fail=True)
    monkeypatch.setattr(values, "reference_portfolio", calls)

    async def load():
        first = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        await asyncio.sleep(0)
        second = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        return await asyncio.gather(first, second, return_exceptions=True)

    first, second = run(load())
    assert isinstance(first, RuntimeError) and str(first) == "database unavailable"
    # The waiter computed on its own connection rather than reusing a failure.
    assert isinstance(second, RuntimeError) and str(second) == "database unavailable"
    assert calls.count == 2


def test_cancelled_first_request_does_not_break_the_waiter(monkeypatch):
    calls = Calls(delay=0.2)
    monkeypatch.setattr(values, "reference_portfolio", calls)

    async def load():
        first = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        await asyncio.sleep(0.01)
        first.cancel()
        result = await second
        with pytest.raises(asyncio.CancelledError):
            await first
        return result

    result = run(load())
    assert result and result[0]["market_value_minor"] == 100
    assert calls.count == 2


def test_cancelled_waiter_does_not_cancel_the_shared_work(monkeypatch):
    calls = Calls(delay=0.1)
    monkeypatch.setattr(values, "reference_portfolio", calls)

    async def load():
        first = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(values.shared_owner_portfolio("c", "owner", "user"))
        await asyncio.sleep(0.01)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        return await first

    assert run(load())[0]["market_value_minor"] == 100
    assert calls.count == 1


def test_home_endpoints_use_the_shared_portfolio_for_the_signed_in_owner():
    source = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    for start, end in (('@router.get("/overview")', '@router.get("/insights")'),
                       ('@router.get("/insights")', '@router.get("/channels")')):
        block = source[source.index(start):source.index(end)]
        assert 'owner_id = access["owner_id"]' in block
        assert "shared_owner_portfolio(connection, owner_id, user.user_id)" in block
        assert "reference_portfolio(" not in block.replace("shared_owner_portfolio(", "")


def test_out_of_date_values_are_reported_separately_and_never_totalled():
    items = [
        {"market_value_minor": 500, "reference_value": {"status": "AVAILABLE"}},
        {"market_value_minor": 37, "reference_value": {"status": "REFERENCE_ESTIMATE"}},
        {"market_value_minor": None, "reference_value": {"status": "STALE", "last_known_minor": 4546}},
        {"market_value_minor": None, "reference_value": {"status": "STALE", "last_known_minor": 7246}},
        {"market_value_minor": None, "reference_value": {"status": "STALE", "last_known_minor": None}},
        {"market_value_minor": None, "reference_value": {"status": "STALE", "last_known_minor": 0}},
        {"market_value_minor": None, "reference_value": {"status": "UNAVAILABLE", "last_known_minor": 999}},
        {"market_value_minor": None},
    ]
    totals = values.reference_totals(items)
    assert totals["total_minor"] == 537
    assert totals["valued_count"] == 2 and totals["unvalued_count"] == 6
    assert totals["out_of_date_count"] == 2
    assert totals["out_of_date_last_known_minor"] == 4546 + 7246
    empty = values.reference_totals([{"market_value_minor": 100, "reference_value": {"status": "AVAILABLE"}}])
    assert empty["out_of_date_count"] == 0 and empty["out_of_date_last_known_minor"] is None


def test_overview_reports_out_of_date_line_from_the_same_portfolio():
    source = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    block = source[source.index('@router.get("/overview")'):source.index('@router.get("/insights")')]
    assert 'out_of_date_count=refs["out_of_date_count"]' in block
    assert 'out_of_date_last_known_minor=refs["out_of_date_last_known_minor"]' in block
    assert 'active_market_value_minor=refs["total_minor"]' in block
