"""REFERENCE_PRICES: a few stubborn cards no longer keep the run INCOMPLETE,
and the daily 03:00 UK cut-off at its boundaries (2 Dec 2026)."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app import catalogue_maintenance as jobs

UK = ZoneInfo('Europe/London')


class Connection:
    def __init__(self, rows):
        self.rows = rows

    async def fetch(self, sql, *args):
        assert sql == jobs.PRICE_WARM_QUEUE_SQL
        return self.rows


def harness(monkeypatch, cards, failed_keys, *, all_fail=False):
    conn = Connection([{'key': f'r:{n:032}'} for n in range(cards)])
    receipts = []

    @asynccontextmanager
    async def user_connection(*args):
        yield conn

    async def receipt(*args):
        receipts.append(args)
        return uuid4()

    async def refresh(*args, **kwargs):
        return [{'key': k, 'market_value_minor': None if k in failed_keys else 100,
                 'provider_refresh_failed': all_fail or k in failed_keys} for k in args[3]]

    async def stage(*args, **kwargs):
        return {'checked': 1, 'priced': 1, 'provider_failures': 0}

    async def no_sleep(*args):
        return None

    monkeypatch.setattr(jobs, 'user_connection', user_connection)
    monkeypatch.setattr(jobs, 'receipt', receipt)
    monkeypatch.setattr(jobs, 'refresh_reference_prices', refresh)
    monkeypatch.setattr(jobs.asyncio, 'sleep', no_sleep)
    for name in ('refresh_one_piece_prices', 'refresh_dragon_ball_prices', 'refresh_pokemon_catalogue_prices'):
        monkeypatch.setattr(jobs, name, stage)
    return receipts


def key(n):
    return f'r:{n:032}'


@pytest.mark.asyncio
async def test_one_stubborn_card_no_longer_keeps_the_run_incomplete(monkeypatch):
    # 1 of 400 cards (0.25%) still fails after the request retries.
    receipts = harness(monkeypatch, 400, {key(7)})
    await jobs.warm_prices(object(), uuid4(), 1000)
    status, report = receipts[-1][3], receipts[-1][4]
    assert status == 'COMPLETE' and report['provider_failures'] == 1
    assert report['failed_cards'] == [key(7)] and report['card_failures_within_tolerance'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('failures', [4, 10])
async def test_one_percent_or_more_card_failures_keep_the_run_incomplete(monkeypatch, failures):
    # 4 of 400 is exactly 1%: not under the threshold.
    receipts = harness(monkeypatch, 400, {key(n) for n in range(0, failures * 10, 10)})
    await jobs.warm_prices(object(), uuid4(), 1000)
    status, report = receipts[-1][3], receipts[-1][4]
    assert status == 'INCOMPLETE' and report['provider_failures'] == failures
    assert report['card_failures_within_tolerance'] is False and len(report['failed_cards']) == failures


@pytest.mark.asyncio
async def test_provider_outage_still_marks_the_run_incomplete(monkeypatch):
    receipts = harness(monkeypatch, 4000, set(), all_fail=True)
    await jobs.warm_prices(object(), uuid4(), 5000)
    status, report = receipts[-1][3], receipts[-1][4]
    assert status == 'INCOMPLETE' and report['reason'] == 'PROVIDER_UNAVAILABLE'
    # Three failed batches in a row (the third counted), plus the two set aside.
    assert report['provider_failures'] == 120 and len(report['failed_cards']) == jobs.FAILED_CARDS_REPORTED


@pytest.mark.asyncio
async def test_failed_card_list_is_bounded(monkeypatch):
    receipts = harness(monkeypatch, 400, {key(n) for n in range(0, 400, 4)})
    await jobs.warm_prices(object(), uuid4(), 1000)
    assert len(receipts[-1][4]['failed_cards']) == jobs.FAILED_CARDS_REPORTED == 50


def test_card_failure_threshold():
    assert jobs.CARD_FAILURE_TOLERANCE_PERCENT == 1
    assert jobs.card_failures_tolerable(0, 0, None)
    assert jobs.card_failures_tolerable(99, 10000, None)
    assert not jobs.card_failures_tolerable(100, 10000, None)
    assert not jobs.card_failures_tolerable(1, 50, None)
    assert not jobs.card_failures_tolerable(1, 10000, 'PROVIDER_UNAVAILABLE')
    assert not jobs.card_failures_tolerable(0, 10000, 'INTERRUPTED')


def test_full_page_with_tolerated_card_failures_continues_without_backoff():
    now = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    base = {'importer_revision': jobs.REFERENCE_JOB_REVISION, 'more_due_at_start': True,
            **{s: {'provider_failures': 0} for s in ('pokemon_catalogue', 'one_piece', 'dragon_ball')}}

    def run(**report):
        return {'status': 'INCOMPLETE', 'started_at': now - timedelta(minutes=5), 'report': dict(base, **report)}

    assert jobs.due(run(provider_failures=2, card_failures_within_tolerance=True), now,
                    revision=jobs.REFERENCE_JOB_REVISION)
    assert not jobs.due(run(provider_failures=2, card_failures_within_tolerance=False), now,
                        revision=jobs.REFERENCE_JOB_REVISION)


@pytest.mark.parametrize('checked_local,due_again', [((2, 59), True), ((3, 1), False)])
def test_cut_off_boundary_in_winter(checked_local, due_again):
    # GMT: 03:00 UK is 03:00 UTC. Checked at 02:59 belongs to yesterday's slot
    # and is due again in today's run; checked at 03:01 is not.
    now = datetime(2026, 12, 2, 10, tzinfo=UK)
    assert jobs.daily_slot(now) == datetime(2026, 12, 2, 3, tzinfo=timezone.utc)
    assert (datetime(2026, 12, 2, *checked_local, tzinfo=UK) < jobs.daily_slot(now)) == due_again


@pytest.mark.parametrize('checked_local,due_again', [((2, 59), True), ((3, 1), False)])
def test_cut_off_boundary_in_summer_time(checked_local, due_again):
    now = datetime(2026, 7, 1, 10, tzinfo=UK)  # BST: 03:00 UK is 02:00 UTC
    assert jobs.daily_slot(now) == datetime(2026, 7, 1, 2, tzinfo=timezone.utc)
    assert (datetime(2026, 7, 1, *checked_local, tzinfo=UK) < jobs.daily_slot(now)) == due_again


def test_cut_off_on_clock_change_days():
    utc = timezone.utc
    # Spring forward, Sun 29 Mar 2026: 03:00 BST is 02:00 UTC.
    assert jobs.daily_slot(datetime(2026, 3, 29, 1, 59, tzinfo=utc)) == datetime(2026, 3, 28, 3, tzinfo=utc)
    assert jobs.daily_slot(datetime(2026, 3, 29, 2, tzinfo=utc)) == datetime(2026, 3, 29, 2, tzinfo=utc)
    # Fall back, Sun 25 Oct 2026: 03:00 GMT is 03:00 UTC.
    assert jobs.daily_slot(datetime(2026, 10, 25, 2, 59, tzinfo=utc)) == datetime(2026, 10, 24, 2, tzinfo=utc)
    assert jobs.daily_slot(datetime(2026, 10, 25, 3, tzinfo=utc)) == datetime(2026, 10, 25, 3, tzinfo=utc)
    # One slot per day: 23 h apart in spring, 25 h in autumn. On the autumn day
    # a quote checked just after the previous slot expires (24 h) up to one
    # hour before the next slot, and is re-requested in that run.
    assert datetime(2026, 3, 29, 2, tzinfo=utc) - datetime(2026, 3, 28, 3, tzinfo=utc) == timedelta(hours=23)
    assert datetime(2026, 10, 25, 3, tzinfo=utc) - datetime(2026, 10, 24, 2, tzinfo=utc) == timedelta(hours=25)
    now = datetime(2026, 10, 25, 9, tzinfo=utc)
    # 02:30 BST that morning (01:30 UTC) is before the 03:00 GMT slot: due again.
    assert datetime(2026, 10, 25, 1, 30, tzinfo=utc) < jobs.daily_slot(now)
    # 02:30 GMT (the repeated hour, 02:30 UTC) is also before it.
    assert datetime(2026, 10, 25, 2, 30, tzinfo=utc) < jobs.daily_slot(now)
    assert not datetime(2026, 10, 25, 3, 1, tzinfo=utc) < jobs.daily_slot(now)


def flaky_refresh(monkeypatch, failing_calls):
    """refresh_reference_prices whose listed calls (1-based) fail for every card."""
    calls = []

    async def refresh(*args, **kwargs):
        calls.append(list(args[3]))
        failed = len(calls) in failing_calls
        return [{'key': k, 'market_value_minor': None if failed else 100,
                 'provider_refresh_failed': failed} for k in args[3]]

    monkeypatch.setattr(jobs, 'refresh_reference_prices', refresh)
    return calls


@pytest.mark.asyncio
async def test_a_brief_provider_hiccup_no_longer_stops_the_run(monkeypatch):
    # 4 Dec 2026 03:30: one batch of 40 Japanese SV8a/SV9 cards failed after
    # 2,160 cards had priced, and the day's other ~35,000 cards waited an hour.
    # Now that batch is set aside, the queue carries on, and it is asked again
    # at the end of the same run.
    receipts = harness(monkeypatch, 400, set())
    calls = flaky_refresh(monkeypatch, {3})
    await jobs.warm_prices(object(), uuid4(), 1000)
    status, report = receipts[-1][3], receipts[-1][4]
    assert len(calls) == 11 and calls[2] == calls[10], 'the failed batch is asked again, last'
    assert status == 'COMPLETE' and report['checked'] == 400 and report['provider_failures'] == 0
    assert report['failed_batches_set_aside'] == 1 and 'reason' not in report


@pytest.mark.asyncio
async def test_a_set_aside_batch_that_fails_again_counts_as_failed_cards(monkeypatch):
    receipts = harness(monkeypatch, 400, set())
    flaky_refresh(monkeypatch, {3, 11})
    await jobs.warm_prices(object(), uuid4(), 1000)
    status, report = receipts[-1][3], receipts[-1][4]
    # 40 of 400 is 10%: over the 1% tolerance, but not an outage.
    assert status == 'INCOMPLETE' and report['provider_failures'] == 40 and 'reason' not in report


@pytest.mark.asyncio
async def test_two_failed_batches_apart_are_not_an_outage(monkeypatch):
    receipts = harness(monkeypatch, 4000, set())
    calls = flaky_refresh(monkeypatch, {3, 4, 6, 7})
    await jobs.warm_prices(object(), uuid4(), 5000)
    status, report = receipts[-1][3], receipts[-1][4]
    assert 'reason' not in report and report['failed_batches_set_aside'] == 4
    assert status == 'COMPLETE' and report['checked'] == 4000 and len(calls) == 104


@pytest.mark.asyncio
async def test_three_failed_batches_in_a_row_are_an_outage(monkeypatch):
    receipts = harness(monkeypatch, 400, set())
    calls = flaky_refresh(monkeypatch, {3, 4, 5})
    await jobs.warm_prices(object(), uuid4(), 1000)
    status, report = receipts[-1][3], receipts[-1][4]
    assert len(calls) == 5, 'nothing more is asked after an outage'
    assert status == 'INCOMPLETE' and report['reason'] == 'PROVIDER_UNAVAILABLE'
    assert report['provider_failures'] == 120 and report['continues_next_tick'] is False


@pytest.mark.asyncio
async def test_a_full_page_says_it_continues_at_the_next_tick(monkeypatch):
    receipts = harness(monkeypatch, 500, set())
    await jobs.warm_prices(object(), uuid4(), 400)
    status, report = receipts[-1][3], receipts[-1][4]
    assert status == 'INCOMPLETE' and report['more_due_at_start'] is True
    assert report['continues_next_tick'] is True
    # ...and due() does continue it at once.
    now = datetime(2026, 12, 4, 3, 20, tzinfo=timezone.utc)
    assert jobs.due({'status': status, 'report': report, 'started_at': now}, now + timedelta(minutes=5),
                    revision=report['importer_revision'])


@pytest.mark.asyncio
async def test_a_drained_queue_does_not_claim_to_continue(monkeypatch):
    receipts = harness(monkeypatch, 300, set())
    await jobs.warm_prices(object(), uuid4(), 400)
    assert receipts[-1][3] == 'COMPLETE' and receipts[-1][4]['continues_next_tick'] is False
