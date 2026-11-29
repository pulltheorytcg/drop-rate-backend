"""Unit checks for the automatic payout switches (plan 16 automation)."""
from app import auto_payouts


def test_enabled_by_default_and_kill_switch(monkeypatch):
    monkeypatch.delenv("TCG_AUTO_PAYOUTS_ENABLED", raising=False)
    assert auto_payouts.auto_payouts_enabled()
    monkeypatch.setenv("TCG_AUTO_PAYOUTS_ENABLED", "false")
    assert not auto_payouts.auto_payouts_enabled()


def test_cap_defaults_to_250_pounds(monkeypatch):
    monkeypatch.delenv("TCG_AUTO_PAYOUT_MAX_MINOR", raising=False)
    assert auto_payouts.auto_payout_max_minor() == 25_000
    monkeypatch.setenv("TCG_AUTO_PAYOUT_MAX_MINOR", "nonsense")
    assert auto_payouts.auto_payout_max_minor() == 25_000
    monkeypatch.setenv("TCG_AUTO_PAYOUT_MAX_MINOR", "-5")
    assert auto_payouts.auto_payout_max_minor() == 0


async def _noop(*args, **kwargs):
    raise AssertionError("must not touch the database when switched off")


def test_switched_off_does_nothing(monkeypatch):
    import asyncio
    monkeypatch.setenv("TCG_AUTO_PAYOUTS_ENABLED", "false")
    monkeypatch.setattr(auto_payouts, "user_connection", _noop)
    counts = asyncio.run(auto_payouts.run_auto_payouts(None, None))
    assert set(counts.values()) == {0}


def test_auto_payouts_only_pay_sellers_and_skip_open_requests():
    sql = auto_payouts.CANDIDATES_SQL
    assert "owner_type='CONSIGNOR'" in sql and "status in ('REQUESTED','APPROVED')" in sql
    assert "SELLER_BALANCE_NEGATIVE" in auto_payouts.PROBLEM_CODES
