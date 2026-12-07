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


def test_the_wide_stock_query_asks_about_the_exact_held_printing_only():
    wide = schedule.WIDE_STOCK_SQL
    assert "i.status in ('APPROVED','DRAFT')" in wide and "WITHDRAWN" not in wide and "SOLD" not in wide
    # The held card's own VERIFIED link names the printing: never every printing sharing its number.
    assert "m.match_status='VERIFIED'" in wide and "m.provider_language=p.language" in wide
    assert "m.provider_variant_key in ('',p.variant)" in wide
    assert "card_number" not in wide and "lower(r.name)" not in wide
    assert "'DRAGON_BALL_SUPER_MASTERS'" in wide
    assert " where i.status='APPROVED'" in schedule.STOCK_SQL, "the normal day is untouched"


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


def test_the_hold_back_scales_with_the_wide_cap():
    assert schedule.reserve_for(MAX_DAILY) == 900
    assert schedule.reserve_for(2500) == 500
    from app import ebay_budget as budget
    at_two = NOW.replace(hour=14, minute=15)
    # 1,673 spent under the old cap: 817 left of 2,490. A 900 hold-back left nothing for stock.
    assert budget.held_back(817, at_two) == 817
    assert budget.held_back(817, at_two, reserve=500) == 500
    old = budget.slots_for_run({"STOCK": 25}, 1673, at_two, 2490)
    new = budget.slots_for_run({"STOCK": 25}, 1673, at_two, 2490, reserve=500)
    assert old["STOCK"] == 0 and new["STOCK"] > 0
    assert schedule.run_call_limit({"STOCK": 5}, 1673, at_two, cap=2500) == min(
        schedule.MAX_QUERIES_PER_RUN, 2500 - schedule.DAILY_HEADROOM - 1673 - 500)


def test_a_skipped_run_is_logged_once_an_hour(wired, caplog, monkeypatch):
    monkeypatch.setitem(schedule._last_skip_log, "at", None)
    connection = WideConnection(used_today=2495, stock=[key(1)])
    wired(connection)
    with caplog.at_level("WARNING"):
        for minutes in (0, 15, 30):
            run(schedule.scheduled_asking_pass("pool", ACTOR, settings(asking_wide_stock_enabled=True),
                                               now=NOW + schedule.timedelta(minutes=minutes), client="client",
                                               collect=collector([])))
    lines = [r.getMessage() for r in caplog.records if "EBAY_ASKING_SCHEDULE_SKIPPED" in r.getMessage()]
    assert len(lines) == 1 and '"reason": "DAILY_CAP_REACHED"' in lines[0]
    assert schedule.log_skip(NOW + schedule.timedelta(hours=1), "NO_TARGETS") is True
