"""The owner's test seller account gets the live pre-read (owner decision 6 Dec 2026).

Founder accounts, plus owners listed in TCG_LIVE_PRE_READ_OWNER_IDS (comma-separated owner ids;
empty = founders only). The same rule answers the scanner's flag and the pre-read route; every
other seller is unchanged.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app import live_pre_read as pre_read
from app import recognition
from app import settings as settings_module

TEST_OWNER = "2f0c6a4e-7d1b-4c3a-9e55-0b8a6d2f4c11"


class Connection:
    def __init__(self, founder: bool, owner_id: str | None):
        self.founder, self.owner_id = founder, owner_id

    async def fetchval(self, sql, *args):
        assert sql == "select tcg.is_platform_admin()"
        return self.founder


def _allowed(monkeypatch, *, founder, owner_id, listed):
    async def owner(connection):
        if connection.owner_id is None:
            raise RuntimeError("no active owner membership")
        return {"id": connection.owner_id}

    monkeypatch.setattr(pre_read, "current_owner", owner)
    settings = SimpleNamespace(live_pre_read_owner_ids=listed)
    return asyncio.run(pre_read.pre_read_allowed(Connection(founder, owner_id), settings))


def test_founders_and_listed_owners_only(monkeypatch):
    assert _allowed(monkeypatch, founder=True, owner_id=None, listed=()) is True
    assert _allowed(monkeypatch, founder=False, owner_id=TEST_OWNER, listed=()) is False          # empty: founders only
    assert _allowed(monkeypatch, founder=False, owner_id=TEST_OWNER, listed=(TEST_OWNER,)) is True
    assert _allowed(monkeypatch, founder=False, owner_id=TEST_OWNER.upper(), listed=(TEST_OWNER,)) is True
    assert _allowed(monkeypatch, founder=False, owner_id="11111111-1111-4111-8111-111111111111",
                    listed=(TEST_OWNER,)) is False                                                    # other sellers unchanged
    assert _allowed(monkeypatch, founder=False, owner_id=None, listed=(TEST_OWNER,)) is False       # no membership


def test_the_variable_is_read_leniently(monkeypatch):
    monkeypatch.setenv("TCG_LIVE_PRE_READ_OWNER_IDS", f" {TEST_OWNER.upper()} , not-a-uuid,,{TEST_OWNER}")
    assert settings_module._lenient_uuid_list("TCG_LIVE_PRE_READ_OWNER_IDS") == (TEST_OWNER,)
    monkeypatch.delenv("TCG_LIVE_PRE_READ_OWNER_IDS")
    assert settings_module._lenient_uuid_list("TCG_LIVE_PRE_READ_OWNER_IDS") == ()
    source = settings_module.__file__ and open(settings_module.__file__, encoding="utf-8").read()
    assert 'live_pre_read_owner_ids=_lenient_uuid_list("TCG_LIVE_PRE_READ_OWNER_IDS")' in source


@pytest.mark.parametrize("listed,expected", [((), False), ((TEST_OWNER,), True)])
def test_the_scanner_flag_follows_the_same_rule(monkeypatch, listed, expected):
    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection(False, TEST_OWNER)

    async def owner(conn):
        return {"id": conn.owner_id}

    monkeypatch.setattr(pre_read, "current_owner", owner)
    monkeypatch.setattr(recognition, "user_connection", connection)
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(
        openai_api_key="k", recognition_model="m", recognition_exact_threshold_bps=9400,
        recognition_min_margin_bps=800, recognition_high_value_review_minor=50_000, recognition_max_image_bytes=1,
        live_pre_read_enabled=True, ocr_reader_url="http://reader", live_pre_read_owner_ids=listed))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    status = asyncio.run(recognition.recognition_status(request, SimpleNamespace(user_id="u")))
    assert status["scan_settings"]["live_pre_read"] is expected


def test_the_route_refuses_everyone_else_with_403():
    source = open(pre_read.__file__, encoding="utf-8").read()
    assert "if not await pre_read_allowed(connection, settings):" in source
    assert 'raise HTTPException(status_code=403, detail="Live number reading is for founder and listed test accounts")' in source
    assert "require_platform_admin" not in source
