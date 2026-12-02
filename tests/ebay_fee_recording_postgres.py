"""Disposable PostgreSQL test: eBay's fee is recorded once for every eBay sale.

Runs the real ``_record_ebay_order`` (shared-store path, the live one) and the
real ``ebay_fees`` module on production's order-path schema plus the eBay
migrations, with the real commission, immutability and audit triggers. eBay is
a fake that returns canned ``getOrder`` responses; nothing leaves this machine.

Covers: fee unknown at sale time, dry run, record, replay, two runs at once,
a founder's manual figure, eBay unreachable, unusual orders left for a person,
non-admin refused, switched off by default, and the seller's money: the fee
comes off exactly once and the 7-day release pays out sale - commission - fee.

Run in CI by .github/workflows/ebay-channel.yml.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException

from app import ebay_fees, ebay_refunds, ebay_sales, funds_release, sale_reconciliation
from app.ebay_sell_client import EbaySellApiError
from app.finance import allocate_minor

from ebay_channel_schema import World, connect


class FakeEbay:
    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.calls: list[str] = []
        self.fail = False

    async def get_order(self, order_id):
        self.calls.append(order_id)
        if self.fail:
            raise EbaySellApiError("eBay is down", retryable=True)
        return self.orders[order_id]


async def main():
    db, pool = await connect()
    try:
        world = World(db)
        await world.seed_accounts()
        admin, seller, founder = world.admin, world.seller, world.founder
        settings = SimpleNamespace(ebay_shared_store_owner_id=str(founder), ebay_fee_recording_enabled=False,
                                   catalogue_maintenance_actor_user_id=str(admin))
        ebay_sales.get_settings = lambda: settings
        ebay_fees.get_settings = lambda: settings
        ebay_refunds.get_settings = lambda: settings
        ebay = FakeEbay()

        async def sell(cards, *, fee=None, payment="PAID"):
            order_id = f"27-{uuid4().hex[:12]}"
            order = world.ebay_order(order_id, cards, fee=fee, payment=payment)
            ebay.orders[order_id] = order
            result = await ebay_sales._record_ebay_order(pool, order)
            assert result["action"] == "EBAY_ORDER_RECORDED", result
            return order_id, UUID(result["order_id"]), order

        async def fee_rows(order):
            return [dict(r) for r in await db.fetch(
                """select le.owner_id,le.order_item_id,le.amount_minor,le.funds_status,le.source_key
                   from tcg.financial_ledger_entries le where le.order_id=$1 and le.entry_type='PLATFORM_FEE'
                   order by le.amount_minor""", order)]

        async def confirmed(order):
            return await db.fetchval(
                "select count(*) from tcg.order_item_reconciliations where order_id=$1 "
                "and fees_reconciled_at is not null", order)

        async def run(**kwargs):
            return await ebay_fees.reconcile_ebay_order_fees(pool, admin, client=ebay, limit=50, **kwargs)

        async def due_now():
            # Stands in for the back-off time passing (tcg.ebay_fee_checks.next_check_at).
            await db.execute("update tcg.ebay_fee_checks set next_check_at=now()-interval '1 second'")

        # A. One eBay order with a seller's card (10% commission) and a founder's card (0%).
        seller_card = await world.card(seller, store_price=521, ebay_price=692)
        founder_card = await world.card(founder, store_price=137, ebay_price=259)
        ebay_id, order, ebay_order = await sell([seller_card, founder_card])
        assert await world.ledger_totals(seller_card["item"]) == {
            "SALE_REVENUE": 692, "SHIPPING_REVENUE": 212, "COMMISSION": -69}
        assert await world.ledger_totals(founder_card["item"]) == {"SALE_REVENUE": 259, "SHIPPING_REVENUE": 78}
        print("A sale recorded on eBay for two owners; no fee row yet (this is main today)")

        # B. eBay has not worked the fee out yet: nothing is written, the sale stays unconfirmed.
        report = await run()
        assert (report["checked"], report["waiting"], report["recorded"]) == (1, 1, 0), report
        assert await fee_rows(order) == [] and await confirmed(order) == 0
        check = await db.fetchrow("select * from tcg.ebay_fee_checks where order_id=$1", order)
        assert (check["last_status"], check["attempts"], check["given_up_at"]) == ("WAITING", 1, None), dict(check)
        assert check["next_check_at"] > check["last_checked_at"]
        assert (await run())["checked"] == 0  # backing off: not asked again within the hour
        ebay_order["totalMarketplaceFee"] = {"value": "0.00", "currency": "GBP"}
        await due_now()
        assert (await run())["waiting"] == 1 and await fee_rows(order) == []
        assert await db.fetchval("select attempts from tcg.ebay_fee_checks where order_id=$1", order) == 2
        print("B fee not known yet (missing, then 0.00): nothing written, will be asked again")

        # C. Dry run: says what it would write, writes nothing.
        ebay_order["totalMarketplaceFee"] = {"value": "1.71", "currency": "GBP"}
        before = await db.fetchval("select count(*) from tcg.financial_ledger_entries")
        audit_before = await db.fetchval("select count(*) from tcg.audit_events")
        await due_now()
        checks_before = [dict(r) for r in await db.fetch("select * from tcg.ebay_fee_checks order by order_id")]
        report = await run(dry_run=True)
        assert report["dry_run"] and report["would_record"] == 1 and report["recorded"] == 0, report
        planned = {line["owner_id"]: line["fee_minor"] for line in report["orders"][0]["lines"]}
        assert planned == {str(seller): 124, str(founder): 47}, planned
        assert await db.fetchval("select count(*) from tcg.financial_ledger_entries") == before
        assert await db.fetchval("select count(*) from tcg.audit_events") == audit_before
        assert [dict(r) for r in await db.fetch("select * from tcg.ebay_fee_checks order by order_id")]             == checks_before
        assert await confirmed(order) == 0
        print("C dry run: 1.71 would split 1.24 / 0.47, nothing written")

        # D. Switched off by default: neither the hourly pass nor the sale-time hook writes.
        assert await ebay_fees.run_ebay_fee_pass(pool, admin) == {}
        await ebay_fees.record_fee_after_notification(pool, {"order_id": str(order)}, ebay_order)
        assert await fee_rows(order) == []
        print("D recording is off until the owner switches it on")

        # E. Switched on: the sale-time hook records it, against each line's own owner.
        settings.ebay_fee_recording_enabled = True
        await ebay_fees.record_fee_after_notification(pool, {"order_id": str(order)}, ebay_order)
        rows = await fee_rows(order)
        assert [(r["owner_id"], r["amount_minor"], r["funds_status"]) for r in rows] == [
            (seller, -124, "PENDING"), (founder, -47, "PENDING")], rows
        assert allocate_minor(171, [692, 259]) == [124, 47]
        assert {r["source_key"] for r in rows} == {
            f"ebay-fee:{ebay_id}:line-{seller_card['tag']}", f"ebay-fee:{ebay_id}:line-{founder_card['tag']}"}
        items = {r["inventory_id"]: r["id"] for r in await db.fetch(
            "select id,inventory_id from tcg.order_items where order_id=$1", order)}
        assert {r["order_item_id"] for r in rows} == set(items.values())
        assert await confirmed(order) == 2
        assert await db.fetchval("select distinct fees_source from tcg.order_item_reconciliations "
                                 "where order_id=$1", order) == "EBAY_ORDER_TOTAL_MARKETPLACE_FEE:171"
        assert await world.ledger_totals(seller_card["item"]) == {
            "SALE_REVENUE": 692, "SHIPPING_REVENUE": 212, "COMMISSION": -69, "PLATFORM_FEE": -124}
        print("E fee recorded: seller line -1.24, founder line -0.47, same order and order items")

        # F. Replays: the notification again, the hourly pass again, and a changed eBay figure.
        await ebay_fees.record_fee_after_notification(pool, {"order_id": str(order)}, ebay_order)
        report = await run()
        assert report["checked"] == 0, report
        again = await ebay_fees.record_fee_for_order(pool, admin, order_id=order, ebay_order=ebay_order,
                                                     request_id="replay")
        assert again["status"] == "ALREADY_RECORDED" and again["matches_ebay"] is True, again
        ebay_order["totalMarketplaceFee"]["value"] = "1.99"
        changed = await ebay_fees.record_fee_for_order(pool, admin, order_id=order, ebay_order=ebay_order,
                                                       request_id="replay")
        assert changed["status"] == "ALREADY_RECORDED" and changed["matches_ebay"] is False, changed
        assert await fee_rows(order) == rows
        replay = await ebay_sales._record_ebay_order(pool, world.ebay_order(ebay_id, [seller_card, founder_card]))
        assert replay["action"] == "ORDER_ALREADY_RECORDED"
        assert await fee_rows(order) == rows
        print("F replayed notification, repeated pass and a changed eBay figure: no second row, nothing altered")

        # G. Two runs at the same moment record the fee once.
        race_card = await world.card(seller, store_price=6000, ebay_price=6872)
        race_id, race_order, race_ebay = await sell([race_card], fee="8.46")
        outcomes = await asyncio.gather(*[
            ebay_fees.record_fee_for_order(pool, admin, order_id=race_order, ebay_order=race_ebay,
                                           request_id=f"race-{i}") for i in range(4)])
        assert sorted(o["status"] for o in outcomes) == ["ALREADY_RECORDED"] * 3 + ["RECORDED"], outcomes
        assert [r["amount_minor"] for r in await fee_rows(race_order)] == [-846]
        print("G four runs at once: recorded once")

        # H. A founder's manual figure is never overwritten or added to.
        manual_card = await world.card(founder, store_price=448, ebay_price=448)
        manual_id, manual_order, manual_ebay = await sell([manual_card], fee="0.83")
        manual_item = await db.fetchval("select id from tcg.order_items where order_id=$1", manual_order)
        await db.execute(
            "insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,"
            "currency,funds_status,source_key) values($1,$2,$3,'PLATFORM_FEE',-90,'GBP','PENDING',$4)",
            founder, manual_order, manual_item, f"ebay-manual-fee:{manual_order}:{manual_item}:ref:90")
        await db.execute(
            "insert into tcg.order_item_reconciliations(order_item_id,order_id,owner_id,fees_reconciled_at,"
            "fees_source) values($1,$2,$3,now(),'MANUAL_EBAY_FEES:ref:AMOUNT:90')", manual_item, manual_order, founder)
        kept = await ebay_fees.record_fee_for_order(pool, admin, order_id=manual_order, ebay_order=manual_ebay,
                                                    request_id="manual")
        assert kept["status"] == "ALREADY_RECORDED" and kept["matches_ebay"] is False, kept
        assert [r["amount_minor"] for r in await fee_rows(manual_order)] == [-90]
        print("H founder's manual eBay fee left exactly as entered")

        # I. eBay cannot be reached: nothing written, recorded on the next run.
        down_card = await world.card(seller, store_price=137, ebay_price=259)
        down_id, down_order, down_ebay = await sell([down_card], fee="0.92")
        ebay.fail = True
        report = await run()
        assert report["fetch_failed"] == 1 and report["recorded"] == 0, report
        assert await fee_rows(down_order) == []
        ebay.fail = False
        await due_now()
        report = await run()
        assert report["recorded"] == 1 and report["recorded_minor"] == 92, report
        assert await db.fetchval("select last_status from tcg.ebay_fee_checks where order_id=$1",
                                 down_order) == "RECORDED"
        assert [r["amount_minor"] for r in await fee_rows(down_order)] == [-92]
        print("I eBay unreachable: nothing written, picked up on the next run")

        # J. Unusual orders are left for a person; nothing is written for them.
        odd_card = await world.card(seller, store_price=500, ebay_price=650)
        odd_id, odd_order, odd_ebay = await sell([odd_card], fee="0.99")
        for change, expected in (
            ({"orderPaymentStatus": "FULLY_REFUNDED"}, "REVIEW"),
            ({"orderPaymentStatus": "PENDING"}, "WAITING"),
            ({"cancelStatus": {"cancelState": "CANCELED"}}, "REVIEW"),
            ({"totalMarketplaceFee": {"value": "0.99", "currency": "USD"}}, "REVIEW"),
            ({"totalMarketplaceFee": {"value": "abc", "currency": "GBP"}}, "REVIEW"),
            ({"totalMarketplaceFee": {"value": "-1.00", "currency": "GBP"}}, "REVIEW"),
            ({"totalMarketplaceFee": {"value": "9.40", "currency": "GBP"}}, "REVIEW"),  # = sale + postage
            ({"orderId": "27-someone-elses-order"}, "REVIEW"),
        ):
            outcome = await ebay_fees.record_fee_for_order(
                pool, admin, order_id=odd_order, ebay_order={**odd_ebay, **change}, request_id="odd")
            assert outcome["status"] == expected, (change, outcome)
        await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
        await db.execute("update tcg.orders set status='REFUNDED' where id=$1", odd_order)
        await db.execute("select set_config('tcg.user_id','',false)")
        outcome = await ebay_fees.record_fee_for_order(pool, admin, order_id=odd_order, ebay_order=odd_ebay,
                                                       request_id="odd")
        assert outcome["status"] == "REVIEW", outcome
        assert await fee_rows(odd_order) == [] and await confirmed(odd_order) == 0
        report = await run()
        assert report["needs_review"] == 1 and report["recorded"] == 0, report
        print("J refunded, cancelled, unpaid, non-GBP, invalid, too-large and mismatched orders: nothing written")

        # K. Only a platform admin can record fees.
        try:
            await ebay_fees.record_fee_for_order(pool, world.seller_user, order_id=odd_order, ebay_order=odd_ebay,
                                                 request_id="seller")
        except HTTPException as exc:
            assert exc.status_code == 403
        else:
            raise AssertionError("a seller recorded a fee")
        try:
            await ebay_fees.reconcile_ebay_order_fees(pool, world.seller_user, client=ebay)
        except HTTPException as exc:
            assert exc.status_code == 403
        else:
            raise AssertionError("a seller ran the fee pass")
        print("K sellers cannot record fees")

        # L. Backfill by named order (the owner-approved apply step) touches only that order.
        first = await world.card(seller, store_price=300, ebay_price=420)
        second = await world.card(seller, store_price=300, ebay_price=420)
        _, first_order, _ = await sell([first], fee="1.10")
        _, second_order, _ = await sell([second], fee="1.10")
        report = await run(order_ids=[first_order])
        assert report["checked"] == 1 and report["recorded"] == 1, report
        assert len(await fee_rows(first_order)) == 1 and await fee_rows(second_order) == []
        print("L backfill apply records only the orders named")

        # M. The seller's money: the fee is taken off once, and the 7-day release pays exactly the rest.
        seller_item = items[seller_card["item"]]
        pending = await db.fetchval(
            "select sum(amount_minor) from tcg.financial_ledger_entries where order_item_id=$1 "
            "and funds_status='PENDING'", seller_item)
        assert pending == 692 + 212 - 69 - 124 == 711
        await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
        await db.execute(
            """insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,delivered_at,
                 delivered_source,created_by_user_id)
               values($1,$2,'SELF',now()-interval '11 days',now()-interval '9 days','CARRIER',$3)""",
            seller_item, seller, admin)
        await db.execute("select set_config('tcg.user_id','',false)")
        # Postage is confirmed automatically for a seller's eBay line, as for Shopify (Drop Rate pays the
        # label, nothing is deducted); nothing is marked by hand. The founder's own line keeps the manual route.
        await sale_reconciliation.reconcile_sales(pool, admin)
        assert await db.fetchval("select shipping_cost_source from tcg.order_item_reconciliations "
                                 "where order_item_id=$1", seller_item) == sale_reconciliation.POSTAGE_SOURCE
        assert await db.fetchval("select shipping_cost_reconciled_at from tcg.order_item_reconciliations "
                                 "where order_item_id=$1", items[founder_card["item"]]) is None
        await funds_release.release_due_funds(pool, admin)
        by_status = {r["funds_status"]: r["total"] for r in await db.fetch(
            "select funds_status,sum(amount_minor)::bigint total from tcg.financial_ledger_entries "
            "where order_item_id=$1 group by 1", seller_item)}
        assert by_status == {"PENDING": 0, "AVAILABLE": 711}, by_status
        await funds_release.release_due_funds(pool, admin)
        await ebay_fees.record_fee_after_notification(pool, {"order_id": str(order)}, ebay_order)
        assert await db.fetchval("select sum(amount_minor) from tcg.financial_ledger_entries "
                                 "where order_item_id=$1", seller_item) == 711
        print("M seller's 7.11 = 6.92 sale + 2.12 postage share - 0.69 commission - 1.24 eBay fee, released once")

        print("eBay fee recording PostgreSQL: waiting, dry run, record, replay, race, manual, outage, review, "
              "admin-only, backfill, release passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
