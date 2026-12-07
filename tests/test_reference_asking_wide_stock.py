"""Wider eBay asking for stock (owner rule 7 Dec 2026), behind asking_wide_stock_enabled (default off):
held DRAFT cards, cards under GBP 3 and library-made Masters cards are asked about, and the day's
Browse use is capped at 2,500. Off, nothing changes."""
from app import reference_asking_schedule as schedule
from app.reference_asking_backfill import MAX_DAILY
from test_reference_asking_schedule import (  # noqa: F401  (fixtures)
    ACTOR, NOW, Connection, collector, fresh_pool_cache, key, run, settings, wired,
)


class WideConnection(Connection):
    async def fetch(self, sql, *args, timeout=None):
        if sql is schedule.WIDE_STOCK_SQL:
            assert self.executed == [schedule.SELECTION_TIMEOUT_SQL]
            self.queries.append("wide_stock")
            return self.stock
        return await super().fetch(sql, *args, timeout=timeout)


def test_the_wide_stock_query_adds_drafts_and_the_masters_name_only():
    wide, narrow = schedule.WIDE_STOCK_SQL, schedule.STOCK_SQL
    assert " where i.status='APPROVED'" in narrow and " where i.status in ('APPROVED','DRAFT')" in wide
    assert "when 'Dragon Ball Super Masters' then 'DRAGON_BALL_SUPER_MASTERS'" in wide
    assert "Dragon Ball Super Masters" not in narrow
    assert wide.replace(" where i.status in ('APPROVED','DRAFT')", " where i.status='APPROVED'").replace(
        "   when 'Dragon Ball Super Masters' then 'DRAGON_BALL_SUPER_MASTERS'\n", "") == narrow
    assert "WITHDRAWN" not in wide and "SOLD" not in wide


def test_the_setting_is_off_by_default_and_caps_the_day_when_on():
    assert schedule.daily_cap(settings()) == MAX_DAILY
    assert schedule.daily_cap(settings(asking_wide_stock_enabled=True)) == 2500
    assert schedule.schedule_due(None, NOW, 2489, cap=2500) is True
    assert schedule.schedule_due(None, NOW, 2490, cap=2500) is False
    assert schedule.schedule_due(None, NOW, 2490) is True  # the normal day is untouched
    assert schedule.run_call_limit({"STOCK": 5}, 2480, NOW, cap=2500) <= 2500 - schedule.DAILY_HEADROOM - 2480


def test_off_the_cheap_stock_skip_stays(wired):
    connection = Connection(stock=[key(1), key(2)], guide=[], stock_guides=[
        dict(key(1), cardmarket_minor=150), dict(key(2), cardmarket_minor=4500)])
    wired(connection)
    calls = []
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                       collect=collector(calls)))
    assert [target[3] for target in calls[0]["reference_keys"]] == ["card-002"]


def test_on_cheap_stock_is_asked_about_and_no_guide_skip_is_read(wired):
    connection = WideConnection(stock=[key(1), key(2)], guide=[], stock_guides=[
        dict(key(1), cardmarket_minor=150), dict(key(2), cardmarket_minor=4500)])
    wired(connection)
    calls = []
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(asking_wide_stock_enabled=True), now=NOW,
                                       client="client", collect=collector(calls)))
    assert "wide_stock" in connection.queries and "stock_guide" not in connection.queries
    assert sorted(target[3] for target in calls[0]["reference_keys"]) == ["card-001", "card-002"]


def test_on_no_run_once_the_capped_day_is_spent(wired):
    connection = WideConnection(used_today=2495, stock=[key(1)])
    wired(connection)
    calls = []
    result = run(schedule.scheduled_asking_pass("pool", ACTOR, settings(asking_wide_stock_enabled=True), now=NOW,
                                                client="client", collect=collector(calls)))
    assert result is None and calls == []
