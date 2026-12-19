"""Scanner pilots follow the lists, not the founder role, once TCG_PILOTS_LIST_ONLY is on (Plan 32 step 2).

Off (the default) keeps today's rule: founders always, sellers when listed. On: a founder's account is treated
exactly like a seller's, so testing a pilot from a listed seller test account shows what every listed account sees.
Covered for the three rules every pilot goes through: live number reading (which also decides the early sheet,
free-first read, paid-check shadow, stream probe and late name read), the capture check, and "Sell for £X".
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app import live_pre_read, pilot_access, recognition, scan_sell
from app import settings as settings_module

FOUNDER_OWNER = "0f0f0f0f-0000-4000-8000-000000000001"
TEST_SELLER = "e6e1c6d9-4ebf-4491-abff-d17f95a8110e"
OTHER_SELLER = "1a1a1a1a-0000-4000-8000-000000000002"


class Connection:
    def __init__(self, founder: bool, owner_id: str | None, busy: bool = False):
        self.founder, self.owner_id, self.busy = founder, owner_id, busy
        self.admin_checks = 0

    async def fetchval(self, sql, *args):
        assert sql == "select tcg.is_platform_admin()"
        self.admin_checks += 1
        if self.busy:
            raise RuntimeError("database busy")
        return self.founder


async def _owner(connection):
    if connection.owner_id is None:
        raise RuntimeError("no active owner membership")
    return {"id": connection.owner_id}


def _pre_read(monkeypatch, *, founder, owner_id, listed, list_only, busy=False):
    monkeypatch.setattr(live_pre_read, "current_owner", _owner)
    settings = SimpleNamespace(live_pre_read_owner_ids=listed, pilots_list_only=list_only)
    connection = Connection(founder, owner_id, busy)
    return asyncio.run(live_pre_read.pre_read_allowed(connection, settings)), connection


def test_the_switch_is_off_by_default_and_read_failsafe(monkeypatch):
    assert pilot_access.founders_automatic(SimpleNamespace()) is True
    assert settings_module.Settings.__dataclass_fields__["pilots_list_only"].default is False
    source = Path(settings_module.__file__).read_text(encoding="utf-8")
    assert 'pilots_list_only=_failsafe_boolean("TCG_PILOTS_LIST_ONLY", False)' in source
    monkeypatch.setenv("TCG_PILOTS_LIST_ONLY", "not-a-boolean")
    assert settings_module._failsafe_boolean("TCG_PILOTS_LIST_ONLY", False) is False   # bad value: today's rule


@pytest.mark.parametrize("list_only", [False, True])
def test_live_reading_for_sellers_is_the_same_either_way(monkeypatch, list_only):
    assert _pre_read(monkeypatch, founder=False, owner_id=TEST_SELLER, listed=(TEST_SELLER,),
                     list_only=list_only)[0] is True
    assert _pre_read(monkeypatch, founder=False, owner_id=OTHER_SELLER, listed=(TEST_SELLER,),
                     list_only=list_only)[0] is False
    assert _pre_read(monkeypatch, founder=False, owner_id=TEST_SELLER, listed=(), list_only=list_only)[0] is False


def test_live_reading_founders_automatic_while_off(monkeypatch):
    allowed, _ = _pre_read(monkeypatch, founder=True, owner_id=FOUNDER_OWNER, listed=(), list_only=False)
    assert allowed is True


def test_live_reading_founders_listed_only_while_on(monkeypatch):
    allowed, connection = _pre_read(monkeypatch, founder=True, owner_id=FOUNDER_OWNER, listed=(), list_only=True)
    assert allowed is False and connection.admin_checks == 0          # the founder role is not even asked
    allowed, _ = _pre_read(monkeypatch, founder=True, owner_id=FOUNDER_OWNER, listed=(FOUNDER_OWNER,), list_only=True)
    assert allowed is True                                            # a listed founder account, like a seller


@pytest.mark.parametrize("list_only", [False, True])
def test_live_reading_fails_closed(monkeypatch, list_only):
    assert _pre_read(monkeypatch, founder=True, owner_id=FOUNDER_OWNER, listed=(), list_only=list_only,
                     busy=True)[0] is False
    assert _pre_read(monkeypatch, founder=False, owner_id=None, listed=(TEST_SELLER,), list_only=list_only)[0] is False


def _capture(monkeypatch, *, founder, owner_id, listed, list_only):
    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection(founder, owner_id)

    monkeypatch.setattr(recognition, "user_connection", connection)
    monkeypatch.setattr("app.ownership.current_owner", _owner)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    settings = SimpleNamespace(capture_gate_owner_ids=listed, pilots_list_only=list_only)
    return asyncio.run(recognition._capture_gate_scanner(request, SimpleNamespace(user_id="u"), settings))


def test_capture_check_follows_the_same_switch(monkeypatch):
    assert _capture(monkeypatch, founder=True, owner_id=FOUNDER_OWNER, listed=(), list_only=False) is True
    assert _capture(monkeypatch, founder=True, owner_id=FOUNDER_OWNER, listed=(), list_only=True) is False
    assert _capture(monkeypatch, founder=True, owner_id=FOUNDER_OWNER, listed=(FOUNDER_OWNER,), list_only=True) is True
    for list_only in (False, True):
        assert _capture(monkeypatch, founder=False, owner_id=TEST_SELLER, listed=(TEST_SELLER,),
                        list_only=list_only) is True
        assert _capture(monkeypatch, founder=False, owner_id=OTHER_SELLER, listed=(TEST_SELLER,),
                        list_only=list_only) is False


def test_sell_for_x_follows_the_same_switch():
    founder, seller = uuid4(), uuid4()

    def settings(**extra):
        return SimpleNamespace(scan_sell_enabled=True, scan_sell_owner_ids=(), scan_sell_all_sellers=False, **extra)

    assert scan_sell.allowed_owner(settings(), founder, True)                                    # today's rule
    assert not scan_sell.allowed_owner(settings(pilots_list_only=True), founder, True)          # listed only
    listed = settings(pilots_list_only=True)
    listed.scan_sell_owner_ids = (str(founder),)
    assert scan_sell.allowed_owner(listed, founder, True)
    every = settings(pilots_list_only=True)
    every.scan_sell_all_sellers = True
    assert scan_sell.allowed_owner(every, founder, True) and scan_sell.allowed_owner(every, seller, False)
    main_off = settings(pilots_list_only=True)
    main_off.scan_sell_enabled = False
    main_off.scan_sell_owner_ids = (str(founder),)
    assert not scan_sell.allowed_owner(main_off, founder, True)                                 # pilot off: nobody


def test_every_founder_pilot_rule_goes_through_the_switch():
    """No new scanner pilot may grant founders automatically without the switch (one rule, three places)."""
    sources = {
        "live_pre_read.py": Path(live_pre_read.__file__).read_text(encoding="utf-8"),
        "recognition.py": Path(recognition.__file__).read_text(encoding="utf-8"),
        "scan_sell.py": Path(scan_sell.__file__).read_text(encoding="utf-8"),
    }
    assert ('if founders_automatic(settings) and await connection.fetchval("select tcg.is_platform_admin()"):'
            in sources["live_pre_read.py"])
    capture = sources["recognition.py"].split("async def _capture_gate_scanner", 1)[1].split("\n@router", 1)[0]
    assert 'if founders_automatic(settings) and await connection.fetchval("select tcg.is_platform_admin()"):' in capture
    assert "if founder and founders_automatic(settings):" in sources["scan_sell.py"]
    # Every other scanner pilot asks live_pre_read.pre_read_allowed, so it follows the same switch.
    founder_scanner = sources["recognition.py"].split("async def _founder_scanner", 1)[1].split("\nasync def", 1)[0]
    assert "return await pre_read_allowed(connection, settings)" in founder_scanner
