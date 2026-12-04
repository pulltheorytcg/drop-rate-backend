from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl

import httpx
import pytest

import app.stripe_connect_client as stripe_client_module
import scripts.stripe_transfer_sandbox_selftest as selftest
from app.stripe_connect_client import StripeConnectClient
from scripts.stripe_transfer_sandbox_selftest import _available_minor


ROOT = Path(__file__).resolve().parents[1]
CLIENT_SOURCE = ROOT / "backend" / "app" / "stripe_connect_client.py"
SELFTEST_SOURCE = ROOT / "backend" / "scripts" / "stripe_transfer_sandbox_selftest.py"
RECIPIENT = "acct_1SandboxRecipient"


def test_available_balance_helper_reads_requested_currency() -> None:
    balance = {
        "available": [
            {"currency": "usd", "amount": 1500},
            {"currency": "gbp", "amount": 9100},
        ]
    }
    assert _available_minor(balance, "gbp") == 9100
    assert _available_minor(balance, "eur") == 0


def test_sandbox_funding_refuses_live_key() -> None:
    client = StripeConnectClient(secret_key="sk_live_example")
    with pytest.raises(RuntimeError, match="live Stripe key"):
        asyncio.run(
            client.create_test_available_balance_payment_intent(
                amount_minor=10000,
                currency="gbp",
                idempotency_key="drop-rate:test:funding:123",
            )
        )


def test_sandbox_funding_refund_refuses_live_key() -> None:
    client = StripeConnectClient(secret_key="sk_live_example")
    with pytest.raises(RuntimeError, match="live Stripe key"):
        asyncio.run(
            client.refund_test_payment_intent(
                payment_intent_id="pi_123",
                idempotency_key="drop-rate:test:refund:123",
            )
        )


def test_transfer_primitives_are_idempotency_aware() -> None:
    source = CLIENT_SOURCE.read_text(encoding="utf-8")
    assert '"/transfers"' in source
    assert 'f"/transfers/{transfer_id}/reversals"' in source
    assert '"/refunds"' in source
    assert '"/balance"' in source
    assert '"/payment_intents"' in source
    assert '"pm_card_bypassPending"' in source
    assert "idempotency_key=idempotency_key.strip()" in source


def test_client_no_longer_uses_retired_charges_or_card_tokens() -> None:
    # Stripe retired card-token use on the Charges API (HTTP 400 in sandbox).
    source = CLIENT_SOURCE.read_text(encoding="utf-8")
    assert '"/charges"' not in source
    assert '"/tokens"' not in source
    assert "tok_" not in source
    assert '"source":' not in source


def test_transfer_sandbox_is_fail_closed_and_test_only() -> None:
    source = SELFTEST_SOURCE.read_text(encoding="utf-8")
    assert "TCG_STRIPE_SANDBOX_TRANSFER_SELFTEST" in source
    assert "TCG_STRIPE_SANDBOX_RECIPIENT_ACCOUNT_ID" in source
    assert 'startswith("sk_test_")' in source
    assert "stripe_connect_live_enabled" in source
    assert "stripe_payout_execution_enabled" in source
    assert 'transfers_status != "active"' in source
    assert 'account.get("payouts_enabled")' in source
    # It never touches the Drop Rate database.
    assert "asyncpg" not in source
    assert "app.db" not in source


def test_transfer_sandbox_proves_100_10_90_execution_leg() -> None:
    source = SELFTEST_SOURCE.read_text(encoding="utf-8")
    assert "TRANSFER_MINOR = 9000" in source
    assert "FUNDING_MINOR = 10000" in source
    assert "create_test_available_balance_payment_intent" in source
    assert "create_transfer" in source
    assert "reverse_transfer" in source
    assert "refund_test_payment_intent" in source
    assert '"transfer_idempotent": True' in source
    assert '"reversal_idempotent": True' in source
    assert '"funding_refunded": True' in source


def test_cleanup_reverses_transfer_before_refunding_platform_funding() -> None:
    source = SELFTEST_SOURCE.read_text(encoding="utf-8")
    finally_block = source[source.index("    finally:") :]
    assert finally_block.index("reverse_transfer") < finally_block.index(
        "refund_test_payment_intent"
    )
    assert "transfer_id is None or reversal_done" in finally_block


# --- End-to-end run against a fake Stripe (no network, no database) ---------


class FakeStripe:
    """Minimal in-memory Stripe: replays responses for a repeated idempotency key."""

    def __init__(
        self,
        *,
        funding_status: str = "succeeded",
        fail_transfer: bool = False,
        country: str = "GB",
        lands: str = "available",
        late_reads: int = 0,
    ) -> None:
        self.funding_status = funding_status
        self.fail_transfer = fail_transfer
        self.country = country
        # Where a succeeded funding payment lands: "available" (optionally only
        # after `late_reads` more balance reads) or "pending".
        self.lands = lands
        self.late_reads = late_reads
        self.unsettled = 0
        self.pending = 0
        self.funding_id: str | None = None
        self.available = 50_000
        self.calls: list[tuple[str, str, dict[str, str], str | None]] = []
        self._replays: dict[str, httpx.Response] = {}
        self._counter = 0

    def _id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_fake{self._counter}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        form = dict(parse_qsl(request.content.decode())) if request.content else {}
        key = request.headers.get("Idempotency-Key")
        self.calls.append((request.method, path, form, key))
        assert request.headers["Authorization"].startswith("Bearer sk_test_")
        if key and key in self._replays:
            return self._replays[key]
        response = self._respond(request.method, path, form)
        if key and response.status_code < 300:
            self._replays[key] = response
        return response

    def _respond(self, method: str, path: str, form: dict[str, str]) -> httpx.Response:
        if method == "GET" and path == f"/v1/accounts/{RECIPIENT}":
            return httpx.Response(
                200,
                json={
                    "id": RECIPIENT,
                    "capabilities": {"transfers": "active"},
                    "payouts_enabled": True,
                },
            )
        if method == "GET" and path == "/v1/account":
            return httpx.Response(200, json={"id": "acct_platform", "country": self.country})
        if method == "GET" and path == "/v1/balance":
            if self.unsettled and self.late_reads <= 0:
                self.available += self.unsettled
                self.unsettled = 0
            self.late_reads -= 1
            return httpx.Response(
                200,
                json={
                    "available": [{"currency": "gbp", "amount": self.available}],
                    "pending": [{"currency": "gbp", "amount": self.pending}],
                },
            )
        if method == "GET" and path == f"/v1/payment_intents/{self.funding_id}":
            settled = self.lands == "available" and not self.unsettled
            return httpx.Response(
                200,
                json={
                    "id": self.funding_id,
                    "latest_charge": {
                        "id": "ch_fake",
                        "balance_transaction": {
                            "status": "available" if settled else "pending",
                            "currency": "gbp",
                            "amount": 10_000,
                            "net": 9_830,
                            "available_on": 1_765_000_000,
                        },
                    },
                },
            )
        if method == "POST" and path == "/v1/payment_intents":
            amount = int(form["amount"])
            succeeded = self.funding_status == "succeeded"
            if succeeded:
                if self.lands == "pending":
                    self.pending += amount
                elif self.late_reads:
                    self.unsettled += amount
                else:
                    self.available += amount
            self.funding_id = self._id("pi")
            return httpx.Response(
                200,
                json={
                    "id": self.funding_id,
                    "object": "payment_intent",
                    "amount": amount,
                    "amount_received": amount if succeeded else 0,
                    "currency": form["currency"],
                    "status": self.funding_status,
                    "latest_charge": self._id("ch") if succeeded else None,
                    "livemode": False,
                },
            )
        if method == "POST" and path == "/v1/transfers":
            if self.fail_transfer:
                return httpx.Response(
                    400, json={"error": {"type": "invalid_request_error", "message": "no"}}
                )
            amount = int(form["amount"])
            self.available -= amount
            return httpx.Response(
                200, json={"id": self._id("tr"), "amount": amount, "livemode": False}
            )
        if method == "POST" and path.startswith("/v1/transfers/") and path.endswith(
            "/reversals"
        ):
            amount = int(form["amount"])
            self.available += amount
            return httpx.Response(200, json={"id": self._id("trr"), "amount": amount})
        if method == "POST" and path == "/v1/refunds":
            pi = form["payment_intent"]
            if self.lands == "pending":
                self.pending -= 10_000
            else:
                self.available -= 10_000
            return httpx.Response(
                200,
                json={
                    "id": self._id("re"),
                    "payment_intent": pi,
                    "charge": "ch_fake",
                    "amount": 10_000,
                    "status": "succeeded",
                },
            )
        return httpx.Response(404, json={"error": {"message": f"unexpected {method} {path}"}})


@pytest.fixture
def fake_stripe(monkeypatch: pytest.MonkeyPatch):
    def install(**kwargs) -> FakeStripe:
        fake = FakeStripe(**kwargs)
        real_async_client = httpx.AsyncClient

        def factory(*args, **client_kwargs):
            client_kwargs["transport"] = httpx.MockTransport(fake.handler)
            return real_async_client(*args, **client_kwargs)

        monkeypatch.setattr(stripe_client_module.httpx, "AsyncClient", factory)
        monkeypatch.setattr(selftest, "BALANCE_WAIT_SECONDS", 0)
        monkeypatch.setenv("TCG_STRIPE_SANDBOX_TRANSFER_SELFTEST", "true")
        monkeypatch.setenv("TCG_STRIPE_SANDBOX_RECIPIENT_ACCOUNT_ID", RECIPIENT)
        monkeypatch.setattr(
            selftest,
            "get_settings",
            lambda: SimpleNamespace(
                stripe_secret_key="sk_test_fake",
                stripe_connect_live_enabled=False,
                stripe_payout_execution_enabled=False,
            ),
        )
        return fake

    return install


def _posts(fake: FakeStripe) -> list[tuple[str, dict[str, str], str | None]]:
    return [(path, form, key) for method, path, form, key in fake.calls if method == "POST"]


def test_full_run_funds_with_payment_intent_and_passes(fake_stripe, capsys) -> None:
    fake = fake_stripe()
    asyncio.run(selftest._run())

    result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert result == {
        "stripe_transfer_sandbox_selftest": "PASS",
        "currency": "GBP",
        "funding_minor": 10000,
        "transfer_minor": 9000,
        "transfer_idempotent": True,
        "reversal_minor": 9000,
        "reversal_idempotent": True,
        "funding_refunded": True,
        "livemode": False,
    }

    posts = _posts(fake)
    paths = [path for path, _, _ in posts]
    assert paths[0] == "/v1/payment_intents"
    assert paths[1:3] == ["/v1/transfers", "/v1/transfers"]
    assert paths[3].endswith("/reversals") and paths[4].endswith("/reversals")
    assert paths[5] == "/v1/refunds"
    assert len(paths) == 6
    assert not any(p.startswith(("/v1/charges", "/v1/tokens")) for _, p, _, _ in fake.calls)

    _, funding_form, funding_key = posts[0]
    # A GB platform: the international available-balance test card.
    assert funding_form["payment_method"] == "pm_card_bypassPendingInternational"
    assert funding_form["payment_method_types[0]"] == "card"
    assert funding_form["confirm"] == "true"
    assert funding_form["amount"] == "10000"
    assert funding_form["currency"] == "gbp"
    assert "source" not in funding_form
    assert "return_url" not in funding_form
    assert funding_key.startswith("drop-rate:sandbox-funding:")

    # Replays reuse the same idempotency key and get the same object back.
    assert posts[1][2] == posts[2][2]
    assert posts[3][2] == posts[4][2]

    _, refund_form, refund_key = posts[5]
    assert refund_form["payment_intent"].startswith("pi_")
    assert "charge" not in refund_form
    assert refund_key.startswith("drop-rate:sandbox-refund:")
    assert fake.available == 50_000


def test_unsucceeded_funding_stops_before_any_transfer_or_refund(fake_stripe) -> None:
    fake = fake_stripe(funding_status="requires_action")
    with pytest.raises(RuntimeError, match="did not succeed"):
        asyncio.run(selftest._run())
    assert [path for path, _, _ in _posts(fake)] == ["/v1/payment_intents"]


def test_failed_transfer_refunds_the_funding_payment_intent(fake_stripe) -> None:
    fake = fake_stripe(fail_transfer=True)
    with pytest.raises(stripe_client_module.StripeApiError):
        asyncio.run(selftest._run())
    posts = _posts(fake)
    assert [path for path, _, _ in posts] == [
        "/v1/payment_intents",
        "/v1/transfers",
        "/v1/refunds",
    ]
    assert posts[2][1]["payment_intent"].startswith("pi_")
    assert posts[2][2].endswith(":cleanup")
    assert fake.available == 50_000


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"stripe_secret_key": "sk_live_fake"}, "test key"),
        ({"stripe_connect_live_enabled": True}, "live Connect"),
        ({"stripe_payout_execution_enabled": True}, "payout execution"),
    ],
)
def test_guards_refuse_before_any_stripe_call(
    fake_stripe, monkeypatch: pytest.MonkeyPatch, overrides, message
) -> None:
    fake = fake_stripe()
    values = {
        "stripe_secret_key": "sk_test_fake",
        "stripe_connect_live_enabled": False,
        "stripe_payout_execution_enabled": False,
        **overrides,
    }
    monkeypatch.setattr(selftest, "get_settings", lambda: SimpleNamespace(**values))
    with pytest.raises(RuntimeError, match=message):
        asyncio.run(selftest._run())
    assert fake.calls == []


def test_skipped_when_flag_is_off(fake_stripe, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    fake = fake_stripe()
    monkeypatch.setenv("TCG_STRIPE_SANDBOX_TRANSFER_SELFTEST", "false")
    asyncio.run(selftest._run())
    assert json.loads(capsys.readouterr().out) == {"stripe_transfer_sandbox_selftest": "SKIPPED"}
    assert fake.calls == []


def test_us_platform_funds_with_the_us_available_balance_card(fake_stripe, capsys) -> None:
    fake = fake_stripe(country="US")
    asyncio.run(selftest._run())
    assert '"PASS"' in capsys.readouterr().out
    assert _posts(fake)[0][1]["payment_method"] == "pm_card_bypassPending"


def test_payment_method_choice_follows_platform_country() -> None:
    choose = stripe_client_module.sandbox_available_balance_payment_method
    assert choose("US") == "pm_card_bypassPending"
    assert choose("gb") == "pm_card_bypassPendingInternational"
    assert choose(None) == "pm_card_bypassPendingInternational"


def test_funding_refuses_any_other_payment_method() -> None:
    client = StripeConnectClient(secret_key="sk_test_example")
    with pytest.raises(ValueError, match="available-balance test payment method"):
        asyncio.run(
            client.create_test_available_balance_payment_intent(
                amount_minor=10000,
                currency="gbp",
                idempotency_key="drop-rate:test:funding:123",
                payment_method="pm_card_visa",
            )
        )


def test_balance_that_arrives_a_moment_late_still_passes(fake_stripe, capsys) -> None:
    fake = fake_stripe(late_reads=2)
    asyncio.run(selftest._run())
    assert '"PASS"' in capsys.readouterr().out
    balance_reads = [path for method, path, _, _ in fake.calls if path == "/v1/balance"]
    assert len(balance_reads) == 3  # before; not there on the first look; there on the second


def test_funding_left_pending_reports_balances_and_is_refunded(fake_stripe) -> None:
    fake = fake_stripe(lands="pending")
    with pytest.raises(RuntimeError) as failure:
        asyncio.run(selftest._run())
    message = str(failure.value)
    assert "did not make enough GBP available" in message
    assert "platform_country=GB" in message
    assert "payment_method=pm_card_bypassPendingInternational" in message
    assert "available={'gbp': 50000}" in message and "pending={'gbp': 10000}" in message
    assert "balance_transaction=status:pending currency:gbp amount:10000" in message
    # No transfer was attempted, and the £100 funding was refunded in cleanup.
    posts = _posts(fake)
    assert [path for path, _, _ in posts] == ["/v1/payment_intents", "/v1/refunds"]
    assert posts[1][1]["payment_intent"] == fake.funding_id and posts[1][2].endswith(":cleanup")
    balance_reads = [path for method, path, _, _ in fake.calls if path == "/v1/balance"]
    assert len(balance_reads) == 1 + selftest.BALANCE_CHECKS
