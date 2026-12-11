"""Plan 28 stage 2: more eBay checks from the same allowance, each behind its own switch (default off).

1. Batch listing details (TCG_ASKING_BATCH_DETAILS_ENABLED): one getItems call for a card's selected
   listings instead of one getItem each, charged on the same durable ledger, and used only while
   eBay's separate bulk allowance (read from the same analytics answer) has room.
2. Dead-end back-off (TCG_ASKING_DEAD_END_BACKOFF_ENABLED): a card tried on 2+ days that never
   priced rests 14 days, or 30 after 3+ tries; stock and asked-for cards never rest.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app import reference_asking_backfill as worker
from app import reference_asking_schedule as schedule
from tests.test_reference_asking_backfill import (NOW, MemoryStore, line_reference, no_sleep, priced_or_not,
                                                  quota, report, run_now)
from tests.test_reference_asking_schedule import NOW as SCHEDULE_NOW
from tests.test_reference_asking_schedule import (ACTOR, Connection, collector, key, run, settings,
                                                  wired)  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def fresh_pool_cache():
    schedule._pool_cache.update(read_at=None, rows=None)
    yield
    schedule._pool_cache.update(read_at=None, rows=None)


def ids(n, start=1):
    return ["v1|%d|0" % (start + i) for i in range(n)]


# Batch listing details ------------------------------------------------------------------------

def test_batches_are_distinct_and_at_most_twenty():
    batches = worker.batch_detail_ids(ids(45) + ids(3))
    assert [len(batch) for batch in batches] == [20, 20, 5]
    assert sum(batches, []) == ids(45)


def test_batch_details_bind_each_listing_to_its_own_id_and_never_fill_gaps():
    wanted = ids(3)
    payload = {"items": [{"itemId": wanted[0], "title": "first", "seller": {"username": "a"}, "description": "x"},
                         {"itemId": "v1|999|0", "title": "not asked for"},
                         {"itemId": wanted[2], "title": "third"}],
               "errors": [{"errorId": 11001, "parameters": [{"value": wanted[1]}]}]}
    details = worker.batch_item_details(payload, wanted)
    assert set(details) == set(wanted)
    assert details[wanted[0]]["title"] == "first" and details[wanted[0]]["_evidence_acquisition"] == "GET_ITEM"
    assert "description" not in details[wanted[0]]
    assert details[wanted[1]] is None  # ended or refused: never borrowed from the summary
    assert details[wanted[2]]["title"] == "third"
    assert worker.batch_item_details({"items": "nope"}, wanted) == dict.fromkeys(wanted)


def bulk_payload(remaining, limit=5000):
    payload = quota()
    payload["rateLimits"][0]["resources"][1]["rates"][0].update(limit=limit, remaining=remaining,
                                                                count=limit - remaining)
    return payload


def test_bulk_allowance_is_read_from_the_same_analytics_answer():
    assert worker.bulk_quota(quota()) == {"limit": 1, "remaining": 0}
    assert worker.bulk_quota(bulk_payload(4000)) == {"limit": 5000, "remaining": 4000}
    assert worker.bulk_quota({"rateLimits": []}) is None
    broken = bulk_payload(10)
    broken["rateLimits"][0]["resources"][1]["rates"][0]["remaining"] = "ten"
    assert worker.bulk_quota(broken) is None
    assert worker.bulk_allows({"remaining": 6}, 0) is True
    assert worker.bulk_allows({"remaining": 6}, 1) is False
    assert worker.bulk_allows(None, 0) is False


class BatchClient:
    """One search per card returning three listings; details by getItems or getItem."""

    def __init__(self, store):
        self.store, self.searches, self.batches, self.singles = store, 0, [], []

    async def search_items(self, **kwargs):
        assert self.store.events[-1] == "reservation_commit"
        self.searches += 1
        return {"itemSummaries": [{"itemId": item_id} for item_id in ids(3, start=100 * self.searches)]}

    async def get_items(self, item_ids):
        assert self.store.events[-1] == "reservation_commit"  # charged before the call
        self.batches.append(list(item_ids))
        return {"items": [{"itemId": item_id, "title": "listing"} for item_id in item_ids]}

    async def get_item(self, item_id):
        assert self.store.events[-1] == "reservation_commit"
        self.singles.append(item_id)
        return {"itemId": item_id, "title": "listing"}


def run_cards(monkeypatch, *, batch, analytics, limit=25):
    refs = sorted([line_reference("POKEMON_TCG", "00201"), line_reference("POKEMON_TCG", "00202")],
                  key=worker.cursor_for)
    priced_or_not(monkeypatch, {"00201", "00202"})
    store = MemoryStore(refs)
    state = report(limit=limit)
    state["scope"]["reference_keys"] = [worker.cursor_for(ref) for ref in refs]
    client = BatchClient(store)

    async def reader(_client):
        return analytics

    result = run_now(worker.execute_backfill(store, client, state, quota_reader=reader, clock=lambda: NOW,
                                             sleep=no_sleep, monotonic=lambda: 0, batch_details=batch))
    return result, client


def test_with_bulk_room_each_card_costs_two_calls_not_four(monkeypatch):
    result, client = run_cards(monkeypatch, batch=True, analytics=bulk_payload(4000))
    assert client.singles == [] and len(client.batches) == 2 and client.batches[0] == ids(3, start=100)
    assert result["requests"] == 4  # two searches + two batches, every one reserved
    assert result["stats"]["batch_detail_requests"] == 2 and result["stats"]["details_in_batches"] == 6
    assert result["stats"]["matched"] == 2 and result["detail_strategy"] == worker.BATCH_DETAIL_STRATEGY
    assert result["quota"]["bulk"] == {"limit": 5000, "remaining": 4000}


def test_the_same_cards_cost_eight_calls_one_by_one(monkeypatch):
    result, client = run_cards(monkeypatch, batch=False, analytics=bulk_payload(4000))
    assert client.batches == [] and len(client.singles) == 6 and result["requests"] == 8
    assert result["stats"]["matched"] == 2 and "detail_strategy" not in result


def test_without_bulk_room_it_falls_back_to_one_by_one(monkeypatch):
    result, client = run_cards(monkeypatch, batch=True, analytics=quota())  # bulk remaining 0
    assert client.batches == [] and len(client.singles) == 6
    assert result["stats"]["batch_fallback_no_bulk_allowance"] == 2
    assert result["stats"]["matched"] == 2


def test_bulk_headroom_is_kept_inside_one_quota_read(monkeypatch):
    # Room for exactly one batch above the headroom: the second card goes one by one.
    result, client = run_cards(monkeypatch, batch=True, analytics=bulk_payload(worker.BULK_HEADROOM + 1))
    assert len(client.batches) == 1 and len(client.singles) == 3
    assert result["requests"] == 1 + 1 + 1 + 3


def test_running_out_of_calls_mid_card_records_the_card_and_stops(monkeypatch):
    result, client = run_cards(monkeypatch, batch=True, analytics=bulk_payload(4000), limit=3)
    assert result["requests"] == 3 and result["stop_reason"] == "REQUEST_LIMIT"
    assert client.singles == [] and len(client.batches) == 1


@pytest.mark.parametrize("options", [{"batch_details": "yes"}, {"batch_details": True, "one_call": True}])
def test_batch_switch_is_a_boolean_and_not_for_one_call_runs(options):
    with pytest.raises(ValueError):
        run(worker.backfill_reference_asking("pool", ACTOR, run=True, **options))


# Dead-end back-off -----------------------------------------------------------------------------

def test_dead_ends_rest_outside_stock_and_asked_for():
    stock = [key(1)]
    guide = [key(1, guide=9000), key(2, guide=8000), key(3, guide=7000), key(4, guide=6000)]
    asked = [key(4)]
    dead = [key(1), key(2), key(4)]
    keys, held = schedule.candidate_keys(stock, guide, [], asked_rows=asked, dead_end_rows=dead)
    assert keys == [schedule._key(key(n)) for n in (1, 4, 3)]  # stock, asked-for, then the live guide card
    assert held == {schedule._key(key(1))}
    # Off (no rows): unchanged order.
    keys, _ = schedule.candidate_keys(stock, guide, [], asked_rows=asked)
    assert keys == [schedule._key(key(n)) for n in (1, 4, 2, 3)]


def test_dead_end_sql_needs_two_tries_never_priced_and_keeps_a_slow_recheck():
    sql = " ".join(schedule.DEAD_END_SQL.split())
    assert re.search(r"\bselect\b", sql) and not re.search(r"\b(insert|update|delete)\b", sql)
    assert "where ((attempts>=3 and last_attempt>$3) or (attempts=2 and last_attempt>$2)) and not exists" in sql
    assert "h.observed_at>=per.first_attempt" in sql and "count(distinct started_at::date)" in sql
    assert schedule.DEAD_END_AFTER_TWO == timedelta(days=14)
    assert schedule.DEAD_END_AFTER_THREE == timedelta(days=30)
    assert schedule.DEAD_END_LOOKBACK >= schedule.DEAD_END_AFTER_THREE * 2


class DeadEndConnection(Connection):
    def __init__(self, dead=(), **kwargs):
        super().__init__(**kwargs)
        self.dead = list(dead)
        self.dead_args = None

    async def fetch(self, sql, *args, timeout=None):
        if sql is schedule.DEAD_END_SQL:
            self.queries.append("dead_ends")
            self.dead_args = args
            return self.dead
        return await super().fetch(sql, *args, timeout=timeout)


def test_backoff_off_reads_nothing_new_and_passes_no_batch_option(wired):
    connection = DeadEndConnection(dead=[key(9)], stock=[key(1)], guide=[key(9, guide=5000)])
    wired(connection)
    calls = []
    result = run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=SCHEDULE_NOW, client="client",
                                                collect=collector(calls)))
    assert "dead_ends" not in connection.queries and "batch_details" not in calls[0]
    assert [target[3] for target in calls[0]["reference_keys"]] == ["card-001", "card-009"]
    assert "dead_ends_resting" not in result


def test_backoff_and_batches_on(wired):
    connection = DeadEndConnection(dead=[key(9)], stock=[key(1)], guide=[key(9, guide=5000), key(8, guide=4000)])
    wired(connection)
    calls = []
    result = run(schedule.scheduled_asking_pass(
        "pool", ACTOR, settings(asking_dead_end_backoff_enabled=True, asking_batch_details_enabled=True),
        now=SCHEDULE_NOW, client="client", collect=collector(calls)))
    assert connection.queries.index("dead_ends") == connection.queries.index("busy") + 1
    assert connection.dead_args == (SCHEDULE_NOW - timedelta(days=60), SCHEDULE_NOW - timedelta(days=14), SCHEDULE_NOW - timedelta(days=30))
    assert [target[3] for target in calls[0]["reference_keys"]] == ["card-001", "card-008"]
    assert calls[0]["batch_details"] is True
    assert result["dead_ends_resting"] == 1


def test_switches_default_off():
    from dataclasses import fields

    from app.settings import Settings
    defaults = {f.name: f.default for f in fields(Settings)}
    assert defaults["asking_batch_details_enabled"] is False
    assert defaults["asking_dead_end_backoff_enabled"] is False
    assert schedule.batch_details(settings()) is False and schedule.dead_end_backoff(settings()) is False
