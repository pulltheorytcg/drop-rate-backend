"""Disposable PostgreSQL test: review fixes for PR #1204 (eBay fees), findings B, C, D and E.

Same schema and fake eBay as tests/ebay_fee_recording_postgres.py (production's
order path, the real eBay migrations and the new, not yet applied
20261202170000_ebay_fee_checks.sql). Nothing leaves this machine.

B  30 orders that need a person never stop a new sale getting its fee: before
   the migration (newest first) and after it (back-off, never-checked first,
   bounded tries, one founder alert per order).
C  refunds.py gives a founder's eBay fee back once on a full refund, flags a
   part refund with the amounts, refuses a replay, and keeps the bucket rule
   after release; the daily re-read uses the fee eBay kept when it shows it.
D  a changed eBay figure becomes an adjusting row while unreleased (original
   never edited), is flagged after release, and re-reading is bounded.
E  a seller's eBay sale goes fee -> posted -> delivered -> released with no
   manual marking; a refunded one is not released.

Run in CI by .github/workflows/ebay-channel.yml (before the cross-channel test,
which adds Shopify orders the postage job would try to import fees for).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException

from app import channel_alerts, ebay_fees, ebay_refunds, ebay_sales, funds_release, order_posting, refunds, sale_reconciliation
from app.db import user_connection
from app.ebay_sell_client import EbaySellApiError
from app.finance import allocate_minor

from ebay_channel_schema import World, connect


class FakeEbay:
    def __init__(self):
        self.orders: dict[str, dict] = {}

    async def get_order(self, order_id):
        if order_id not in self.orders:
            raise EbaySellApiError("not this test's order", retryable=False)
        return self.orders[order_id]


async def main():
    db, pool = await connect()
    try:
        world = World(db)
        await world.seed_accounts()
        admin, seller, founder = world.admin, world.seller, world.founder
        settings = SimpleNamespace(ebay_shared_store_owner_id=str(founder), ebay_fee_recording_enabled=True,
                                   catalogue_maintenance_actor_user_id=str(admin))
        for module in (ebay_sales, ebay_fees, ebay_refunds, channel_alerts):
            module.get_settings = lambda: settings
        ebay = FakeEbay()

        async def as_admin(sql, *args):
            await db.execute("select set_config('tcg.user_id',$1,false)", str(admin))
            try:
                return await db.execute(sql, *args)
            finally:
                await db.execute("select set_config('tcg.user_id','',false)")

        async def sell(owner, *, price=692, fee="1.40", newest=False):
            card = await world.card(owner, store_price=price - 100, ebay_price=price, on_shopify=False)
            ebay_id = f"27-{uuid4().hex[:12]}"
            order = world.ebay_order(ebay_id, [card], fee=fee)
            ebay.orders[ebay_id] = order
            result = await ebay_sales._record_ebay_order(pool, order)
            assert result["action"] == "EBAY_ORDER_RECORDED", result
            order_id = UUID(result["order_id"])
            item = await db.fetchval("select id from tcg.order_items where order_id=$1", order_id)
            if newest:
                await as_admin("update tcg.orders set placed_at=now() where id=$1", order_id)
            return SimpleNamespace(ebay_id=ebay_id, order=order_id, item=item, ebay=order, card=card, owner=owner)

        async def run(limit=25, **kwargs):
            return await ebay_fees.reconcile_ebay_order_fees(pool, admin, client=ebay, limit=limit, **kwargs)

        async def due_now():
            await db.execute("update tcg.ebay_fee_checks set next_check_at=now()-interval '1 second' "
                             "where given_up_at is null")

        async def fee_rows(item):
            return [dict(r) for r in await db.fetch(
                "select amount_minor,funds_status,source_key from tcg.financial_ledger_entries "
                "where order_item_id=$1 and entry_type='PLATFORM_FEE' order by created_at,source_key", item)]

        async def fee_total(item):
            return int(await db.fetchval("select coalesce(sum(amount_minor),0) from tcg.financial_ledger_entries "
                                         "where order_item_id=$1 and entry_type='PLATFORM_FEE'", item))

        async def released(item):
            return await db.fetchval("select exists(select 1 from tcg.financial_ledger_entries where source_key=$1)",
                                     funds_release.release_keys(item)[1])

        async def alerts(code):
            return [dict(r) for r in await db.fetch(
                "select title,severity,metadata from tcg.action_required_items where code=$1 and status='OPEN'",
                code)]

        async def post_and_deliver(sale, days_ago=8):
            # The way PR #1206 records an eBay card: a posted row, then delivery via record_delivered
            # (its refresh_ebay_deliveries assumes delivery 5 days after posting).
            posted = datetime.now(timezone.utc) - timedelta(days=days_ago + 5)
            await as_admin(
                "insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,"
                "tracking_source,created_by_user_id) values($1,$2,'SELF',$3,'FOUNDER',$4)",
                sale.item, sale.owner, posted, admin)
            async with user_connection(pool, admin, "deliver") as connection:
                assert await order_posting.record_delivered(
                    connection, sale.item, posted + timedelta(days=5), "ASSUMED",
                    "No carrier delivery update within 5 days of posting", admin)

        async def record_refund_directly(sale, amount, *, available):
            # How a refund arrives for a seller's line (no eBay refund import exists yet): event + ledger row.
            reference = f"test-refund-{uuid4().hex[:8]}"
            await as_admin(
                "insert into tcg.refund_events(owner_id,order_id,order_item_id,inventory_id,source_reference,"
                "amount_minor) values($1,$2,$3,$4,$5,$6)",
                sale.owner, sale.order, sale.item, sale.card["item"], reference, amount)
            await as_admin(
                "insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,"
                "currency,funds_status,source_key,available_at) values($1,$2,$3,'REFUND',$4,'GBP',$5,$6,"
                "case when $5='AVAILABLE' then now() end)",
                sale.owner, sale.order, sale.item, -amount, "AVAILABLE" if available else "PENDING",
                f"refund:{sale.item}:{reference}")
            await as_admin("update tcg.orders set status='REFUNDED' where id=$1", sale.order)

        def refund_request():
            return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)),
                                   state=SimpleNamespace(request_id=f"refund-{uuid4().hex[:6]}"))

        async def founder_refund(sale, amount, reference):
            return await refunds.create_refund(
                sale.item, refunds.RefundCreate(reference=reference, amount_minor=amount, reason="test"),
                refund_request(), SimpleNamespace(user_id=admin))

        # ---------------- B: stuck orders never stop a new sale --------------------------------------
        stuck = []
        for index in range(30):
            sale = await sell(seller, price=300 + index, fee="0.50")
            sale.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"  # refunded on eBay: left for a person
            await as_admin("update tcg.orders set placed_at=now()-make_interval(days => 10, mins => $2) "
                           "where id=$1", sale.order, 30 - index)
            stuck.append(sale)
        stuck_ids = {str(s.order) for s in stuck}

        # Before the migration is applied: the pass must still reach a new sale.
        await db.execute("alter table tcg.ebay_fee_checks rename to ebay_fee_checks_parked")
        try:
            first_new = await sell(seller, fee="1.40", newest=True)
            report = await run()
            assert report["checked"] == 25 and report["recorded"] == 1, report
            assert [r["amount_minor"] for r in await fee_rows(first_new.item)] == [-140]
        finally:
            await db.execute("alter table tcg.ebay_fee_checks_parked rename to ebay_fee_checks")
        print("B1 no checks table yet: newest first, the new sale got its fee past 30 stuck orders")

        # With the table: every order gets a marker and backs off; a new sale is taken first.
        for _ in range(10):
            if (await run(limit=25))["checked"] == 0:
                break
        else:
            raise AssertionError("the pass never settled")
        marker = await db.fetchrow("select * from tcg.ebay_fee_checks where order_id=$1", stuck[0].order)
        assert (marker["last_status"], marker["attempts"]) == ("REVIEW", 1), dict(marker)
        assert "refund" in marker["reason"].lower()
        assert marker["next_check_at"] - marker["last_checked_at"] == timedelta(hours=1)
        await due_now()  # all 30 stuck orders (and any others) are due again at the same moment
        second_new = await sell(seller, fee="2.10")
        report = await run(limit=25)
        assert report["orders"][0]["order_id"] == str(second_new.order), report["orders"][0]
        assert [r["amount_minor"] for r in await fee_rows(second_new.item)] == [-210]
        print("B2 30 due stuck orders: the never-checked new sale is taken first and gets its fee")

        # Bounded: after MAX_TRIES the order is given up once, with one founder alert, and not tried again.
        limit_tries = ebay_fees.MAX_TRIES["REVIEW"]
        for _ in range(limit_tries + 2):
            await due_now()
            await run(limit=500)
            attempts = await db.fetchval("select attempts from tcg.ebay_fee_checks where order_id=$1",
                                         stuck[0].order)
            row = await db.fetchrow("select next_check_at-last_checked_at as wait from tcg.ebay_fee_checks "
                                    "where order_id=$1", stuck[0].order)
            assert row["wait"] == timedelta(hours=ebay_fees.backoff_hours(attempts)), (attempts, row["wait"])
        given_up = {str(r["order_id"]): r["attempts"] for r in await db.fetch(
            "select order_id,attempts from tcg.ebay_fee_checks where given_up_at is not null")}
        assert stuck_ids <= set(given_up) and {given_up[i] for i in stuck_ids} == {limit_tries}, given_up
        raised = [a for a in await alerts(channel_alerts.EBAY_FEE_NOT_RECORDED)
                  if a["metadata"]["order_id"] in stuck_ids]
        assert len(raised) == 30 and {a["severity"] for a in raised} == {"HIGH"}
        await due_now()
        assert not stuck_ids & {o["order_id"] for o in (await run(limit=500))["orders"]}
        print(f"B3 stuck orders back off 1h,2h,4h..., stop after {limit_tries} tries, one founder alert each")

        # ---------------- E: seller's eBay sale released with no manual marking -----------------------
        sale = await sell(seller, price=692, fee="1.40")
        assert (await run(order_ids=[sale.order]))["recorded"] == 1
        await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
        rec = await db.fetchrow("select * from tcg.order_item_reconciliations where order_item_id=$1", sale.item)
        assert rec["shipping_cost_source"] == "DROP_RATE_PAYS_POSTAGE"
        assert rec["fees_source"] == "EBAY_ORDER_TOTAL_MARKETPLACE_FEE:140"
        await post_and_deliver(sale)
        await funds_release.release_due_funds(pool, admin)
        assert await released(sale.item)
        by_status = {r["funds_status"]: r["total"] for r in await db.fetch(
            "select funds_status,sum(amount_minor)::bigint total from tcg.financial_ledger_entries "
            "where order_item_id=$1 group by 1", sale.item)}
        assert by_status == {"PENDING": 0, "AVAILABLE": 692 + 290 - 69 - 140}, by_status
        released_sale = sale

        refunded = await sell(seller, price=500, fee="0.99")
        await run(order_ids=[refunded.order])
        await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
        await post_and_deliver(refunded)
        await record_refund_directly(refunded, 500, available=False)
        await funds_release.release_due_funds(pool, admin)
        assert not await released(refunded.item)
        print("E eBay sale: fee recorded, postage confirmed automatically, delivered, released; refunded one held")

        # ---------------- C: refunds give the eBay fee back once ----------------------------------------
        full = await sell(founder, price=692, fee="1.40")
        await run(order_ids=[full.order])
        response = await founder_refund(full, 692, "R-FULL")
        outcome = response["ebay_fee"]
        assert (outcome["status"], outcome["reversed_minor"], outcome["in_full"]) == ("REVERSED", 140, True), outcome
        assert await fee_total(full.item) == 0
        rows = await fee_rows(full.item)
        assert rows[-1]["source_key"] == ebay_fees.fee_reversal_key(full.item) and rows[-1]["amount_minor"] == 140
        refund_bucket = await db.fetchval("select funds_status from tcg.financial_ledger_entries "
                                          "where order_item_id=$1 and entry_type='REFUND'", full.item)
        assert rows[-1]["funds_status"] == refund_bucket
        assert any(a["metadata"]["order_item_id"] == str(full.item)
                   for a in await alerts(channel_alerts.EBAY_FEE_REVERSED_IN_FULL))
        print("C1 full refund: founder's eBay fee given back once, in the refund's bucket, founder alerted")

        try:
            await founder_refund(full, 1, "R-FULL")
        except HTTPException as exc:
            assert exc.status_code == 409
        else:
            raise AssertionError("a replayed refund was accepted")
        async with user_connection(pool, admin, "replay") as connection:
            again = await ebay_fees.reverse_fee_after_refund(connection, order_item_id=full.item)
        assert again["status"] == "ALREADY_REVERSED"
        full.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        async with user_connection(pool, admin, "replay") as connection:
            handled = await ebay_fees.recheck_order_fee(connection, order_id=full.order, ebay_order=full.ebay)
        assert handled["status"] == "REFUND_HANDLED"
        assert [r["status"] for r in handled["reversals"]] == ["ALREADY_REVERSED"]
        assert len(await fee_rows(full.item)) == 2 and await fee_total(full.item) == 0
        print("C2 replayed refund refused; helper and daily re-read find the reversal already there")

        part = await sell(founder, price=800, fee="1.60")
        await run(order_ids=[part.order])
        outcome = (await founder_refund(part, 300, "R-PART-1"))["ebay_fee"]
        assert outcome["status"] == "PARTIAL" and outcome["refunded_minor"] == 300, outcome
        assert await fee_total(part.item) == -160
        flagged = [a for a in await alerts(channel_alerts.EBAY_FEE_PARTIAL_REFUND)
                   if a["metadata"]["order_item_id"] == str(part.item)]
        assert flagged and flagged[0]["metadata"]["fee_minor"] == 160 and flagged[0]["metadata"]["net_sale_minor"] == 800
        outcome = (await founder_refund(part, 500, "R-PART-2"))["ebay_fee"]
        assert outcome["status"] == "REVERSED" and outcome["reversed_minor"] == 160
        assert await fee_total(part.item) == 0
        print("C3 part refund: fee unchanged, founder alerted with the amounts; reversed once fully refunded")

        late = await sell(founder, price=600, fee="1.20")
        await run(order_ids=[late.order])
        async with user_connection(pool, admin, "postage") as connection:
            await sale_reconciliation.confirm_postage(
                connection, {"order_item_id": late.item, "order_id": late.order, "owner_id": founder})
        await post_and_deliver(late)
        await funds_release.release_due_funds(pool, admin)
        assert await released(late.item)
        before_release_rows = await db.fetchval("select count(*) from tcg.financial_ledger_entries "
                                                "where source_key like 'release:' || $1::text || ':%'", str(late.item))
        outcome = (await founder_refund(late, 600, "R-LATE"))["ebay_fee"]
        assert outcome["status"] == "REVERSED" and outcome["released"] is True
        refund_bucket = await db.fetchval("select funds_status from tcg.financial_ledger_entries "
                                          "where order_item_id=$1 and entry_type='REFUND'", late.item)
        assert outcome["funds_status"] == refund_bucket  # the refund screen's existing bucket rule, unchanged
        assert await db.fetchval("select count(*) from tcg.financial_ledger_entries "
                                 "where source_key like 'release:' || $1::text || ':%'", str(late.item)) \
            == before_release_rows
        print("C4 refund after release: fee reversed once in the refund's own bucket; release untouched")

        # After release, seen by the daily re-read, eBay showing the fee it kept: reverse only the rest.
        await record_refund_directly(released_sale, 692, available=True)
        released_sale.ebay["orderPaymentStatus"] = "FULLY_REFUNDED"
        released_sale.ebay["totalMarketplaceFee"] = {"value": "0.30", "currency": "GBP"}
        await db.execute("update tcg.order_item_reconciliations set fees_reconciled_at=now()-interval '2 days' "
                         "where order_id=$1", released_sale.order)
        report = await ebay_fees.recheck_recorded_fees(pool, admin, client=ebay, limit=500)
        mine = [o for o in report["orders"] if o["order_id"] == str(released_sale.order)]
        assert mine and mine[0]["status"] == "REFUND_HANDLED", mine
        reversal = mine[0]["reversals"][0]
        assert (reversal["reversed_minor"], reversal["funds_status"], reversal["in_full"]) == (110, "AVAILABLE", False)
        assert await fee_total(released_sale.item) == -30
        assert not any(a["metadata"]["order_item_id"] == str(released_sale.item)
                       for a in await alerts(channel_alerts.EBAY_FEE_REVERSED_IN_FULL))
        assert await db.fetchval("select recheck_stopped_at is not null from tcg.ebay_fee_checks "
                                 "where order_id=$1", released_sale.order)
        print("C5 after release, eBay kept 0.30: 1.10 given back to the AVAILABLE balance, no alert")

        # eBay shows a cancellation Drop Rate has not recorded (a seller's card, never posted): the daily
        # re-read now records it (ebay_refunds.py) instead of only alerting. Full detail in ebay_refunds_postgres.py.
        unrecorded = await sell(seller, price=450, fee="0.90")
        await run(order_ids=[unrecorded.order])
        unrecorded.ebay["cancelStatus"] = {"cancelState": "CANCELED"}
        await db.execute("update tcg.order_item_reconciliations set fees_reconciled_at=now()-interval '2 days' "
                         "where order_id=$1", unrecorded.order)
        await ebay_fees.recheck_recorded_fees(pool, admin, client=ebay, limit=500)
        assert not any(a["metadata"]["order_id"] == str(unrecorded.order)
                       for a in await alerts(channel_alerts.EBAY_REFUND_NOT_RECORDED))
        assert await db.fetchval("select status from tcg.orders where id=$1", unrecorded.order) == "REFUNDED"
        assert await db.fetchval("select coalesce(sum(amount_minor),0) from tcg.refund_events "
                                 "where order_item_id=$1", unrecorded.item) == 450
        assert await fee_total(unrecorded.item) == 0
        assert await db.fetchval("select status from tcg.inventory_items where id=$1",
                                 unrecorded.card["item"]) == "INSPECTION"
        print("C6 cancelled on eBay, seller's card never posted: refund recorded, fee given back, card to inspection")

        # ---------------- D: eBay changes its figure ----------------------------------------------------
        changed = await sell(seller, price=420, fee="1.10")
        await run(order_ids=[changed.order])
        original = await fee_rows(changed.item)
        await db.execute("update tcg.order_item_reconciliations set fees_reconciled_at=now()-interval '2 days' "
                         "where order_id=$1", changed.order)

        async def recheck_mine():
            report = await ebay_fees.recheck_recorded_fees(pool, admin, client=ebay, limit=500)
            return [o for o in report["orders"] if o["order_id"] == str(changed.order)]

        async def recheck_due():
            await db.execute("update tcg.ebay_fee_checks set next_recheck_at=now()-interval '1 second' "
                             "where order_id=$1", changed.order)

        changed.ebay["totalMarketplaceFee"] = {"value": "1.25", "currency": "GBP"}
        mine = await recheck_mine()
        assert mine and mine[0]["status"] == "ADJUSTED", mine
        rows = await fee_rows(changed.item)
        assert rows[0] == original[0]  # the original row is never edited
        assert rows[1]["amount_minor"] == -15
        assert rows[1]["source_key"] == ebay_fees.fee_adjust_key(changed.ebay_id, f"line-{changed.card['tag']}", 1)
        assert await db.fetchval("select fees_source from tcg.order_item_reconciliations where order_item_id=$1",
                                 changed.item) == "EBAY_ORDER_TOTAL_MARKETPLACE_FEE:125"
        assert await recheck_mine() == []  # next re-read is a day away
        await recheck_due()
        assert (await recheck_mine())[0]["status"] == "UNCHANGED"
        changed.ebay["totalMarketplaceFee"] = {"value": "1.10", "currency": "GBP"}
        await recheck_due()
        assert (await recheck_mine())[0]["status"] == "ADJUSTED"
        assert [r["amount_minor"] for r in await fee_rows(changed.item)] == [-110, -15, 15]
        await recheck_due()
        assert (await recheck_mine())[0]["status"] == "UNCHANGED"
        assert len(await fee_rows(changed.item)) == 3
        print("D1 eBay figure changed: adjusting rows only (1.10 -> 1.25 -> 1.10), original untouched, once each")

        await sale_reconciliation.reconcile_sales(pool, admin, limit=500)
        await post_and_deliver(changed)
        await funds_release.release_due_funds(pool, admin)
        assert await released(changed.item)
        changed.ebay["totalMarketplaceFee"] = {"value": "1.30", "currency": "GBP"}
        await recheck_due()
        assert (await recheck_mine())[0]["status"] == "CHANGED_AFTER_RELEASE"
        assert len(await fee_rows(changed.item)) == 3
        assert any(a["metadata"]["order_id"] == str(changed.order) and a["metadata"]["ebay_fee_minor"] == 130
                   for a in await alerts(channel_alerts.EBAY_FEE_CHANGED_AFTER_RELEASE))
        await recheck_due()
        assert await recheck_mine() == []  # stopped after flagging
        print("D2 changed after release: nothing written, founder alerted, re-reading stops")

        old = await sell(seller, price=420, fee="1.10")
        await run(order_ids=[old.order])
        await db.execute("update tcg.order_item_reconciliations set fees_reconciled_at=now()-make_interval(days => $2) "
                         "where order_id=$1", old.order, ebay_fees.RECHECK_FOR_DAYS + 1)
        old.ebay["totalMarketplaceFee"] = {"value": "9.99", "currency": "GBP"}
        report = await ebay_fees.recheck_recorded_fees(pool, admin, client=ebay, limit=500)
        assert str(old.order) not in {o["order_id"] for o in report["orders"]}
        assert len(await fee_rows(old.item)) == 1
        print(f"D3 re-reading stops {ebay_fees.RECHECK_FOR_DAYS} days after the fee was recorded")

        assert allocate_minor(30, [140]) == [30]
        print("eBay fee review fixes PostgreSQL: stuck orders, refunds, changed fees, automatic release passed")
    finally:
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
