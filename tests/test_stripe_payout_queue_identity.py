"""Founder payout queue, approve and reject query with the founder's identity set (plan 16 WP-C4.2).

They used ``request.app.state.db_pool.acquire()`` without ``tcg.user_id``, so
production RLS hid every payout request (queue always empty, approve/reject
404). They must use ``user_connection`` for the founder and re-check the
operator on that same connection. RLS itself is proven in
tests/payout_queue_rls_postgres.py.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import stripe_connect as sc

FOUNDER = uuid4()


class NoRawPool:
    def acquire(self):  # pragma: no cover - failing here is the regression
        raise AssertionError("payout handlers must not use a raw pool connection")


@pytest.fixture
def world(monkeypatch):
    state = {"connections": [], "admin_checks": [], "queries": []}

    class Connection:
        def __init__(self, user_id):
            self.user_id = user_id

        async def fetch(self, sql, *args):
            state["queries"].append((self.user_id, sql))
            return []

        async def fetchrow(self, sql, *args):
            state["queries"].append((self.user_id, sql))
            return None  # no such payout visible

        @asynccontextmanager
        async def transaction(self):
            yield

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id):
        assert request_id == "req-1"
        state["connections"].append(user_id)
        yield Connection(user_id)

    async def operator(request, user):
        return {"id": uuid4()}

    async def require_admin(connection):
        state["admin_checks"].append(connection.user_id)

    monkeypatch.setattr(sc, "user_connection", user_connection)
    monkeypatch.setattr(sc, "_require_founder_operator", operator)
    monkeypatch.setattr(sc, "require_platform_admin", require_admin)
    return state


REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=NoRawPool())),
                          state=SimpleNamespace(request_id="req-1"))
USER = SimpleNamespace(user_id=FOUNDER)


def _assert_identity_used(world):
    assert world["connections"] == [FOUNDER]
    assert world["admin_checks"] == [FOUNDER]
    assert world["queries"] and all(user == FOUNDER for user, _ in world["queries"])


@pytest.mark.asyncio
async def test_queue_reads_payout_requests_as_the_founder(world):
    await sc.stripe_payout_queue(REQUEST, USER)
    _assert_identity_used(world)
    assert "from tcg.payout_requests" in world["queries"][0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["approve", "reject"])
async def test_approve_and_reject_lock_the_request_as_the_founder(world, handler):
    payout_id = uuid4()
    with pytest.raises(HTTPException) as error:
        if handler == "approve":
            await sc.approve_stripe_payout(payout_id, sc.PayoutReview(version=1), REQUEST, USER)
        else:
            await sc.reject_stripe_payout(payout_id, sc.PayoutReview(version=1, reason="Wrong account"),
                                          REQUEST, USER)
    assert error.value.status_code == 404
    _assert_identity_used(world)
    assert "from tcg.payout_requests where id=$1 for update" in world["queries"][0][1]
