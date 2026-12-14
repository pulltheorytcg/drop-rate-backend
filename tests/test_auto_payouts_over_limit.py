"""Payouts above TCG_AUTO_PAYOUT_MAX_MINOR are automatic, with a founder notice (owner, 14 Dec 2026).

In-memory stand-ins for the database, the shared approval and the Stripe send, so the job's own
decisions are checked: no founder step above the limit; one information-only notice per payout that
never blocks; none below the limit; a refused approval (unconfirmed fees or postage) writes nothing;
a second run pays nothing more; a request the old rule left waiting is approved and sent once.
The same journey runs on real PostgreSQL in tests/auto_payouts_postgres.py.
"""
from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import auto_payouts

ACTOR, FOUNDER = uuid4(), uuid4()
LIMIT = auto_payouts.DEFAULT_MAX_MINOR
NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


class World:
    """Sellers' available money, payout requests, the founders' list and transfers made."""

    def __init__(self):
        self.state = {"available": {}, "requests": {}, "items": {}}
        self.transfers: list[tuple] = []     # outside the database: never rolled back
        self.blockers: dict = {}             # seller -> blockers the shared approval reports
        self.problems: set = set()           # sellers with an open problem alert
        self.sending = True
        self.notice_fails = False
        self.orders: dict = {}

    def seller(self, amount, *, orders=()):
        seller_id = uuid4()
        self.state["available"][seller_id] = amount
        self.orders[seller_id] = list(orders)
        return seller_id

    def requests(self, seller_id):
        return [r for r in self.state["requests"].values() if r["owner_id"] == seller_id]

    def items(self, code, status=None):
        return [i for i in self.state["items"].values()
                if i["code"] == code and (status is None or i["status"] == status)]


class Transaction:
    def __init__(self, world):
        self.world = world

    async def __aenter__(self):
        self.saved = copy.deepcopy(self.world.state)

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.world.state = self.saved
        return False


class Connection:
    def __init__(self, world):
        self.world = world

    def transaction(self):
        return Transaction(self.world)

    async def fetch(self, sql, *args):
        state = self.world.state
        if sql == auto_payouts.CLOSE_OLD_WAITING_SQL:
            hit = [i for i in state["items"].values() if i["status"] == "OPEN" and i["code"] == args[0]]
        elif sql == auto_payouts.CLOSE_NOTICES_SQL:
            done = {str(r["id"]) for r in state["requests"].values() if r["status"] in ("PAID", "REJECTED", "CANCELLED")}
            hit = [i for i in state["items"].values() if i["status"] == "OPEN" and i["code"] == args[0]
                   and (i["first_seen_at"] < NOW - timedelta(days=args[2])
                        or i["metadata"].get("payout_request_id") in done)]
        elif sql == auto_payouts.OLD_HELD_SQL:
            return [dict(r) for r in state["requests"].values()
                    if r["status"] == "REQUESTED" and r["key"].startswith(auto_payouts.AUTO_KEY_PREFIX)]
        elif sql == auto_payouts.CANDIDATES_SQL:
            busy = {r["owner_id"] for r in state["requests"].values() if r["status"] in ("REQUESTED", "APPROVED")}
            return [{"owner_id": s, "available": a} for s, a in state["available"].items() if a > 0 and s not in busy]
        elif sql == auto_payouts.NOTICE_ORDERS_SQL:
            return [{"order_ref": ref} for ref in self.world.orders.get(args[0], [])][:args[3]]
        elif sql == auto_payouts.UNSENT_SQL:
            return [{"payout_request_id": r["id"]} for r in state["requests"].values()
                    if r["status"] == "APPROVED" and r["attempts"] < args[0]]
        else:
            raise AssertionError(f"unexpected query: {sql[:60]}")
        for item in hit:
            item["status"] = "RESOLVED"
        return [{"id": i["id"]} for i in hit]

    async def fetchval(self, sql, *args):
        state = self.world.state
        if "owner_memberships" in sql:
            return FOUNDER
        if sql == auto_payouts.OPEN_PROBLEMS_SQL:
            return "SELLER_BALANCE_NEGATIVE" if args[0] in self.world.problems else None
        if "financial_ledger_entries" in sql:
            return state["available"].get(args[0], 0)
        if "payout_requests" in sql:
            return sum(r["amount_minor"] for r in state["requests"].values()
                       if r["owner_id"] == args[0] and r["status"] in ("REQUESTED", "APPROVED"))
        raise AssertionError(f"unexpected query: {sql[:60]}")

    async def fetchrow(self, sql, *args):
        state = self.world.state
        if sql.lstrip().startswith("insert into tcg.payout_requests"):
            row = {"id": args[0], "owner_id": args[1], "payout_code": args[2], "amount_minor": args[3],
                   "status": "REQUESTED", "version": 1, "key": args[5], "attempts": 0, "created_at": NOW}
            state["requests"][args[0]] = row
            return {"id": row["id"], "version": 1}
        if "p.payout_code" in sql:
            row = state["requests"][args[0]]
            return {"payout_code": row["payout_code"], "created_at": row["created_at"], "display_name": "Ana Seller"}
        raise AssertionError(f"unexpected query: {sql[:60]}")


@pytest.fixture
def world(monkeypatch):
    w = World()

    @asynccontextmanager
    async def open_(pool, actor, request_id, **kwargs):
        async with Transaction(w):   # like db.user_connection: an error undoes everything in it
            yield Connection(w)

    async def nothing(*args, **kwargs):
        return None

    async def approve(connection, *, payout_id, version, approver_user_id, approver_owner_id, request_id):
        row = w.state["requests"][payout_id]
        if row["status"] == "APPROVED":
            return {"idempotent": True}
        if row["version"] != version:
            raise HTTPException(409, {"message": "changed", "current_version": row["version"]})
        if w.blockers.get(row["owner_id"]):
            raise HTTPException(409, {"message": "Payout is not eligible for approval",
                                      "blockers": w.blockers[row["owner_id"]]})
        row.update(status="APPROVED", version=version + 1)
        return {"idempotent": False}

    async def send(pool, actor, request_id, payout_id):
        row = w.state["requests"][payout_id]
        if not w.sending:
            return {"state": "DISABLED"}
        if row["status"] == "PAID":
            return {"state": "TRANSFERRED", "idempotent": True}
        assert row["status"] == "APPROVED", "only an approved payout is ever sent"
        row.update(status="PAID", attempts=row["attempts"] + 1)
        w.state["available"][row["owner_id"]] -= row["amount_minor"]
        w.transfers.append((row["owner_id"], row["amount_minor"]))
        return {"state": "TRANSFERRED"}

    async def upsert(connection, *, owner_id, dedupe_key, code, **fields):
        if code == auto_payouts.NOTICE_CODE and w.notice_fails:
            raise RuntimeError("the founders' list cannot be written")
        w.state["items"][dedupe_key] = {"id": uuid4(), "owner_id": owner_id, "code": code, "status": "OPEN",
                                        "first_seen_at": NOW, **fields}

    async def resolve(connection, *, owner_id, dedupe_key, actor_user_id, status="RESOLVED"):
        item = w.state["items"].get(dedupe_key)
        if item and item["status"] == "OPEN":
            item["status"] = status

    monkeypatch.delenv("TCG_AUTO_PAYOUTS_ENABLED", raising=False)
    monkeypatch.delenv("TCG_AUTO_PAYOUT_MAX_MINOR", raising=False)
    monkeypatch.setattr(auto_payouts, "user_connection", open_)
    monkeypatch.setattr(auto_payouts, "require_platform_admin", nothing)
    monkeypatch.setattr(auto_payouts, "lock_owner_payout_balance", nothing)
    monkeypatch.setattr(auto_payouts, "approve_payout_request", approve)
    monkeypatch.setattr(auto_payouts, "execute_payout", send)
    monkeypatch.setattr(auto_payouts, "upsert_action_required", upsert)
    monkeypatch.setattr(auto_payouts, "resolve_action_required", resolve)
    return w


def run(request_id="run"):
    return asyncio.run(auto_payouts.run_auto_payouts("pool", ACTOR, request_id))


def test_over_the_limit_is_created_and_sent_with_no_founder_step(world):
    seller = world.seller(LIMIT + 5_000, orders=["#1001", "#1002"])
    counts = run()
    assert [(r["status"], r["amount_minor"]) for r in world.requests(seller)] == [("PAID", LIMIT + 5_000)]
    assert world.transfers == [(seller, LIMIT + 5_000)]
    assert counts["sent"] == 1 and counts["over_limit_notified"] == 1
    assert "waiting_founder" not in counts and world.items(auto_payouts.OLD_WAITING_CODE) == []


def test_notice_says_who_how_much_and_which_orders_and_asks_nothing(world):
    seller = world.seller(LIMIT + 5_000, orders=["#1001", "#1002"])
    run()
    [notice] = world.items(auto_payouts.NOTICE_CODE)
    payout = world.requests(seller)[0]
    assert notice["owner_id"] == FOUNDER and notice["severity"] == "LOW" and notice["category"] == "SETTLEMENT"
    assert "Ana Seller" in notice["title"] and f"£{(LIMIT + 5_000) / 100:.2f}" in notice["title"]
    assert "#1001, #1002" in notice["detail"] and payout["payout_code"] in notice["detail"]
    assert notice["recommended_action"].startswith("Nothing to do")
    assert notice["metadata"]["payout_request_id"] == str(payout["id"])
    assert notice["metadata"]["orders"] == ["#1001", "#1002"] and notice["metadata"]["information_only"] is True
    # It can never hold a payout: the job only holds on PROBLEM_CODES.
    assert auto_payouts.NOTICE_CODE not in auto_payouts.PROBLEM_CODES


def test_at_or_below_the_limit_raises_no_notice(world):
    under, exact = world.seller(1_500), world.seller(LIMIT)
    counts = run()
    assert sorted(world.transfers, key=lambda t: t[1]) == [(under, 1_500), (exact, LIMIT)]
    assert world.items(auto_payouts.NOTICE_CODE) == [] and counts["over_limit_notified"] == 0


def test_limit_comes_from_the_setting(world, monkeypatch):
    monkeypatch.setenv("TCG_AUTO_PAYOUT_MAX_MINOR", "1000")
    world.seller(1_500)
    assert run()["over_limit_notified"] == 1 and len(world.transfers) == 1


def test_a_notice_that_cannot_be_written_never_blocks_the_payout(world):
    seller = world.seller(LIMIT + 1)
    world.notice_fails = True
    counts = run()
    assert world.transfers == [(seller, LIMIT + 1)] and counts["sent"] == 1
    assert counts["over_limit_notified"] == 0 and world.items(auto_payouts.NOTICE_CODE) == []


def test_second_run_pays_nothing_more_and_raises_no_second_notice(world):
    seller = world.seller(LIMIT + 5_000)
    run("one")
    second = run("two")
    assert world.transfers == [(seller, LIMIT + 5_000)] and len(world.requests(seller)) == 1
    assert second["sent"] == 0 and second["over_limit_notified"] == 0
    # The payout is paid, so its notice closed by itself.
    assert [i["status"] for i in world.items(auto_payouts.NOTICE_CODE)] == ["RESOLVED"]


def test_notice_is_raised_once_while_sending_is_off_and_closes_after_a_few_days(world):
    seller = world.seller(LIMIT + 5_000)
    world.sending = False
    assert run("one")["approved_waiting_to_send"] >= 1
    run("two")
    [notice] = world.items(auto_payouts.NOTICE_CODE)
    assert notice["status"] == "OPEN" and world.transfers == []
    notice["first_seen_at"] = NOW - timedelta(days=auto_payouts.NOTICE_OPEN_DAYS, minutes=1)
    assert run("three")["notices_closed"] == 1
    assert [i["status"] for i in world.items(auto_payouts.NOTICE_CODE)] == ["RESOLVED"]
    # Still approved, still sent exactly once when sending is switched on; the notice is not raised again.
    world.sending = True
    run("four")
    assert world.transfers == [(seller, LIMIT + 5_000)]
    assert [i["status"] for i in world.items(auto_payouts.NOTICE_CODE)] == ["RESOLVED"]


@pytest.mark.parametrize("blocker", ["UNRECONCILED_EXTERNAL_SALES", "STRIPE_ACCOUNT_NOT_READY"])
def test_unconfirmed_fees_or_postage_still_block_above_the_limit(world, blocker):
    # The shared approval reports a sale with unconfirmed fees or postage as UNRECONCILED_EXTERNAL_SALES.
    seller = world.seller(LIMIT + 5_000)
    world.blockers[seller] = [blocker]
    counts = run()
    assert world.requests(seller) == [] and world.transfers == []
    assert counts["held_not_ready"] == 1 and counts["over_limit_notified"] == 0
    assert world.items(auto_payouts.NOTICE_CODE) == []
    [told] = world.items("PAYOUT_NOT_READY", "OPEN")
    assert blocker in told["detail"]
    # Once confirmed, the next run pays it and closes the alert.
    world.blockers.clear()
    run("later")
    assert world.transfers == [(seller, LIMIT + 5_000)] and world.items("PAYOUT_NOT_READY", "OPEN") == []


def test_open_problem_alert_still_holds_above_the_limit(world):
    seller = world.seller(LIMIT + 5_000)
    world.problems.add(seller)
    assert run()["held_problem"] == 1
    assert world.requests(seller) == [] and world.transfers == []


def _old_held(world, amount):
    seller = world.seller(amount)
    payout_id = uuid4()
    world.state["requests"][payout_id] = {
        "id": payout_id, "owner_id": seller, "payout_code": "PAY-AUTO-OLD", "amount_minor": amount,
        "status": "REQUESTED", "version": 1, "key": f"{auto_payouts.AUTO_KEY_PREFIX}{payout_id}",
        "attempts": 0, "created_at": NOW - timedelta(days=2)}
    world.state["items"][f"payout_waiting_approval:{seller}"] = {
        "id": uuid4(), "owner_id": FOUNDER, "code": auto_payouts.OLD_WAITING_CODE, "status": "OPEN",
        "first_seen_at": NOW - timedelta(days=2), "metadata": {"payout_request_id": str(payout_id)}}
    return seller, payout_id


def test_old_held_request_is_approved_sent_once_and_its_item_closed(world):
    seller, payout_id = _old_held(world, LIMIT + 5_000)
    first = run("one")
    second = run("two")
    assert first["old_held_approved"] == 1 and first["old_waiting_items_closed"] == 1
    assert [(r["id"], r["status"]) for r in world.requests(seller)] == [(payout_id, "PAID")]   # no second request
    assert world.transfers == [(seller, LIMIT + 5_000)]
    assert [i["status"] for i in world.items(auto_payouts.OLD_WAITING_CODE)] == ["RESOLVED"]
    assert len(world.items(auto_payouts.NOTICE_CODE)) == 1
    assert second["sent"] == 0 and second["old_held_approved"] == 0


def test_old_held_request_keeps_every_check(world):
    seller, payout_id = _old_held(world, LIMIT + 5_000)
    world.blockers[seller] = ["UNRECONCILED_EXTERNAL_SALES"]
    counts = run()
    assert world.transfers == [] and world.state["requests"][payout_id]["status"] == "REQUESTED"
    assert counts["held_not_ready"] == 1 and len(world.items("PAYOUT_NOT_READY", "OPEN")) == 1
    # The "tap to release" item is closed all the same: nobody is asked to tap any more.
    assert [i["status"] for i in world.items(auto_payouts.OLD_WAITING_CODE)] == ["RESOLVED"]
    world.blockers.clear()
    world.problems.add(seller)
    assert run("held")["held_problem"] == 1 and world.transfers == []
    world.problems.clear()
    run("clear")
    assert world.transfers == [(seller, LIMIT + 5_000)] and len(world.requests(seller)) == 1


def test_switched_off_touches_nothing(world, monkeypatch):
    seller, payout_id = _old_held(world, LIMIT + 5_000)
    monkeypatch.setenv("TCG_AUTO_PAYOUTS_ENABLED", "false")
    assert set(run().values()) == {0}
    assert world.transfers == [] and world.state["requests"][payout_id]["status"] == "REQUESTED"
    assert [i["status"] for i in world.items(auto_payouts.OLD_WAITING_CODE)] == ["OPEN"]
