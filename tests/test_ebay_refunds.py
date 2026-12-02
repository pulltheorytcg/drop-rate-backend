"""eBay refunds for every card on an order (backend/app/ebay_refunds.py): reading eBay and planning.

Pure functions only; no database and no eBay. The ledger, release hold,
payout hold, replay and race behaviour is proved on PostgreSQL in
tests/ebay_refunds_postgres.py.
"""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from app import auto_payouts, channel_alerts, funds_release
from app.ebay_refunds import EbayRefunds, Line, _line, plan_ebay_refunds, read_ebay_refunds

APP = Path(__file__).resolve().parents[1] / "backend" / "app"
EBAY_ID = "27-000000000001"


def gbp(value: str) -> dict:
    return {"value": value, "currency": "GBP"}


def order(**changes) -> dict:
    base = {"orderId": EBAY_ID, "orderPaymentStatus": "PAID",
            "lineItems": [{"lineItemId": "L1"}, {"lineItemId": "L2"}]}
    base.update(changes)
    return base


def line(ebay_line="L1", item=600, shipping=145):
    return Line(uuid4(), ebay_line, item, shipping)


# --------------------------------------------------------------------------- reading eBay

def test_a_paid_order_shows_no_refund():
    refunds = read_ebay_refunds(order())
    assert refunds.state == "NONE" and not refunds.any


@pytest.mark.parametrize("changes", [
    {"orderPaymentStatus": "FULLY_REFUNDED"},
    {"cancelStatus": {"cancelState": "CANCELED"}},
])
def test_full_refund_and_cancellation_are_full(changes):
    refunds = read_ebay_refunds(order(**changes))
    assert refunds.state == "FULL" and refunds.any
    assert refunds.cancelled is ("cancelStatus" in changes)


def test_a_cancellation_still_in_progress_is_not_a_refund():
    assert not read_ebay_refunds(order(cancelStatus={"cancelState": "IN_PROGRESS"})).any


def test_order_and_line_refunds_are_read_in_pence():
    refunds = read_ebay_refunds(order(
        orderPaymentStatus="PARTIALLY_REFUNDED",
        paymentSummary={"refunds": [{"amount": gbp("2.00"), "refundStatus": "REFUNDED"},
                                    {"amount": gbp("9.99"), "refundStatus": "FAILED"},
                                    {"amount": gbp("0.50"), "refundStatus": "REFUNDED"}]},
        lineItems=[{"lineItemId": "L1", "refunds": [{"amount": gbp("1.25")}, {"amount": gbp("0.75")}]},
                   {"lineItemId": "L2"}]))
    assert (refunds.state, refunds.order_refunded_minor, refunds.line_refunded_minor) == \
        ("PARTIAL", 250, {"L1": 200})
    assert not refunds.pending and refunds.problem is None


def test_refunds_shown_while_payment_status_lags_count_as_partial():
    refunds = read_ebay_refunds(order(paymentSummary={"refunds": [{"amount": gbp("1.00"),
                                                                    "refundStatus": "REFUNDED"}]}))
    assert refunds.state == "PARTIAL" and refunds.order_refunded_minor == 100


def test_a_refund_still_processing_is_pending_not_money():
    refunds = read_ebay_refunds(order(paymentSummary={"refunds": [{"amount": gbp("1.00"),
                                                                    "refundStatus": "PENDING"}]}))
    assert refunds.pending and refunds.order_refunded_minor == 0 and refunds.any


@pytest.mark.parametrize("refund", [
    {"amount": {"value": "1.00", "currency": "USD"}, "refundStatus": "REFUNDED"},
    {"amount": gbp("not money"), "refundStatus": "REFUNDED"},
    {"amount": gbp("-1.00"), "refundStatus": "REFUNDED"},
    {"amount": gbp("1.00"), "refundStatus": "SOMETHING_NEW"},
])
def test_unusable_refund_data_is_a_problem_not_a_number(refund):
    refunds = read_ebay_refunds(order(paymentSummary={"refunds": [refund]}))
    assert refunds.problem and refunds.any


def test_a_line_refund_without_a_line_or_in_dollars_is_a_problem():
    refunds = read_ebay_refunds(order(lineItems=[{"refunds": [{"amount": gbp("1.00")}]}]))
    assert refunds.problem
    refunds = read_ebay_refunds(order(lineItems=[{"lineItemId": "L1",
                                                  "refunds": [{"amount": {"value": "1", "currency": "EUR"}}]}]))
    assert refunds.problem


def test_not_an_object_is_a_problem():
    assert read_ebay_refunds(None).problem


# --------------------------------------------------------------------------- planning

def test_full_refund_refunds_what_is_left_on_every_line_card_then_postage():
    a, b = line("L1", 600, 145), line("L2", 300, 0)
    plan = plan_ebay_refunds(EBAY_ID, [a, b], EbayRefunds("FULL", True, 0), {})
    assert plan.hold_reason is None
    assert [(w.order_item_id, w.reference, w.item_minor, w.shipping_minor) for w in plan.writes] == [
        (a.order_item_id, f"ebay:{EBAY_ID}:full", 600, 145),
        (b.order_item_id, f"ebay:{EBAY_ID}:full", 300, 0)]


def test_full_refund_skips_lines_already_fully_refunded():
    done = Line(uuid4(), "L1", 0, 0)
    plan = plan_ebay_refunds(EBAY_ID, [done], EbayRefunds("FULL", False, 0), {done.order_item_id: 745})
    assert plan.writes == [] and plan.hold_reason is None


def test_line_refund_goes_to_that_line_only_and_card_first():
    a, b = line("L1", 600, 145), line("L2", 300, 0)
    plan = plan_ebay_refunds(EBAY_ID, [a, b], EbayRefunds("PARTIAL", False, 650, {"L1": 650}), {})
    assert plan.hold_reason is None
    assert [(w.order_item_id, w.reference, w.item_minor, w.shipping_minor) for w in plan.writes] == [
        (a.order_item_id, f"ebay:{EBAY_ID}:L1:to:650", 600, 50)]


def test_line_refund_writes_only_the_difference_from_what_is_recorded():
    a = line("L1", 600 - 200, 145)
    plan = plan_ebay_refunds(EBAY_ID, [a, line("L2")], EbayRefunds("PARTIAL", False, 300, {"L1": 300}),
                             {a.order_item_id: 200})
    assert [(w.reference, w.item_minor) for w in plan.writes] == [(f"ebay:{EBAY_ID}:L1:to:300", 100)]


def test_replay_of_the_same_totals_writes_nothing():
    a = line("L1", 400, 145)
    plan = plan_ebay_refunds(EBAY_ID, [a, line("L2")], EbayRefunds("PARTIAL", False, 200, {"L1": 200}),
                             {a.order_item_id: 200})
    assert plan.writes == [] and plan.hold_reason is None


def test_two_cards_without_line_detail_hold_and_guess_nothing():
    plan = plan_ebay_refunds(EBAY_ID, [line("L1"), line("L2")], EbayRefunds("PARTIAL", False, 150), {})
    assert plan.writes == [] and "without saying which card" in plan.hold_reason
    assert plan.unattributed_minor == 150


def test_line_detail_for_part_and_an_unexplained_rest_records_the_part_and_holds():
    a, b = line("L1"), line("L2")
    plan = plan_ebay_refunds(EBAY_ID, [a, b], EbayRefunds("PARTIAL", False, 500, {"L1": 200}), {})
    assert [(w.order_item_id, w.item_minor) for w in plan.writes] == [(a.order_item_id, 200)]
    assert plan.hold_reason and plan.unattributed_minor == 300


def test_the_founders_allocation_counts_so_the_hold_lifts():
    a, b = line("L1", 450, 145), line("L2")
    plan = plan_ebay_refunds(EBAY_ID, [a, b], EbayRefunds("PARTIAL", False, 150), {a.order_item_id: 150})
    assert plan.writes == [] and plan.hold_reason is None


def test_one_card_order_level_refund_belongs_to_that_card():
    a = line("L1", 500, 290)
    plan = plan_ebay_refunds(EBAY_ID, [a], EbayRefunds("PARTIAL", False, 100), {})
    assert [(w.reference, w.item_minor, w.shipping_minor) for w in plan.writes] == [
        (f"ebay:{EBAY_ID}:order:to:100", 100, 0)]


@pytest.mark.parametrize("refunds", [
    EbayRefunds("PARTIAL", False, 0, {"L1": 900}),          # more than card + postage
    EbayRefunds("PARTIAL", False, 0, {"L9": 100}),          # a line Drop Rate did not record
    EbayRefunds("PARTIAL", False, 0, problem="bad data"),   # unreadable
])
def test_refunds_that_do_not_fit_write_nothing_and_hold(refunds):
    plan = plan_ebay_refunds(EBAY_ID, [line("L1", 600, 145), line("L2")], refunds, {})
    assert plan.writes == [] and plan.hold_reason


def test_one_card_order_refund_larger_than_the_sale_holds():
    plan = plan_ebay_refunds(EBAY_ID, [line("L1", 500, 0)], EbayRefunds("PARTIAL", False, 600), {})
    assert plan.writes == [] and plan.hold_reason


def test_pending_refund_holds_but_records_what_is_confirmed():
    a = line("L1")
    plan = plan_ebay_refunds(EBAY_ID, [a, line("L2")], EbayRefunds("PARTIAL", False, 100, {"L1": 100}, pending=True),
                             {})
    assert [w.item_minor for w in plan.writes] == [100]
    assert "still being processed" in plan.hold_reason


def test_partial_status_without_any_amount_holds():
    plan = plan_ebay_refunds(EBAY_ID, [line("L1")], EbayRefunds("PARTIAL", False, 0), {})
    assert plan.writes == [] and plan.hold_reason


# --------------------------------------------------------------------------- wiring

def test_release_waits_for_an_open_ebay_refund_alert_on_the_order():
    sql = " ".join(funds_release.DUE_SQL.split())
    assert "a.code = any($3::text[])" in sql and "a.metadata->>'order_id' = oi.order_id::text" in sql
    assert set(channel_alerts.EBAY_REFUND_HOLD_CODES) == {"EBAY_REFUND_NOT_RECORDED", "EBAY_REFUND_NEEDS_REVIEW"}
    source = (APP / "funds_release.py").read_text(encoding="utf-8")
    body = source[source.index("async def release_one("):source.index("async def release_due_funds(")]
    # Re-checked after the per-line lock, before anything is written.
    assert body.index("pg_advisory_xact_lock") < body.index("HELD_SQL") < body.index("insert into")


def test_payouts_wait_for_an_open_ebay_refund_alert_on_any_of_the_sellers_orders():
    assert {"EBAY_REFUND_NOT_RECORDED", "EBAY_REFUND_NEEDS_REVIEW"} <= set(auto_payouts.PROBLEM_CODES)
    sql = " ".join(auto_payouts.OPEN_PROBLEMS_SQL.split())
    assert "a.code in ('EBAY_REFUND_NOT_RECORDED','EBAY_REFUND_NEEDS_REVIEW')" in sql
    assert "a.metadata->>'order_id' in (select oi.order_id::text" in sql


def test_both_ebay_paths_record_refunds():
    sales = (APP / "ebay_sales.py").read_text(encoding="utf-8")
    route = sales[sales.index("async def ebay_order_notification("):]
    assert route.index("record_fee_after_notification(") < route.index("record_refunds_after_notification(")
    fees = (APP / "ebay_fees.py").read_text(encoding="utf-8")
    recheck = fees[fees.index("async def recheck_order_fee("):fees.index("async def recheck_recorded_fees(")]
    assert "apply_ebay_refunds(" in recheck and '"REFUND_NOT_RECORDED"' not in recheck
    passes = fees[fees.index("async def reconcile_ebay_order_fees("):fees.index("RECHECK_SQL = ")]
    assert "_record_refunds_seen_by_fee_pass(" in passes


def test_the_hold_is_written_in_the_same_transaction_as_the_refunds():
    source = (APP / "ebay_refunds.py").read_text(encoding="utf-8")
    body = source[source.index("async def apply_ebay_refunds("):source.index("async def sync_ebay_refunds(")]
    assert "upsert_channel_alert_in_transaction(" in body and "raise_channel_alert(" not in body
    assert body.index("_write_refund(") < body.index("reverse_fee_after_refund(") \
        < body.index("_flag_if_negative(") < body.index("upsert_channel_alert_in_transaction(")


# --------------------------------------------------------------------------- PR #1216 review fixes

def _row(net, item_refunded, shipping, shipping_refunded, ebay_line="L1"):
    return {"order_item_id": uuid4(), "ebay_line_item_id": ebay_line, "net_sale_minor": net,
            "item_refunded_minor": item_refunded, "shipping_minor": shipping,
            "shipping_refunded_minor": shipping_refunded}


def test_postage_inside_a_refunds_py_refund_counts_against_postage():
    # refunds.py recorded 13.00 as one refund event: 10.00 card + 3.00 postage.
    left = _line(_row(1000, 1300, 300, 0))
    assert (left.item_remaining_minor, left.shipping_remaining_minor) == (0, 0)
    # eBay then shows the full refund: nothing more is written, no second postage refund.
    plan = plan_ebay_refunds(EBAY_ID, [left], EbayRefunds("FULL", False, 1300), {left.order_item_id: 1300})
    assert plan.writes == [] and plan.hold_reason is None


def test_part_of_the_postage_inside_a_refunds_py_refund_leaves_the_rest():
    left = _line(_row(1000, 1100, 300, 0))
    assert (left.item_remaining_minor, left.shipping_remaining_minor) == (0, 200)
    plan = plan_ebay_refunds(EBAY_ID, [left], EbayRefunds("FULL", False, 0), {left.order_item_id: 1100})
    assert [(w.item_minor, w.shipping_minor) for w in plan.writes] == [(0, 200)]


def test_an_ordinary_refund_event_does_not_touch_postage():
    left = _line(_row(1000, 400, 300, 100))
    assert (left.item_remaining_minor, left.shipping_remaining_minor) == (600, 200)


def test_a_refund_ebay_names_on_another_card_than_drop_rate_used_writes_nothing_and_holds():
    # The founder's route put 3.00 on card A; eBay later names card B for the same 3.00.
    a, b = line("L1", 600 - 300, 145), line("L2", 300, 0)
    plan = plan_ebay_refunds(EBAY_ID, [a, b], EbayRefunds("PARTIAL", False, 300, {"L2": 300}),
                             {a.order_item_id: 300})
    assert plan.writes == []
    assert plan.hold_reason and "more refund on this order than eBay shows" in plan.hold_reason


def test_drop_rate_already_above_ebays_total_holds_and_writes_nothing():
    a, b = line("L1", 100, 145), line("L2")
    plan = plan_ebay_refunds(EBAY_ID, [a, b], EbayRefunds("PARTIAL", False, 300), {a.order_item_id: 500})
    assert plan.writes == [] and "more refund on this order than eBay shows" in plan.hold_reason


def test_order_and_line_totals_that_differ_hold_but_record_what_ebay_named():
    # eBay documents order refunds as not including line refunds: 2.00 on the
    # order and 3.00 on L1 could be 5.00 in all, or 3.00 counted twice. Not guessed.
    a, b = line("L1"), line("L2")
    plan = plan_ebay_refunds(EBAY_ID, [a, b], EbayRefunds("PARTIAL", False, 200, {"L1": 300}), {})
    assert [(w.order_item_id, w.item_minor) for w in plan.writes] == [(a.order_item_id, 300)]
    assert plan.hold_reason and "do not agree" in plan.hold_reason


def test_order_and_line_totals_that_differ_hold_on_a_one_card_order_too():
    a = line("L1", 600, 145)
    plan = plan_ebay_refunds(EBAY_ID, [a], EbayRefunds("PARTIAL", False, 200, {"L1": 300}), {})
    assert [w.item_minor for w in plan.writes] == [300]  # the order's 2.00 is not added by guesswork
    assert "do not agree" in plan.hold_reason


def test_order_and_line_totals_that_agree_are_one_refund():
    a = line("L1")
    plan = plan_ebay_refunds(EBAY_ID, [a, line("L2")], EbayRefunds("PARTIAL", False, 300, {"L1": 300}), {})
    assert [w.item_minor for w in plan.writes] == [300] and plan.hold_reason is None


def test_line_refunds_without_order_refunds_are_not_a_disagreement():
    a = line("L1")
    plan = plan_ebay_refunds(EBAY_ID, [a, line("L2")], EbayRefunds("PARTIAL", False, 0, {"L1": 300}), {})
    assert [w.item_minor for w in plan.writes] == [300] and plan.hold_reason is None


def test_every_line_is_locked_like_the_release_before_anything_is_decided():
    source = (APP / "ebay_refunds.py").read_text(encoding="utf-8")
    body = source[source.index("async def apply_ebay_refunds("):source.index("async def sync_ebay_refunds(")]
    lock = body.index('sorted(str(row["order_item_id"]) for row in rows)')
    assert body.index("_lock_order(") < lock < body.index("plan_ebay_refunds(")
    assert "pg_advisory_xact_lock(hashtext($1))" in body[lock:body.index("plan_ebay_refunds(")]
    # The same key funds_release.release_one locks.
    release = (APP / "funds_release.py").read_text(encoding="utf-8")
    assert 'pg_advisory_xact_lock(hashtext($1))", str(order_item_id)' in release
    # Never row locks on order items or ledger rows.
    assert "for update of oi" not in source and "financial_ledger_entries for update" not in source


# --------------------------------------------------------------------------- refund watch (finding 4)

def test_refunds_are_watched_until_well_after_release_independent_of_the_fee_re_read():
    from app import ebay_fees, ebay_refunds

    assert ebay_refunds.REFUND_WATCH_AFTER_RELEASE_DAYS == 90
    assert ebay_refunds.REFUND_WATCH_AFTER_RELEASE_DAYS > ebay_fees.RECHECK_FOR_DAYS
    sql = " ".join(ebay_refunds.WATCH_SQL.split())
    assert "fees_reconciled_at" not in sql  # not tied to when the fee was recorded
    assert "rel.created_at > now() - make_interval(days => $4)" in sql
    assert "o.status not in ('REFUNDED','CANCELLED')" in sql
    assert "hashtext(o.id::text)::bigint + 2147483648" in sql  # never abs() of the smallest int4
    source = (APP / "ebay_fees.py").read_text(encoding="utf-8")
    run = source[source.index("async def run_ebay_fee_pass("):source.index("async def record_fee_after_notification(")]
    assert "watch_ebay_refunds(" in run


class _WatchConnection:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def fetch(self, sql, *args):
        self.calls.append(args)
        return self.rows


@pytest.mark.asyncio
async def test_watch_records_refunds_alerts_failures_and_skips_unreadable_orders(monkeypatch):
    from contextlib import asynccontextmanager

    from app import ebay_refunds

    ids = [uuid4() for _ in range(4)]
    rows = [{"order_id": oid, "source_reference": ref} for oid, ref in zip(ids, "ABCD")]
    connection = _WatchConnection(rows)

    @asynccontextmanager
    async def fake_connection(*args):
        yield connection

    async def fake_admin(conn):
        return None

    synced, alerts = [], []

    async def fake_sync(pool, actor, *, order_id, ebay_order, request_id):
        if ebay_order["orderId"] == "C":
            raise RuntimeError("database went away")
        synced.append(order_id)
        return {"status": "RECORDED"}

    async def fake_alert(pool, code, reference, metadata=None):
        alerts.append((code, reference, metadata))

    class Ebay:
        async def get_order(self, ebay_id):
            if ebay_id == "D":
                raise TimeoutError("eBay slow")
            refunds = [] if ebay_id == "B" else [{"amount": gbp("1.00"), "refundStatus": "REFUNDED"}]
            return {"orderId": ebay_id, "orderPaymentStatus": "PAID" if ebay_id == "B" else "PARTIALLY_REFUNDED",
                    "paymentSummary": {"refunds": refunds}}

    monkeypatch.setattr(ebay_refunds, "user_connection", fake_connection)
    monkeypatch.setattr(ebay_refunds, "require_platform_admin", fake_admin)
    monkeypatch.setattr(ebay_refunds, "sync_ebay_refunds", fake_sync)
    monkeypatch.setattr(channel_alerts, "raise_channel_alert", fake_alert)
    report = await ebay_refunds.watch_ebay_refunds(object(), uuid4(), client=Ebay(), bucket=None)
    assert report == {"checked": 4, "no_refund": 1, "recorded": 1, "already_recorded": 0, "needs_review": 0,
                      "not_recorded": 1, "fetch_failed": 1}
    assert synced == [ids[0]]
    assert alerts == [(channel_alerts.EBAY_REFUND_NOT_RECORDED, "C", {"order_id": str(ids[2])})]
    assert connection.calls[0][:4] == (None, 24, 180, 90)
