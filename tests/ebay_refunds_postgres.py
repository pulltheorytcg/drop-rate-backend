"""Disposable PostgreSQL test: eBay refunds and cancellations recorded for every card, whoever owns it.

Same schema and fake eBay as tests/ebay_fee_followups_postgres.py (production's
order path, shared-store eBay orders, the real eBay migrations). Nothing leaves
this machine and eBay is never called.

R1  cancellation of a seller's card before posting: refund, postage refund,
    commission and fee given back, card to INSPECTION, nothing left to release;
    replayed notification and re-read write nothing more
R2  full refund after delivery, before release, on an order with a seller's and
    the founder's card: each owner's line refunded, neither released
R3  full refund after release: comes off the seller's AVAILABLE balance, the
    seller's negative balance is flagged, the release is not touched
R4  part refund eBay puts against one line: only that line, released as usual
    for what is left; a later second refund on the line is added once
R5  part refund without line detail on a two-card order: nothing guessed,
    critical founder hold, release and payout blocked, EBAY_REFUND_NOT_RECORDED
    closed; the founder puts it against a card and the hold lifts
R6  one-card order, order-level part refund: put against the only card
R7  invalid and still-processing eBay refunds: held, nothing written; recorded
    once eBay confirms
R8  two passes at once: one set of rows
R9  the daily re-read records refunds (full stops re-reading, part keeps
    going) and, if recording fails, raises EBAY_REFUND_NOT_RECORDED
R10 refunds.py's card + postage refund then eBay's full refund: no second
    postage refund; eBay's postage refund cannot be given again by refunds.py
R11 eBay names another card for a refund the founder already placed: nothing
    written, hold open
R12 order-level and line-level refunds that differ: the named line recorded,
    the order held
R13 part refund before the fee: fee recorded, released; a refund after the
    fee re-read window is found by the refund watch
R14 a hold that writes no refund rows waits for a release holding the lock
R15 an order that also holds an item listed on eBay by hand: the card pays only
    its share of eBay's fee (first reading and a changed figure); a refund eBay
    names on the other item is not the card's; one eBay does not place is held
    until the founder dismisses it, and a further refund opens the hold again

Run in CI by .github/workflows/ebay-channel.yml.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

from app import (auto_payouts, channel_alerts, ebay_fees, ebay_refunds, ebay_sales, ebay_seller_connection,
                 funds_release, order_posting, sale_reconciliation, shopify_pipeline)
from app import refunds as manual_refunds
from app.db import user_connection
from app.ebay_sell_client import EbaySellApiError

from ebay_channel_schema import World, connect


class FakeEbay:
    def __init__(self):
        self.orders: dict[str, dict] = {}

    async def get_order(self, order_id):
        if order_id not in self.orders:
            raise EbaySellApiError("not this test's order", retryable=False)
        return self.orders[order_id]


def gbp(minor: int) -> dict:
    return {"value": f"{minor / 100:.2f}", "currency": "GBP"}


async def main():
    db, pool = await connect()
    try:
        world = World(db)
        await world.seed_accounts()
        admin, seller, founder = world.admin, world.seller, world.founder
        settings = SimpleNamespace(ebay_shared_store_owner_id=str(founder), ebay_fee_recording_enabled=True,
                                   catalogue_maintenance_actor_user_id=str(admin))
        for module in (ebay_sales, ebay_fees, ebay_refunds, channel_alerts, shopify_pipeline):
            module.get_settings = lambda: settings
        ebay = FakeEbay()

        async def fake_seller_client(pool_, settings_, *, owner_id=None, **kwargs):
            return ebay, None

        ebay_seller_connection.seller_client = fake_seller_client

        async def as_admin(sql, *args):
            await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
            try:
                return await db.execute(sql, *args)
            finally:
                await db.execute("select set_config('tcg.user_id','',false)")

        async def sell(*cards_spec, fee="1.40", w=world, by_hand=()):
            cards = [await w.card(owner, store_price=price - 100, ebay_price=price, on_shopify=False)
                     for owner, price in cards_spec]
            ebay_id = f"27-{uuid4().hex[:12]}"
            order = w.ebay_order(ebay_id, cards, fee=fee, by_hand=by_hand)
            ebay.orders[ebay_id] = order
            result = await ebay_sales._record_ebay_order(pool, order)
            assert result["action"] == "EBAY_ORDER_RECORDED", result
            order_id = UUID(result["order_id"])
            items = []
            for card in cards:
                items.append(await db.fetchval(
                    "select order_item_id from tcg.ebay_order_item_links where order_id=$1 and ebay_line_item_id=$2",
                    order_id, f"line-{card['tag']}"))
            return SimpleNamespace(ebay_id=ebay_id, order=order_id, items=items, ebay=order, cards=cards,
                                   owners=[owner for owner, _ in cards_spec])

        async def ready_for_release(sale, *, deliver=True):
            report = await ebay_fees.reconcile_ebay_order_fees(pool, admin, client=ebay, order_ids=[sale.order])
            assert report["recorded"] == 1, report
            await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
            for item, owner in zip(sale.items, sale.owners):
                if owner == founder:
                    async with user_connection(pool, admin, "postage") as connection:
                        await sale_reconciliation.confirm_postage(
                            connection, {"order_item_id": item, "order_id": sale.order, "owner_id": owner})
                if deliver:
                    await post_and_deliver(item, owner)

        async def post_and_deliver(item, owner, days_ago=8):
            posted = datetime.now(timezone.utc) - timedelta(days=days_ago + 5)
            await as_admin(
                "insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,"
                "tracking_source,created_by_user_id) values($1,$2,'SELF',$3,'FOUNDER',$4)",
                item, owner, posted, admin)
            async with user_connection(pool, admin, "deliver") as connection:
                assert await order_posting.record_delivered(
                    connection, item, posted + timedelta(days=5), "ASSUMED",
                    "No carrier delivery update within 5 days of posting", admin)

        async def sync(sale):
            return await ebay_refunds.sync_ebay_refunds(pool, admin, order_id=sale.order, ebay_order=sale.ebay,
                                                        request_id=f"refund-test-{uuid4().hex[:6]}")

        async def released(item):
            return await db.fetchval("select exists(select 1 from tcg.financial_ledger_entries where source_key=$1)",
                                     funds_release.release_keys(item)[1])

        async def bucket_totals(item):
            return {r["funds_status"]: int(r["total"]) for r in await db.fetch(
                "select funds_status,sum(amount_minor)::bigint total from tcg.financial_ledger_entries "
                "where order_item_id=$1 group by 1", item)}

        async def refunded(item):
            return int(await db.fetchval(
                "select coalesce(sum(amount_minor),0) from tcg.refund_events where order_item_id=$1", item))

        async def ledger(item, entry_type):
            return [dict(r) for r in await db.fetch(
                "select amount_minor,funds_status,owner_id,source_key from tcg.financial_ledger_entries "
                "where order_item_id=$1 and entry_type=$2 order by created_at,source_key", item, entry_type)]

        async def row_count(order_id):
            return (int(await db.fetchval("select count(*) from tcg.refund_events where order_id=$1", order_id)),
                    int(await db.fetchval("select count(*) from tcg.financial_ledger_entries where order_id=$1",
                                          order_id)))

        async def open_alerts(code, order_id):
            return [dict(r) for r in await db.fetch(
                "select severity,metadata from tcg.action_required_items "
                "where code=$1 and status='OPEN' and metadata->>'order_id'=$2", code, str(order_id))]

        async def order_status(order_id):
            return await db.fetchval("select status from tcg.orders where id=$1", order_id)

        # ---------------- R1: cancellation before posting -------------------------------------------------
        cancelled = await sell((seller, 692))
        await ready_for_release(cancelled, deliver=False)
        item = cancelled.items[0]
        cancelled.ebay["cancelStatus"] = {"cancelState": "CANCELED"}
        cancelled.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        out = await sync(cancelled)
        assert out["status"] == "RECORDED" and out["full"] is True, out
        assert await refunded(item) == 692
        refund_rows = await ledger(item, "REFUND")
        assert [(r["amount_minor"], r["funds_status"], r["owner_id"]) for r in refund_rows] == \
            [(-692, "PENDING", seller)], refund_rows
        assert refund_rows[0]["source_key"] == f"refund:{item}:ebay:{cancelled.ebay_id}:full"
        assert [r["amount_minor"] for r in await ledger(item, "SHIPPING_REFUND")] == [-290]
        assert sum(r["amount_minor"] for r in await ledger(item, "COMMISSION_REVERSAL")) == 69
        assert sum(r["amount_minor"] for r in await ledger(item, "PLATFORM_FEE")) == 0  # fee given back
        assert await bucket_totals(item) == {"PENDING": 0}
        assert await order_status(cancelled.order) == "REFUNDED"
        assert await db.fetchval("select status from tcg.inventory_items where id=$1",
                                 cancelled.cards[0]["item"]) == "INSPECTION"
        assert await db.fetchval("select state from tcg.ebay_inventory_links where inventory_id=$1",
                                 cancelled.cards[0]["item"]) == "WITHDRAWN"
        assert await db.fetchval("select return_to_stock from tcg.refund_events where order_item_id=$1", item)
        before = await row_count(cancelled.order)
        # Replayed notification (twice) and another pass: nothing more.
        for _ in range(2):
            await ebay_refunds.record_refunds_after_notification(pool, {"order_id": str(cancelled.order)},
                                                                 cancelled.ebay)
        assert (await sync(cancelled))["status"] == "ALREADY_RECORDED"
        assert await row_count(cancelled.order) == before
        await post_and_deliver(item, seller)
        await funds_release.release_due_funds(pool, admin)
        assert not await released(item)
        print("R1 cancelled before posting: seller's 6.92 + 2.90 refunded, commission and fee back, "
              "card to inspection, nothing released; replays write nothing")

        # ---------------- R2: full refund after delivery, before release, seller + founder ----------------
        mixed = await sell((seller, 500), (founder, 400))
        await ready_for_release(mixed)
        mixed.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        out = await sync(mixed)
        assert out["status"] == "RECORDED" and out["full"], out
        for item, owner, price in zip(mixed.items, mixed.owners, (500, 400)):
            assert await refunded(item) == price
            assert {r["owner_id"] for r in await ledger(item, "REFUND")} == {owner}
            assert await bucket_totals(item) == {"PENDING": 0}, await bucket_totals(item)
        assert await db.fetchval("select status from tcg.inventory_items where id=$1",
                                 mixed.cards[0]["item"]) == "SOLD"  # posted: whether it comes back is unknown
        await funds_release.release_due_funds(pool, admin)
        assert not any([await released(item) for item in mixed.items])
        print("R2 full refund after delivery, before release: seller's and founder's lines refunded "
              "to their own owners, neither released")

        # ---------------- R3: full refund after release (own seller, so the balance is exact) -------------
        w3 = World(db)
        await w3.seed_accounts()
        seller3 = w3.seller
        late = await sell((seller3, 692), w=w3)
        await ready_for_release(late)
        await funds_release.release_due_funds(pool, admin)
        item = late.items[0]
        assert await released(item)
        assert await bucket_totals(item) == {"PENDING": 0, "AVAILABLE": 692 + 290 - 69 - 140}
        release_rows = int(await db.fetchval(
            "select count(*) from tcg.financial_ledger_entries where source_key like $1", f"release:{item}:%"))
        late.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        late.ebay["totalMarketplaceFee"] = gbp(30)  # eBay kept 0.30 of its fee
        out = await sync(late)
        assert out["status"] == "RECORDED", out
        assert {r["funds_status"] for r in await ledger(item, "REFUND")} == {"AVAILABLE"}
        assert {r["funds_status"] for r in await ledger(item, "SHIPPING_REFUND")} == {"AVAILABLE"}
        # 7.73 released - 6.92 - 2.90 + 0.69 commission back + 1.10 fee back = -0.30
        assert await bucket_totals(item) == {"PENDING": 0, "AVAILABLE": -30}, await bucket_totals(item)
        assert int(await db.fetchval(
            "select count(*) from tcg.financial_ledger_entries where source_key like $1", f"release:{item}:%")) \
            == release_rows
        negative = await db.fetch(
            "select metadata from tcg.action_required_items where code='SELLER_BALANCE_NEGATIVE' and status='OPEN' "
            "and metadata->>'owner_id'=$1", str(seller3))
        assert negative and negative[0]["metadata"]["available_minor"] == -30, negative
        print("R3 full refund after release: off the seller's AVAILABLE balance (-0.30), negative balance "
              "flagged (blocks payout), release untouched")

        # ---------------- R4: part refund with line detail ------------------------------------------------
        part = await sell((seller, 600), (founder, 300))
        await ready_for_release(part)
        seller_line, founder_line = part.items
        seller_ebay_line = f"line-{part.cards[0]['tag']}"
        part.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        part.ebay["lineItems"][0]["refunds"] = [{"amount": gbp(200), "refundId": "RF-1"}]
        part.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(200), "refundId": "RF-1",
                                                    "refundStatus": "REFUNDED"}]}
        out = await sync(part)
        assert out["status"] == "RECORDED" and not out["full"], out
        assert await refunded(seller_line) == 200 and await refunded(founder_line) == 0
        assert (await ledger(seller_line, "REFUND"))[0]["source_key"] == \
            f"refund:{seller_line}:ebay:{part.ebay_id}:{seller_ebay_line}:to:200"
        assert await order_status(part.order) == "PARTIALLY_REFUNDED"
        assert not await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, part.order)
        assert any(a["metadata"].get("order_item_id") == str(seller_line) for a in [dict(r) for r in await db.fetch(
            "select metadata from tcg.action_required_items where code=$1 and status='OPEN'",
            channel_alerts.EBAY_FEE_PARTIAL_REFUND)])
        await funds_release.release_due_funds(pool, admin)
        assert await released(seller_line) and await released(founder_line)
        assert (await bucket_totals(seller_line))["PENDING"] == 0
        # A second refund on the same line after release: only the difference, off AVAILABLE, once.
        part.ebay["lineItems"][0]["refunds"].append({"amount": gbp(100), "refundId": "RF-2"})
        part.ebay["paymentSummary"]["refunds"].append({"amount": gbp(100), "refundId": "RF-2",
                                                       "refundStatus": "REFUNDED"})
        before = await row_count(part.order)
        assert (await sync(part))["status"] == "RECORDED"
        assert await refunded(seller_line) == 300
        assert [r["funds_status"] for r in await ledger(seller_line, "REFUND")] == ["PENDING", "AVAILABLE"]
        assert (await sync(part))["status"] == "ALREADY_RECORDED"
        assert (await row_count(part.order))[0] == before[0] + 1
        print("R4 part refund on one line: that line only, the rest released as usual; a second refund "
              "after release is added once, off AVAILABLE")

        # ---------------- R5: part refund without line detail on a two-card order -------------------------
        vague = await sell((seller, 600), (founder, 300))
        await ready_for_release(vague)
        vague.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        vague.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(150), "refundId": "RF-V",
                                                     "refundStatus": "REFUNDED"}]}
        await channel_alerts.raise_channel_alert(pool, channel_alerts.EBAY_REFUND_NOT_RECORDED, vague.ebay_id,
                                                 metadata={"order_id": str(vague.order)})
        before = await row_count(vague.order)
        out = await sync(vague)
        assert out["status"] == "NEEDS_REVIEW" and "without saying which card" in out["reason"], out
        assert await row_count(vague.order) == before  # nothing guessed
        hold = await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, vague.order)
        assert hold and hold[0]["severity"] == "CRITICAL" and hold[0]["metadata"]["unattributed_minor"] == 150
        assert set(hold[0]["metadata"]["owner_ids"]) == {str(seller), str(founder)}
        assert not await open_alerts(channel_alerts.EBAY_REFUND_NOT_RECORDED, vague.order)
        await funds_release.release_due_funds(pool, admin)
        assert not await released(vague.items[0]) and not await released(vague.items[1])
        async with user_connection(pool, admin, "release-direct") as connection:
            assert await funds_release.release_one(connection, vague.items[0], seller, vague.order) == 0
        async with user_connection(pool, admin, "payout-check") as connection:
            assert await connection.fetchval(auto_payouts.OPEN_PROBLEMS_SQL, seller,
                                             list(auto_payouts.PROBLEM_CODES)) == channel_alerts.EBAY_REFUND_NEEDS_REVIEW
        # Repeating the pass keeps the hold and writes nothing.
        assert (await sync(vague))["status"] == "NEEDS_REVIEW"
        assert await row_count(vague.order) == before
        # The founder puts it against the seller's card (whoever owns it); the re-read then lifts the hold.
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)),
                                  state=SimpleNamespace(request_id="founder-refund"))
        response = await ebay_refunds.record_ebay_refund_for_card(
            ebay_refunds.EbayRefundForCard(confirm="RECORD_EBAY_REFUND", order_item_id=vague.items[0],
                                           amount_minor=150, reference="case-7781"),
            request, SimpleNamespace(user_id=admin))
        assert response["refund"]["owner_id"] == str(seller) and response["refund"]["item_minor"] == 150
        assert response["ebay_check"]["status"] == "ALREADY_RECORDED", response
        assert not await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, vague.order)
        try:
            await ebay_refunds.record_ebay_refund_for_card(
                ebay_refunds.EbayRefundForCard(confirm="RECORD_EBAY_REFUND", order_item_id=vague.items[0],
                                               amount_minor=150, reference="case-7781"),
                request, SimpleNamespace(user_id=admin))
            raise AssertionError("the same founder refund was recorded twice")
        except ebay_refunds.HTTPException as exc:
            assert exc.status_code == 409
        await funds_release.release_due_funds(pool, admin)
        assert await released(vague.items[0]) and await released(vague.items[1])
        print("R5 two-card part refund without line detail: nothing guessed, critical hold blocks release and "
              "payout; founder puts it on the seller's card, hold lifts, release goes ahead")

        # ---------------- R6: one card, order-level part refund -------------------------------------------
        single = await sell((seller, 500))
        await ready_for_release(single, deliver=False)
        single.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        single.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(100), "refundStatus": "REFUNDED"}]}
        out = await sync(single)
        assert out["status"] == "RECORDED", out
        assert (await ledger(single.items[0], "REFUND"))[0]["source_key"] == \
            f"refund:{single.items[0]}:ebay:{single.ebay_id}:order:to:100"
        print("R6 one-card order: eBay's order-level part refund put against the only card")

        # ---------------- R7: unusable and still-processing refunds ---------------------------------------
        odd = await sell((seller, 500))
        await ready_for_release(odd, deliver=False)
        odd.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        odd.ebay["paymentSummary"] = {"refunds": [{"amount": {"value": "1.00", "currency": "USD"},
                                                   "refundStatus": "REFUNDED"}]}
        before = await row_count(odd.order)
        assert (await sync(odd))["status"] == "NEEDS_REVIEW"
        assert await row_count(odd.order) == before
        odd.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(100), "refundStatus": "PENDING"}]}
        assert (await sync(odd))["status"] == "NEEDS_REVIEW"
        assert await row_count(odd.order) == before
        odd.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(100), "refundStatus": "REFUNDED"}]}
        assert (await sync(odd))["status"] == "RECORDED"
        assert not await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, odd.order)
        print("R7 non-GBP or still-processing eBay refund: held, nothing written; recorded once eBay confirms")

        # ---------------- R8: two passes at once -----------------------------------------------------------
        race = await sell((seller, 450), (founder, 350))
        await ready_for_release(race, deliver=False)
        race.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        outcomes = await asyncio.gather(sync(race), sync(race))
        assert sorted(o["status"] for o in outcomes) == ["ALREADY_RECORDED", "RECORDED"], outcomes
        assert await refunded(race.items[0]) == 450 and await refunded(race.items[1]) == 350
        assert len(await ledger(race.items[0], "REFUND")) == 1
        assert len(await ledger(race.items[0], "SHIPPING_REFUND")) == 1
        print("R8 two passes at once: one set of refund rows")

        # ---------------- R9: the daily re-read --------------------------------------------------------------
        async def recheck(sale):
            await db.execute("update tcg.order_item_reconciliations set fees_reconciled_at=now()-interval '2 days' "
                             "where order_id=$1", sale.order)
            await db.execute("update tcg.ebay_fee_checks set next_recheck_at=now()-interval '1 second' "
                             "where order_id=$1", sale.order)
            report = await ebay_fees.recheck_recorded_fees(pool, admin, client=ebay, limit=500)
            return next(o for o in report["orders"] if o["order_id"] == str(sale.order)) \
                if any(o["order_id"] == str(sale.order) for o in report["orders"]) else None, report

        daily_full = await sell((seller, 420))
        await ready_for_release(daily_full, deliver=False)
        daily_full.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        mine, _ = await recheck(daily_full)
        assert mine and mine["status"] == "REFUND_HANDLED", mine
        assert await refunded(daily_full.items[0]) == 420
        assert await db.fetchval("select recheck_stopped_at is not null from tcg.ebay_fee_checks where order_id=$1",
                                 daily_full.order)

        daily_vague = await sell((seller, 420), (founder, 380))
        await ready_for_release(daily_vague, deliver=False)
        daily_vague.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        daily_vague.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(50), "refundStatus": "REFUNDED"}]}
        mine, _ = await recheck(daily_vague)
        assert mine and mine["status"] == "REFUND_NEEDS_REVIEW", mine
        assert await db.fetchval("select recheck_stopped_at is null from tcg.ebay_fee_checks where order_id=$1",
                                 daily_vague.order)
        assert await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, daily_vague.order)

        broken = await sell((seller, 410))
        await ready_for_release(broken, deliver=False)
        broken.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        real_apply = ebay_refunds.apply_ebay_refunds

        async def failing_apply(*args, **kwargs):
            raise RuntimeError("simulated failure while recording")

        ebay_refunds.apply_ebay_refunds = failing_apply
        try:
            mine, report = await recheck(broken)
        finally:
            ebay_refunds.apply_ebay_refunds = real_apply
        assert report["refund_not_recorded"] >= 1, report
        assert await refunded(broken.items[0]) == 0
        assert (await open_alerts(channel_alerts.EBAY_REFUND_NOT_RECORDED, broken.order))[0]["severity"] == "CRITICAL"
        # Fixed on the next pass: recorded, and the alert closes.
        mine, _ = await recheck(broken)
        assert mine and mine["status"] == "REFUND_HANDLED", mine
        assert not await open_alerts(channel_alerts.EBAY_REFUND_NOT_RECORDED, broken.order)
        print("R9 daily re-read: full refund recorded and re-reading stops; vague part refund held and re-read "
              "continues; a failure alerts EBAY_REFUND_NOT_RECORDED and the next pass records and closes it")

        # ---------------- PR #1216 review fixes -------------------------------------------------------------
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)),
                                  state=SimpleNamespace(request_id="review-fixes"))

        async def postage_of(item):
            return int(await db.fetchval(
                "select coalesce(sum(amount_minor),0) from tcg.financial_ledger_entries "
                "where order_item_id=$1 and entry_type='SHIPPING_REVENUE'", item))

        # R10: the founder refunds the card with refunds.py, then eBay shows the full refund: only the
        # postage is added, the card is not refunded twice. (A single refunds.py refund of card + postage
        # is refused by the commission trigger, which caps REFUND rows at the card's sale price; that is
        # main's behaviour and unchanged here.)
        own = await sell((founder, 1000))
        await ready_for_release(own, deliver=False)
        item = own.items[0]
        postage = await postage_of(item)
        assert postage == 290, postage
        await manual_refunds.create_refund(
            item, manual_refunds.RefundCreate(reference="manual-card", amount_minor=1000),
            request, SimpleNamespace(user_id=admin))
        own.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        out = await sync(own)
        assert out["status"] == "RECORDED" and out["full"], out
        assert await refunded(item) == 1000
        assert [r["amount_minor"] for r in await ledger(item, "SHIPPING_REFUND")] == [-postage]
        before = await row_count(own.order)
        assert (await sync(own))["status"] == "ALREADY_RECORDED"
        assert await row_count(own.order) == before
        # And the other way round: eBay's postage refund first, refunds.py cannot give it back again.
        other = await sell((founder, 800))
        await ready_for_release(other, deliver=False)
        other.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        assert (await sync(other))["status"] == "RECORDED"
        try:
            await manual_refunds.create_refund(
                other.items[0], manual_refunds.RefundCreate(reference="manual-postage-again", amount_minor=290),
                request, SimpleNamespace(user_id=admin))
            raise AssertionError("postage eBay already refunded was refunded again")
        except manual_refunds.HTTPException as exc:
            assert exc.status_code == 422, exc.detail
        print("R10 refunds.py card refund then eBay full refund: only postage added (and eBay's postage refund "
              "cannot be given back again by refunds.py)")

        # R11: the founder put a refund on card A; eBay then names card B for it: nothing more, hold stays.
        twice = await sell((seller, 600), (founder, 300))
        await ready_for_release(twice, deliver=False)
        twice.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        twice.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(300), "refundStatus": "REFUNDED"}]}
        assert (await sync(twice))["status"] == "NEEDS_REVIEW"
        response = await ebay_refunds.record_ebay_refund_for_card(
            ebay_refunds.EbayRefundForCard(confirm="RECORD_EBAY_REFUND", order_item_id=twice.items[0],
                                           amount_minor=300, reference="case-twice"),
            request, SimpleNamespace(user_id=admin))
        assert response["ebay_check"]["status"] == "ALREADY_RECORDED", response
        twice.ebay["lineItems"][1]["refunds"] = [{"amount": gbp(300), "refundId": "RF-B"}]
        before = await row_count(twice.order)
        out = await sync(twice)
        assert out["status"] == "NEEDS_REVIEW" and "more refund on this order than eBay shows" in out["reason"], out
        assert await row_count(twice.order) == before
        assert await refunded(twice.items[0]) == 300 and await refunded(twice.items[1]) == 0
        hold = await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, twice.order)
        assert hold and hold[0]["metadata"]["drop_rate_refunded_minor"] == 300, hold
        print("R11 eBay names another card for a refund the founder already placed: nothing written, hold open")

        # R12: order-level and line-level refunds that differ: line recorded, the rest held.
        split = await sell((seller, 600), (founder, 300))
        await ready_for_release(split, deliver=False)
        split.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        split.ebay["lineItems"][0]["refunds"] = [{"amount": gbp(300), "refundId": "RF-L"}]
        split.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(200), "refundId": "RF-O",
                                                     "refundStatus": "REFUNDED"}]}
        out = await sync(split)
        assert out["status"] == "NEEDS_REVIEW" and "do not agree" in out["reason"], out
        assert await refunded(split.items[0]) == 300 and await refunded(split.items[1]) == 0
        hold = await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, split.order)
        assert hold and (hold[0]["metadata"]["ebay_order_refunds_minor"],
                         hold[0]["metadata"]["ebay_line_refunds_minor"]) == (200, 300), hold
        print("R12 eBay order refunds 2.00 and card refunds 3.00: the named 3.00 recorded, the order held")

        # R13: a part refund before the fee; the fee is still recorded; refunds watched past the fee window.
        late_part = await sell((seller, 500), fee="1.10")
        item = late_part.items[0]
        late_part.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        late_part.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(100), "refundStatus": "REFUNDED"}]}
        assert (await sync(late_part))["status"] == "RECORDED"
        assert await order_status(late_part.order) == "PARTIALLY_REFUNDED"
        report = await ebay_fees.reconcile_ebay_order_fees(pool, admin, client=ebay, order_ids=[late_part.order])
        assert report["recorded"] == 1, report
        assert sum(r["amount_minor"] for r in await ledger(item, "PLATFORM_FEE")) == -110
        await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
        await post_and_deliver(item, seller)
        await funds_release.release_due_funds(pool, admin)
        assert await released(item)
        # 40 days after the fee: the fee re-read no longer reads it, the refund watch still does.
        await db.execute("update tcg.order_item_reconciliations set fees_reconciled_at=now()-interval '40 days' "
                         "where order_id=$1", late_part.order)
        late_part.ebay["paymentSummary"]["refunds"].append({"amount": gbp(150), "refundStatus": "REFUNDED"})
        recheck_report = await ebay_fees.recheck_recorded_fees(pool, admin, client=ebay, limit=500)
        assert all(o["order_id"] != str(late_part.order) for o in recheck_report["orders"])
        assert await refunded(item) == 100
        watch = await ebay_refunds.watch_ebay_refunds(pool, admin, client=ebay, bucket=None, limit=500)
        assert watch["recorded"] >= 1, watch
        assert await refunded(item) == 250
        assert [r["funds_status"] for r in await ledger(item, "REFUND")] == ["PENDING", "AVAILABLE"]
        await ebay_refunds.watch_ebay_refunds(pool, admin, client=ebay, bucket=None, limit=500)
        assert await refunded(item) == 250  # read again: nothing more
        print("R13 part refund before the fee: fee recorded, line released; a refund 40 days after the fee "
              "is found by the refund watch and taken off AVAILABLE once")

        # R14: a hold that writes no refund rows still waits for a release holding the line's lock.
        racing = await sell((seller, 600), (founder, 300))
        await ready_for_release(racing, deliver=False)
        racing.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        racing.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(150), "refundStatus": "REFUNDED"}]}
        release_tx = db.transaction()
        await release_tx.start()
        await db.execute("select pg_advisory_xact_lock(hashtext($1))", str(racing.items[0]))
        task = asyncio.create_task(sync(racing))
        await asyncio.sleep(1.5)
        assert not task.done(), "the hold was decided while a release held the line's lock"
        await release_tx.commit()
        out = await asyncio.wait_for(task, timeout=30)
        assert out["status"] == "NEEDS_REVIEW" and out["writes"] == [], out
        print("R14 a hold with no refund rows waits for a release already holding the line's lock")

        # R15: the order also holds an item listed on eBay by hand, at twice the card's price.
        async def fee_of(sale):
            return -sum(r["amount_minor"] for r in await ledger(sale.items[0], "PLATFORM_FEE"))

        mixed = await sell((seller, 600), fee="3.00", by_hand=[("hand-1", 1200, 1)])
        await ready_for_release(mixed, deliver=False)
        assert await fee_of(mixed) == 100  # a third of 3.00, not all of it

        async def recheck(sale):
            async with user_connection(pool, admin, "recheck") as connection:
                return await ebay_fees.recheck_order_fee(connection, order_id=sale.order, ebay_order=sale.ebay)

        assert (await recheck(mixed))["status"] == "UNCHANGED"
        mixed.ebay["totalMarketplaceFee"]["value"] = "3.60"
        assert (await recheck(mixed))["status"] == "ADJUSTED" and await fee_of(mixed) == 120
        assert (await recheck(mixed))["status"] == "UNCHANGED"

        # eBay names the other item: nothing is taken from the card and nothing is held.
        mixed.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        mixed.ebay["lineItems"][1]["refunds"] = [{"amount": gbp(1200)}]
        mixed.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(1200), "refundStatus": "REFUNDED"}]}
        out = await sync(mixed)
        assert out["status"] == "ALREADY_RECORDED" and out["writes"] == [], out
        assert await refunded(mixed.items[0]) == 0
        assert not await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, mixed.order)

        # eBay does not say which item: never assumed to be the only recorded card.
        unsure = await sell((seller, 600), fee="3.00", by_hand=[("hand-2", 1200, 1)])
        await ready_for_release(unsure)
        unsure.ebay["orderPaymentStatus"] = "PARTIALLY_REFUNDED"
        unsure.ebay["paymentSummary"] = {"refunds": [{"amount": gbp(200), "refundStatus": "REFUNDED"}]}
        assert (await sync(unsure))["status"] == "NEEDS_REVIEW" and await refunded(unsure.items[0]) == 0
        await funds_release.release_due_funds(pool, admin)
        assert not await released(unsure.items[0])
        # What the founder's Dismiss button writes (action_required.action_required_decision).
        await as_admin("update tcg.action_required_items set status='DISMISSED',resolved_at=clock_timestamp(),"
                       "resolved_by_user_id=$3,version=version+1 where code=$1 and metadata->>'order_id'=$2",
                       channel_alerts.EBAY_REFUND_NEEDS_REVIEW, str(unsure.order), admin)
        for _ in range(2):  # the dismissal stands on every later read
            assert (await sync(unsure))["status"] == "ALREADY_RECORDED"
        assert not await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, unsure.order)
        unsure.ebay["paymentSummary"]["refunds"].append({"amount": gbp(50), "refundStatus": "REFUNDED"})
        assert (await sync(unsure))["status"] == "NEEDS_REVIEW"  # a further refund is a new question
        assert await open_alerts(channel_alerts.EBAY_REFUND_NEEDS_REVIEW, unsure.order)

        # The whole order refunded, eBay keeping 0.90 of 3.00: the card's third of what was kept.
        gone = await sell((seller, 600), fee="3.00", by_hand=[("hand-3", 1200, 1)])
        await ready_for_release(gone, deliver=False)
        gone.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        gone.ebay["totalMarketplaceFee"]["value"] = "0.90"
        out = await sync(gone)
        assert out["status"] == "RECORDED" and out["full"] is True, out
        assert await refunded(gone.items[0]) == 600 and await fee_of(gone) == 30
        print("R15 mixed order: the card pays only its share of eBay's fee; a refund on the by-hand item is not "
              "the card's; an unplaced refund is held until the founder dismisses it")

        print("eBay refunds PostgreSQL: cancellation, full before/after release, part with/without line detail, "
              "replay, race, seller and founder lines, release and payout hold passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
