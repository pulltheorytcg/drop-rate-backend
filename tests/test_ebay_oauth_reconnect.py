"""Behaviour of an eBay seller reconnect when the account has several policies.

Everything here runs against in-memory fakes: no eBay call, no database.
The fake database understands only the statements the eBay connection code
sends, so an unexpected statement fails the test instead of passing silently.
"""
from __future__ import annotations

import hashlib
import re
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app import ebay_oauth, ebay_seller_connection
from app.ebay_oauth import (
    DROP_RATE_FULFILLMENT_POLICY_NAME,
    DROP_RATE_LOCATION_KEY,
    DROP_RATE_PAYMENT_POLICY_NAME,
    DROP_RATE_RETURN_POLICY_NAME,
    ORDER_CONFIRMATION_TOPIC,
    SELLING_POLICY_MANAGEMENT,
    SellerConfigSelection,
)
from app.ebay_sell_client import REQUIRED_SELLER_SCOPES, EbaySellApiError
from app.ebay_seller_connection import decrypt_refresh_token, encrypt_refresh_token
from test_ebay_oauth import _settings


ROOT = Path(__file__).parents[1]
APP = ROOT / "backend" / "app"
OWNER = UUID("11111111-1111-1111-1111-111111111111")
USER = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
STATE = "state-" + "s" * 40
NEW_REFRESH_TOKEN = "v^1.1#new-seller-refresh-token"
OLD_REFRESH_TOKEN = "v^1.1#old-seller-refresh-token"
SELECTION_COLUMNS = (
    "payment_policy_id",
    "fulfillment_policy_id",
    "return_policy_id",
    "merchant_location_key",
)


def _sql(statement: str) -> str:
    return re.sub(r"\s+", " ", statement).strip().casefold()


class FakeDatabase:
    """The two eBay connection tables, as far as this module uses them."""

    def __init__(self, connection: dict | None = None) -> None:
        self.row = dict(connection) if connection else None
        self.attempts = {
            hashlib.sha256(STATE.encode("utf-8")).hexdigest(): {
                "id": uuid4(), "owner_id": OWNER, "user_id": USER, "consumed": False,
            }
        }
        # One snapshot of the connection row after every write.
        self.history: list[dict] = []
        self.in_transaction = False
        self.context: dict[str, str] = {}

    # -- pool / connection surface -------------------------------------
    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        try:
            yield
        finally:
            self.in_transaction = False
            self.context = {}

    async def execute(self, statement: str, *args):
        sql = _sql(statement)
        if "set_config(" in sql:
            if self.in_transaction:
                self.context[sql.split("set_config('")[1].split("'")[0]] = args[0]
            return None
        if sql.startswith("update tcg.ebay_oauth_attempts"):
            for attempt in self.attempts.values():
                if attempt["id"] == args[0]:
                    attempt["consumed"] = True
            return None
        if sql.startswith("insert into tcg.ebay_seller_connections"):
            return self._upsert(args)
        if sql.startswith("update tcg.ebay_seller_connections"):
            self._update(sql, args)
            return None
        raise AssertionError(f"unexpected statement: {sql[:120]}")

    async def fetchrow(self, statement: str, *args):
        sql = _sql(statement)
        if "from tcg.ebay_oauth_attempts" in sql:
            attempt = self.attempts.get(args[0])
            if attempt is None or attempt["consumed"]:
                return None
            return {key: attempt[key] for key in ("id", "owner_id", "user_id")}
        if sql.startswith("select") and "from tcg.ebay_seller_connections" in sql:
            if self.row is None or self.row["owner_id"] != args[0]:
                return None
            if "status <> 'disconnected'" in sql and self.row["status"] == "DISCONNECTED":
                return None
            return dict(self.row)
        if sql.startswith("update tcg.ebay_seller_connections"):
            return self._update(sql, args)
        raise AssertionError(f"unexpected statement: {sql[:120]}")

    # -- statement behaviour -------------------------------------------
    def _record(self) -> None:
        self.row["version"] += 1
        self.history.append({**self.row, "audit_context": dict(self.context)})

    def _upsert(self, args) -> None:
        (owner_id, user_id, marketplace_id, ciphertext, scopes, status,
         payment, fulfillment, returns, location, last_error) = args
        if self.row is None:
            self.row = {
                "id": uuid4(), "owner_id": owner_id, "created_by_user_id": user_id,
                "marketplace_id": marketplace_id, "version": 0,
                "notification_destination_id": None,
                "notification_subscription_id": None,
            }
        assert self.row["owner_id"] == owner_id
        self.row.update(
            refresh_token_ciphertext=ciphertext, granted_scopes=list(scopes),
            status=status, payment_policy_id=payment,
            fulfillment_policy_id=fulfillment, return_policy_id=returns,
            merchant_location_key=location, last_error_code=last_error,
        )
        self._record()

    def _update(self, sql: str, args):
        if self.row is None or self.row["owner_id"] != args[0]:
            return None
        if "status <> 'disconnected'" in sql and self.row["status"] == "DISCONNECTED":
            return None
        if "case when" in sql:
            # Reconnect: erase only the saved choices eBay no longer lists.
            for column, clear in zip(SELECTION_COLUMNS, args[1:5]):
                if clear:
                    self.row[column] = None
            self.row["last_error_code"] = args[5]
        elif "status='action_required'" in sql:
            self.row.update(status="ACTION_REQUIRED", last_error_code=args[1])
        elif "status='ready'" in sql:
            self.row.update(
                dict(zip(SELECTION_COLUMNS, args[1:5])),
                notification_destination_id=args[5],
                notification_subscription_id=args[6],
                status="READY", last_error_code=None,
            )
        elif "status='connected'" in sql:
            self.row.update(
                dict(zip(SELECTION_COLUMNS, args[1:5])),
                status="CONNECTED", last_error_code=None,
            )
        else:
            raise AssertionError(f"unexpected update: {sql[:120]}")
        self._record()
        return dict(self.row)


def _policies(id_key: str, prefix: str, names: list[str], **extra) -> list[dict]:
    return [
        {id_key: f"{prefix}-{index}", "marketplaceId": "EBAY_GB", "name": name, **extra}
        for index, name in enumerate(names, start=1)
    ]


class FakeEbay:
    """Read-only eBay seller account. Any write method would be an AttributeError."""

    marketplace_id = "EBAY_GB"

    def __init__(
        self,
        *,
        payment: list[dict] | None = None,
        fulfillment: list[dict] | None = None,
        returns: list[dict] | None = None,
        locations: list[dict] | None = None,
        token_error: Exception | None = None,
        failing: dict[str, Exception] | None = None,
        notification_ok: bool = True,
    ) -> None:
        self.payment = payment if payment is not None else _policies(
            "paymentPolicyId", "pay", ["Other tool A", "Other tool B", "Other tool C"],
            immediatePay=True,
        )
        self.fulfillment = fulfillment if fulfillment is not None else _policies(
            "fulfillmentPolicyId", "ship", ["Other tool A", "Other tool B", "Other tool C"],
        )
        self.returns = returns if returns is not None else _policies(
            "returnPolicyId", "return", ["Other tool A", "Other tool B", "Other tool C"],
        )
        self.locations = locations if locations is not None else [
            {"merchantLocationKey": key, "merchantLocationStatus": "ENABLED", "name": key}
            for key in ("warehouse-a", "warehouse-b")
        ]
        self.token_error = token_error
        self.failing = failing or {}
        self.notification_ok = notification_ok
        self.granted_scopes = set(REQUIRED_SELLER_SCOPES)
        self.calls: list[str] = []

    async def _read(self, name: str, value):
        self.calls.append(name)
        if name in self.failing:
            raise self.failing[name]
        return value

    async def user_access_token(self):
        self.calls.append("user_access_token")
        if self.token_error:
            raise self.token_error
        return "access-token"

    async def get_opted_in_programs(self):
        return await self._read(
            "get_opted_in_programs", [{"programType": SELLING_POLICY_MANAGEMENT}]
        )

    async def get_payment_policies(self):
        return await self._read("get_payment_policies", self.payment)

    async def get_fulfillment_policies(self):
        return await self._read("get_fulfillment_policies", self.fulfillment)

    async def get_return_policies(self):
        return await self._read("get_return_policies", self.returns)

    async def get_inventory_locations(self):
        return await self._read("get_inventory_locations", self.locations)

    async def get_fulfillment_policy(self, policy_id: str):
        policy = next(row for row in self.fulfillment if row.get("fulfillmentPolicyId") == policy_id)
        return await self._read("get_fulfillment_policy", policy)

    async def get_notification_subscription(self, subscription_id: str):
        return await self._read("get_notification_subscription", {
            "subscriptionId": subscription_id,
            "topicId": ORDER_CONFIRMATION_TOPIC,
            "destinationId": "dest-1",
            "status": "ENABLED" if self.notification_ok else "DISABLED",
        })

    async def get_notification_destinations(self):
        return await self._read("get_notification_destinations", [
            {"destinationId": "dest-1", "status": "ENABLED", "name": "Drop Rate"},
        ])


def _saved_connection(settings, **changes) -> dict:
    row = {
        "id": uuid4(), "owner_id": OWNER, "created_by_user_id": USER,
        "marketplace_id": "EBAY_GB",
        "refresh_token_ciphertext": encrypt_refresh_token(settings, OLD_REFRESH_TOKEN),
        "granted_scopes": list(REQUIRED_SELLER_SCOPES), "status": "READY",
        "payment_policy_id": "pay-2", "fulfillment_policy_id": "ship-2",
        "return_policy_id": "return-2", "merchant_location_key": "warehouse-b",
        "notification_destination_id": "dest-1",
        "notification_subscription_id": "sub-1",
        "last_error_code": None, "version": 7,
    }
    row.update(changes)
    return row


class Harness:
    def __init__(self, monkeypatch, *, shared: bool = True, connection="saved",
                 ebay: FakeEbay | None = None, **connection_changes) -> None:
        self.settings = _settings(
            ebay_shared_store_owner_id=str(OWNER) if shared else None,
        )
        if connection == "saved":
            connection = _saved_connection(self.settings, **connection_changes)
        self.db = FakeDatabase(connection)
        self.ebay = ebay or FakeEbay()
        self.exchanges = 0
        self.refresh_tokens_used: list[str] = []
        self.request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(db_pool=self.db)),
            state=SimpleNamespace(request_id="request-1"),
        )
        self.user = SimpleNamespace(user_id=USER)

        async def exchange(**kwargs):
            self.exchanges += 1
            return {"refresh_token": NEW_REFRESH_TOKEN}

        def client(**kwargs):
            self.refresh_tokens_used.append(kwargs["refresh_token"])
            return self.ebay

        @asynccontextmanager
        async def user_connection(pool, user_id, request_id):
            async with pool.transaction():
                yield pool

        async def owner(connection):
            return {"id": OWNER}

        monkeypatch.setattr(ebay_oauth, "get_settings", lambda: self.settings)
        monkeypatch.setattr(ebay_oauth, "exchange_authorization_code", exchange)
        monkeypatch.setattr(ebay_oauth, "EbaySellClient", client)
        monkeypatch.setattr(ebay_seller_connection, "EbaySellClient", client)
        monkeypatch.setattr(ebay_oauth, "user_connection", user_connection)
        monkeypatch.setattr(ebay_oauth, "_owner", owner)

    async def reconnect(self, *, state: str = STATE, code: str | None = "auth-code"):
        return await ebay_oauth.ebay_oauth_callback(
            self.request, state=state, code=code, error=None, error_description=None,
        )

    async def options(self):
        return await ebay_oauth.ebay_seller_options(self.request, self.user)

    async def save(self, **selection):
        return await ebay_oauth.save_ebay_seller_configuration(
            SellerConfigSelection(**selection), self.request, self.user,
        )

    async def complete_setup(self):
        return await ebay_oauth.complete_ebay_seller_setup(self.request, self.user)

    def selection(self) -> dict:
        return {column: self.db.row[column] for column in SELECTION_COLUMNS}


SAVED = {
    "payment_policy_id": "pay-2", "fulfillment_policy_id": "ship-2",
    "return_policy_id": "return-2", "merchant_location_key": "warehouse-b",
}


# --- (a) the saved choice still exists among several ------------------------

@pytest.mark.asyncio
async def test_reconnect_keeps_saved_policies_that_ebay_still_lists(monkeypatch):
    harness = Harness(monkeypatch)
    response = await harness.reconnect()

    assert response.status_code == 200
    assert harness.selection() == SAVED
    assert harness.db.row["status"] != "ACTION_REQUIRED"
    assert harness.db.row["last_error_code"] is None
    # No write along the way ever blanked a saved choice.
    for snapshot in harness.db.history:
        assert {column: snapshot[column] for column in SELECTION_COLUMNS} == SAVED
    # The new grant replaced the revoked one, encrypted.
    assert decrypt_refresh_token(
        harness.settings, harness.db.row["refresh_token_ciphertext"]
    ) == NEW_REFRESH_TOKEN


@pytest.mark.asyncio
async def test_reconnect_stays_ready_when_nothing_changed_and_orders_still_notify(monkeypatch):
    harness = Harness(monkeypatch)
    await harness.reconnect()
    assert harness.db.row["status"] == "READY"
    assert harness.db.row["notification_subscription_id"] == "sub-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("ebay", [
    FakeEbay(notification_ok=False),
    FakeEbay(failing={"get_notification_subscription": EbaySellApiError("gone", status_code=404)}),
    FakeEbay(failing={"get_notification_destinations": RuntimeError("timeout")}),
])
async def test_reconnect_does_not_claim_ready_when_order_notification_is_unverified(monkeypatch, ebay):
    harness = Harness(monkeypatch, ebay=ebay)
    await harness.reconnect()
    # Saved choices survive, but publishing needs "Complete setup" to re-verify.
    assert harness.selection() == SAVED
    assert harness.db.row["status"] == "CONNECTED"


@pytest.mark.asyncio
async def test_reconnect_from_connected_does_not_promote_itself_to_ready(monkeypatch):
    harness = Harness(monkeypatch, status="CONNECTED")
    await harness.reconnect()
    assert harness.selection() == SAVED
    assert harness.db.row["status"] == "CONNECTED"
    assert "get_notification_subscription" not in harness.ebay.calls


@pytest.mark.asyncio
async def test_reconnect_recovers_a_connection_left_in_action_required(monkeypatch):
    harness = Harness(
        monkeypatch, status="ACTION_REQUIRED",
        last_error_code="SELLER_CONFIGURATION_SELECTION_REQUIRED",
    )
    await harness.reconnect()
    assert harness.selection() == SAVED
    assert harness.db.row["status"] == "CONNECTED"
    assert harness.db.row["last_error_code"] is None


# --- (b) the saved choice is gone, the Drop Rate policy exists --------------

@pytest.mark.asyncio
async def test_reconnect_falls_back_to_the_drop_rate_named_policy(monkeypatch):
    ebay = FakeEbay(
        payment=_policies("paymentPolicyId", "pay", [
            "Other tool A", "Other tool B", DROP_RATE_PAYMENT_POLICY_NAME,
        ], immediatePay=True),
        fulfillment=_policies("fulfillmentPolicyId", "ship", [
            "Other tool A", DROP_RATE_FULFILLMENT_POLICY_NAME, "Other tool C",
        ]),
        returns=_policies("returnPolicyId", "return", [
            DROP_RATE_RETURN_POLICY_NAME, "Other tool B", "Other tool C",
        ]),
        locations=[
            {"merchantLocationKey": key, "merchantLocationStatus": "ENABLED"}
            for key in ("warehouse-a", DROP_RATE_LOCATION_KEY)
        ],
    )
    harness = Harness(
        monkeypatch, ebay=ebay,
        payment_policy_id="pay-deleted", fulfillment_policy_id="ship-deleted",
        return_policy_id="return-deleted", merchant_location_key="closed-warehouse",
    )
    await harness.reconnect()

    assert harness.selection() == {
        "payment_policy_id": "pay-3", "fulfillment_policy_id": "ship-2",
        "return_policy_id": "return-1", "merchant_location_key": DROP_RATE_LOCATION_KEY,
    }
    # Changed policies were never verified by "Complete setup": not READY.
    assert harness.db.row["status"] == "CONNECTED"
    assert harness.db.row["last_error_code"] is None


@pytest.mark.asyncio
async def test_saved_choice_is_erased_only_when_ebay_no_longer_lists_it_and_says_why(monkeypatch):
    harness = Harness(monkeypatch, fulfillment_policy_id="ship-deleted")
    await harness.reconnect()

    # Three policies, no saved one, none with the Drop Rate name: owner decides.
    assert harness.selection() == {**SAVED, "fulfillment_policy_id": None}
    assert harness.db.row["status"] == "ACTION_REQUIRED"
    assert harness.db.row["last_error_code"] == "SELLER_CONFIGURATION_SELECTION_REQUIRED"

    erased = [
        (before, after) for before, after in zip(harness.db.history, harness.db.history[1:])
        if before["fulfillment_policy_id"] and not after["fulfillment_policy_id"]
    ]
    assert len(erased) == 1
    before, after = erased[0]
    # The audited row change names the reason and the reconnect attempt.
    assert after["last_error_code"] == "SAVED_SELECTION_NOT_LISTED_BY_EBAY"
    assert after["audit_context"]["tcg.request_id"].startswith("ebay-oauth:")
    assert after["audit_context"]["tcg.user_id"] == str(USER)
    # Only the missing one was erased in that step.
    for column in ("payment_policy_id", "return_policy_id", "merchant_location_key"):
        assert after[column] == before[column] == SAVED[column]


@pytest.mark.asyncio
async def test_reconnect_uses_the_only_policy_when_nothing_is_saved(monkeypatch):
    ebay = FakeEbay(
        payment=_policies("paymentPolicyId", "pay", ["Only"], immediatePay=True),
        fulfillment=_policies("fulfillmentPolicyId", "ship", ["Only"]),
        returns=_policies("returnPolicyId", "return", ["Only"]),
        locations=[{"merchantLocationKey": "only", "merchantLocationStatus": "ENABLED"}],
    )
    harness = Harness(monkeypatch, connection=None, ebay=ebay)
    await harness.reconnect()
    assert harness.selection() == {
        "payment_policy_id": "pay-1", "fulfillment_policy_id": "ship-1",
        "return_policy_id": "return-1", "merchant_location_key": "only",
    }
    assert harness.db.row["status"] == "CONNECTED"


# --- (c) a choice is truly needed: the owner can make it in the app ---------

@pytest.mark.asyncio
async def test_action_required_still_lets_the_owner_choose_in_the_app(monkeypatch):
    harness = Harness(monkeypatch, connection=None)
    await harness.reconnect()
    assert harness.db.row["status"] == "ACTION_REQUIRED"
    assert harness.db.row["last_error_code"] == "SELLER_CONFIGURATION_SELECTION_REQUIRED"
    assert harness.selection() == dict.fromkeys(SELECTION_COLUMNS)

    options = await harness.options()
    assert [row["id"] for row in options["fulfillment"]] == ["ship-1", "ship-2", "ship-3"]
    assert len(options["payment"]) == 3 and len(options["return"]) == 3
    assert options["selected"] == dict.fromkeys(SELECTION_COLUMNS)

    saved = await harness.save(**SAVED)
    assert saved["status"] == "CONNECTED"
    assert harness.selection() == SAVED
    assert harness.db.row["last_error_code"] is None


@pytest.mark.asyncio
async def test_configuration_still_rejects_a_policy_ebay_does_not_list(monkeypatch):
    harness = Harness(monkeypatch, connection=None)
    await harness.reconnect()
    with pytest.raises(HTTPException) as error:
        await harness.save(**{**SAVED, "fulfillment_policy_id": "ship-not-on-ebay"})
    assert error.value.status_code == 409
    assert harness.db.row["status"] == "ACTION_REQUIRED"
    assert harness.db.row["fulfillment_policy_id"] is None


@pytest.mark.asyncio
async def test_failed_complete_setup_does_not_lock_the_setup_screens(monkeypatch):
    ebay = FakeEbay(failing={
        "get_fulfillment_policies": EbaySellApiError("eBay unavailable", status_code=500),
    })
    harness = Harness(monkeypatch, ebay=ebay)

    with pytest.raises(HTTPException) as error:
        await harness.complete_setup()
    assert error.value.status_code == 409
    assert harness.db.row["status"] == "ACTION_REQUIRED"
    assert harness.selection() == SAVED

    # eBay recovers: the same screens answer without any database edit.
    ebay.failing.clear()
    options = await harness.options()
    assert options["selected"] == SAVED
    with pytest.raises(HTTPException) as retry:
        # Reaches eBay again instead of "shared eBay store is not connected".
        ebay.failing["get_payment_policies"] = EbaySellApiError("down", status_code=503)
        await harness.complete_setup()
    assert "not connected" not in str(retry.value.detail)
    ebay.failing.clear()
    assert (await harness.save(**SAVED))["status"] == "CONNECTED"


# --- failure handling -------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    EbaySellApiError("invalid_grant", status_code=400),
    RuntimeError("token endpoint unreachable"),
])
async def test_token_refresh_failure_changes_nothing(monkeypatch, error):
    harness = Harness(monkeypatch, ebay=FakeEbay(token_error=error))
    before = dict(harness.db.row)
    response = await harness.reconnect()

    assert response.status_code == 400
    assert harness.db.row == before
    assert harness.db.history == []
    assert harness.ebay.calls == ["user_access_token"]
    assert NEW_REFRESH_TOKEN not in response.body.decode()


@pytest.mark.asyncio
async def test_code_exchange_failure_changes_nothing(monkeypatch):
    harness = Harness(monkeypatch)

    async def exchange(**kwargs):
        raise EbaySellApiError("authorization code expired", status_code=400)

    monkeypatch.setattr(ebay_oauth, "exchange_authorization_code", exchange)
    before = dict(harness.db.row)
    response = await harness.reconnect()
    assert response.status_code == 400
    assert harness.db.row == before and harness.db.history == []
    assert harness.ebay.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [
    {"get_fulfillment_policies": EbaySellApiError("server error", status_code=500)},
    {"get_inventory_locations": RuntimeError("timeout")},
    {"get_opted_in_programs": EbaySellApiError("forbidden", status_code=403)},
    {
        "get_payment_policies": EbaySellApiError("down", status_code=503),
        "get_fulfillment_policies": EbaySellApiError("down", status_code=503),
        "get_return_policies": EbaySellApiError("down", status_code=503),
        "get_inventory_locations": EbaySellApiError("down", status_code=503),
    },
])
async def test_discovery_error_keeps_saved_choices_and_setup_stays_open(monkeypatch, failing):
    harness = Harness(monkeypatch, ebay=FakeEbay(failing=dict(failing)))
    response = await harness.reconnect()

    assert response.status_code == 200
    # eBay did not say the policies are gone, so nothing is erased.
    assert harness.selection() == SAVED
    for snapshot in harness.db.history:
        assert {column: snapshot[column] for column in SELECTION_COLUMNS} == SAVED
    # Not confirmed either, so it is not publish-ready.
    assert harness.db.row["status"] == "ACTION_REQUIRED"
    assert harness.db.row["last_error_code"] == "SELLER_CONFIGURATION_DISCOVERY_INCOMPLETE"

    options = await harness.options()
    assert options["selected"] == SAVED
    assert options["errors"]

    harness.ebay.failing.clear()
    assert (await harness.save(**SAVED))["status"] == "CONNECTED"


@pytest.mark.asyncio
async def test_empty_policy_list_with_discovery_error_elsewhere_does_not_erase(monkeypatch):
    # Business policies are unreadable while the opt-in check fails, even if
    # eBay answers the list calls with nothing.
    ebay = FakeEbay(
        payment=[], fulfillment=[], returns=[],
        failing={"get_opted_in_programs": EbaySellApiError("forbidden", status_code=403)},
    )
    harness = Harness(monkeypatch, ebay=ebay)
    await harness.reconnect()
    assert harness.selection() == SAVED
    assert harness.db.row["status"] == "ACTION_REQUIRED"


@pytest.mark.asyncio
async def test_duplicate_callback_with_the_same_state_does_not_write_twice(monkeypatch):
    harness = Harness(monkeypatch)
    first = await harness.reconnect()
    writes, row, calls = len(harness.db.history), dict(harness.db.row), list(harness.ebay.calls)

    second = await harness.reconnect()
    assert first.status_code == 200 and second.status_code == 400
    assert "no longer valid" in second.body.decode()
    assert len(harness.db.history) == writes
    assert harness.db.row == row
    assert harness.exchanges == 1
    assert harness.ebay.calls == calls


@pytest.mark.asyncio
async def test_unknown_state_and_denied_consent_write_nothing(monkeypatch):
    harness = Harness(monkeypatch)
    before = dict(harness.db.row)
    assert (await harness.reconnect(state="unknown-" + "x" * 30)).status_code == 400
    assert (await harness.reconnect(code=None)).status_code == 400
    assert harness.db.row == before and harness.db.history == []
    assert harness.exchanges == 0 and harness.ebay.calls == []


@pytest.mark.asyncio
async def test_reconnect_reads_ebay_but_never_writes_to_it_or_leaks_the_token(monkeypatch):
    harness = Harness(monkeypatch)
    response = await harness.reconnect()
    assert set(harness.ebay.calls) <= {
        "user_access_token", "get_opted_in_programs", "get_payment_policies",
        "get_fulfillment_policies", "get_return_policies", "get_inventory_locations",
        "get_notification_subscription", "get_notification_destinations",
        "get_fulfillment_policy",
    }
    assert NEW_REFRESH_TOKEN not in response.body.decode()
    for snapshot in harness.db.history:
        stored = {key: value for key, value in snapshot.items() if key != "audit_context"}
        assert NEW_REFRESH_TOKEN not in repr(stored)
        assert NEW_REFRESH_TOKEN not in repr(snapshot["audit_context"])


# --- the looser status check is limited to the three setup routes -----------

def _row(status: str) -> dict:
    return _saved_connection(_settings(), status=status)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ACTION_REQUIRED", "ERROR", "DISCONNECTED", "SOMETHING_NEW"])
async def test_shared_store_default_load_still_requires_connected_or_ready(monkeypatch, status):
    harness = Harness(monkeypatch, status=status)
    with pytest.raises(RuntimeError, match="not connected"):
        await ebay_seller_connection.load_effective_seller_config(
            harness.db, harness.settings, owner_id=uuid4()
        )
    with pytest.raises(RuntimeError, match="not connected"):
        await ebay_seller_connection.seller_client(
            harness.db, harness.settings, owner_id=uuid4()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("status,allowed", [
    ("CONNECTED", True), ("READY", True), ("ACTION_REQUIRED", True),
    ("ERROR", False), ("DISCONNECTED", False), ("SOMETHING_NEW", False),
])
async def test_setup_load_adds_only_action_required(monkeypatch, status, allowed):
    harness = Harness(monkeypatch, status=status)
    call = ebay_seller_connection.load_effective_seller_config(
        harness.db, harness.settings, owner_id=uuid4(), allow_action_required=True,
    )
    if allowed:
        config = await call
        assert config.status == status
        assert config.refresh_token == OLD_REFRESH_TOKEN
        assert config.fulfillment_policy_id == "ship-2"
    else:
        with pytest.raises(RuntimeError, match="not connected"):
            await call


@pytest.mark.asyncio
async def test_setup_load_still_fails_closed_without_any_connection(monkeypatch):
    harness = Harness(monkeypatch, connection=None)
    with pytest.raises(RuntimeError, match="not connected"):
        await ebay_seller_connection.load_effective_seller_config(
            harness.db, harness.settings, owner_id=OWNER, allow_action_required=True,
        )


def test_only_the_three_setup_routes_may_load_while_action_required() -> None:
    # Publish, withdraw, reprice, reconciliation and order handling live outside
    # ebay_oauth.py and must keep the strict CONNECTED/READY check.
    for path in APP.rglob("*.py"):
        if path.name in {"ebay_oauth.py", "ebay_seller_connection.py"}:
            continue
        assert "allow_action_required" not in path.read_text(), path.name

    source = (APP / "ebay_oauth.py").read_text()
    assert source.count("allow_action_required=True") == 3
    routes = {
        "async def ebay_seller_options(": "async def complete_ebay_seller_setup(",
        "async def complete_ebay_seller_setup(": "async def save_ebay_seller_configuration(",
        "async def save_ebay_seller_configuration(": None,
    }
    for start, end in routes.items():
        block = source[source.index(start):source.index(end) if end else None]
        assert block.count("allow_action_required=True") == 1, start


# --- non-shared (legacy) deployment behaves as before -----------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CONNECTED", "READY", "ACTION_REQUIRED", "ERROR"])
async def test_non_shared_deployment_loads_without_a_status_check_as_before(monkeypatch, status):
    harness = Harness(monkeypatch, shared=False, status=status)
    config = await ebay_seller_connection.load_effective_seller_config(
        harness.db, harness.settings, owner_id=OWNER
    )
    assert config.status == status
    assert config.refresh_token == OLD_REFRESH_TOKEN
    assert config.fulfillment_policy_id == "ship-2"


@pytest.mark.asyncio
async def test_non_shared_environment_token_and_policies_still_win(monkeypatch):
    harness = Harness(monkeypatch, shared=False, status="ACTION_REQUIRED")
    settings = harness.settings.__class__(**{
        **{name: getattr(harness.settings, name) for name in harness.settings.__dataclass_fields__},
        "ebay_user_refresh_token": "environment-token",
        "ebay_fulfillment_policy_id": "environment-shipping",
    })
    config = await ebay_seller_connection.load_effective_seller_config(
        harness.db, settings, owner_id=OWNER
    )
    assert config.refresh_token == "environment-token"
    assert config.fulfillment_policy_id == "environment-shipping"
    assert config.payment_policy_id == "pay-2"


@pytest.mark.asyncio
async def test_non_shared_first_connection_with_one_policy_each_connects_as_before(monkeypatch):
    ebay = FakeEbay(
        payment=_policies("paymentPolicyId", "pay", ["Only"], immediatePay=True),
        fulfillment=_policies("fulfillmentPolicyId", "ship", ["Only"]),
        returns=_policies("returnPolicyId", "return", ["Only"]),
        locations=[{"merchantLocationKey": "only", "merchantLocationStatus": "ENABLED"}],
    )
    harness = Harness(monkeypatch, shared=False, connection=None, ebay=ebay)
    response = await harness.reconnect()
    assert response.status_code == 200
    assert harness.db.row["status"] == "CONNECTED"
    assert harness.db.row["fulfillment_policy_id"] == "ship-1"
    assert harness.db.row["created_by_user_id"] == USER


@pytest.mark.asyncio
async def test_non_shared_first_connection_with_several_policies_asks_as_before(monkeypatch):
    harness = Harness(monkeypatch, shared=False, connection=None)
    await harness.reconnect()
    assert harness.db.row["status"] == "ACTION_REQUIRED"
    assert harness.selection() == dict.fromkeys(SELECTION_COLUMNS)
    assert len((await harness.options())["fulfillment"]) == 3


# --- the postage read-back in "Complete setup" is kept ----------------------

class _PostageEbay:
    def __init__(self, after_update: str) -> None:
        self.after_update = after_update
        self.updates: list[tuple[str, dict]] = []

    async def update_fulfillment_policy(self, policy_id, body):
        self.updates.append((policy_id, body))

    async def get_fulfillment_policy(self, policy_id):
        return _postage_policy(self.after_update)


def _postage_policy(value: str, name: str = DROP_RATE_FULFILLMENT_POLICY_NAME) -> dict:
    return {
        "fulfillmentPolicyId": "ship-2", "name": name, "marketplaceId": "EBAY_GB",
        "shippingOptions": [{
            "optionType": "DOMESTIC", "costType": "FLAT_RATE",
            "shippingServices": [{
                "shippingCost": {"value": value, "currency": "GBP"},
                "freeShipping": False,
            }],
        }],
    }


@pytest.mark.asyncio
async def test_postage_update_is_read_back_and_refused_when_ebay_did_not_apply_it():
    settings = _settings()
    want = f"{Decimal(settings.ebay_standard_shipping_minor) / 100:.2f}"

    applied = _PostageEbay(after_update=want)
    updated = await ebay_oauth._sync_drop_rate_postage(
        applied, "ship-2", _postage_policy("1.00"), settings
    )
    assert len(applied.updates) == 1
    assert updated["shippingOptions"][0]["shippingServices"][0]["shippingCost"]["value"] == want

    ignored = _PostageEbay(after_update="1.00")
    with pytest.raises(EbaySellApiError, match="could not be verified"):
        await ebay_oauth._sync_drop_rate_postage(
            ignored, "ship-2", _postage_policy("1.00"), settings
        )

    # A policy another tool made is never changed.
    foreign = _PostageEbay(after_update=want)
    await ebay_oauth._sync_drop_rate_postage(
        foreign, "ship-9", _postage_policy("1.00", name="Other tool A"), settings
    )
    assert foreign.updates == []


# --- reconnect re-checks Drop Rate's postage price before keeping READY ------

def _drop_rate_postage_ebay(value: str, **kwargs) -> FakeEbay:
    """Saved fulfilment policy ship-2 is Drop Rate's own, charging ``value``."""

    policies = _policies("fulfillmentPolicyId", "ship", ["Other tool A", "Other tool B", "Other tool C"])
    policies[1] = _postage_policy(value)
    return FakeEbay(fulfillment=policies, **kwargs)


def _configured_postage() -> str:
    return f"{Decimal(_settings().ebay_standard_shipping_minor) / 100:.2f}"


class _NoWriteEbay(FakeEbay):
    """Records any attempt to change a policy, so a test can prove there was none."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.writes: list[str] = []

    async def update_fulfillment_policy(self, policy_id, body):
        self.writes.append(policy_id)


def _no_write(value: str, **kwargs) -> _NoWriteEbay:
    ebay = _NoWriteEbay(**kwargs)
    ebay.fulfillment = _drop_rate_postage_ebay(value).fulfillment
    return ebay


@pytest.mark.asyncio
async def test_reconnect_keeps_ready_when_drop_rate_postage_still_matches(monkeypatch):
    ebay = _no_write(_configured_postage())
    harness = Harness(monkeypatch, ebay=ebay)
    await harness.reconnect()
    assert harness.db.row["status"] == "READY"
    assert harness.db.row["last_error_code"] is None
    assert "get_fulfillment_policy" in ebay.calls
    assert ebay.writes == []


@pytest.mark.asyncio
async def test_reconnect_with_changed_drop_rate_postage_blocks_publishing_and_changes_nothing(monkeypatch):
    ebay = _no_write("9.99")
    harness = Harness(monkeypatch, ebay=ebay)
    response = await harness.reconnect()
    assert response.status_code == 200
    assert harness.selection() == SAVED
    # CONNECTED is not READY, so publishing (which needs READY) stays blocked.
    assert harness.db.row["status"] == "CONNECTED"
    assert harness.db.row["last_error_code"] == ebay_oauth.POSTAGE_NOT_VERIFIED
    assert "Complete setup" in response.body.decode()
    assert ebay.writes == []  # the price is never corrected from a reconnect


@pytest.mark.asyncio
@pytest.mark.parametrize("ebay", [
    _drop_rate_postage_ebay("3.49", failing={"get_fulfillment_policy": EbaySellApiError("down", status_code=500)}),
    _drop_rate_postage_ebay("3.49", failing={"get_fulfillment_policy": RuntimeError("timeout")}),
    # PR #1216 review: error types outside the expected ones must not fail the
    # callback before the connection is saved.
    _drop_rate_postage_ebay("3.49", failing={"get_fulfillment_policy": KeyError("shippingOptions")}),
    _drop_rate_postage_ebay("3.49", failing={"get_fulfillment_policy": TypeError("unexpected payload")}),
    _drop_rate_postage_ebay("3.49", failing={"get_fulfillment_policy": OSError("connection reset")}),
    "wrong-marketplace-on-read-back",
])
async def test_reconnect_that_cannot_verify_postage_is_not_ready(monkeypatch, ebay):
    if ebay == "wrong-marketplace-on-read-back":
        ebay = _drop_rate_postage_ebay(_configured_postage())
        listed = ebay.fulfillment

        async def read_back(policy_id):
            ebay.calls.append("get_fulfillment_policy")
            return {**next(row for row in listed if row["fulfillmentPolicyId"] == policy_id),
                    "marketplaceId": "EBAY_US"}

        ebay.get_fulfillment_policy = read_back
    harness = Harness(monkeypatch, ebay=ebay)
    await harness.reconnect()
    assert harness.selection() == SAVED
    assert harness.db.row["status"] == "CONNECTED"
    assert harness.db.row["last_error_code"] == ebay_oauth.POSTAGE_NOT_VERIFIED


@pytest.mark.asyncio
async def test_reconnect_with_a_policy_drop_rate_does_not_own_keeps_ready_as_complete_setup_would(monkeypatch):
    harness = Harness(monkeypatch)  # ship-2 is "Other tool B": Drop Rate never prices it
    await harness.reconnect()
    assert harness.db.row["status"] == "READY"
    assert "get_fulfillment_policy" in harness.ebay.calls


@pytest.mark.asyncio
async def test_reconnect_that_cannot_be_ready_anyway_does_not_read_postage(monkeypatch):
    harness = Harness(monkeypatch, status="CONNECTED", ebay=_drop_rate_postage_ebay("9.99"))
    await harness.reconnect()
    assert harness.db.row["status"] == "CONNECTED"
    assert "get_fulfillment_policy" not in harness.ebay.calls


@pytest.mark.asyncio
async def test_postage_verify_only_never_writes():
    settings = _settings()
    ebay = _PostageEbay(after_update=_configured_postage())
    with pytest.raises(EbaySellApiError, match="differs"):
        await ebay_oauth._sync_drop_rate_postage(ebay, "ship-2", _postage_policy("1.00"), settings,
                                                 verify_only=True)
    assert ebay.updates == []
    same = await ebay_oauth._sync_drop_rate_postage(
        ebay, "ship-2", _postage_policy(_configured_postage()), settings, verify_only=True)
    assert ebay.updates == [] and same["name"] == DROP_RATE_FULFILLMENT_POLICY_NAME
