"""R6 in the live shadow (paid_check_shadow.py, Fable 8 Dec 2026): silent, founder and test scans only, off."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import paid_check_shadow as pc

PAID = {"provider_id": "OP06-119", "number": "OP06-119", "name": "Sanji"}


def test_everything_agreeing_is_not_flagged():
    out = pc.check({"snapped_number": "OP06-119", "picture_pick": {"card_number": "OP06-119", "provider_id": "OP06-119"}}, PAID)
    assert out == {"flag": False, "disagreed": [], "checks": {"number": "agrees", "picture_card": "agrees",
                   "picture_printing": "agrees"}, "paid_number": "OP06-119", "paid_provider_id": "OP06-119", "shown": False}


@pytest.mark.parametrize("record,disagreed", [
    ({"snapped_number": "OP01-001"}, ["number"]),
    ({"snapped_number": "OP06-119", "picture_pick": {"card_number": "OP01-001", "provider_id": "OP01-001"}}, ["picture_card"]),
    ({"snapped_number": "OP06-119", "picture_pick": {"card_number": "OP06-119", "provider_id": "OP06-119_p1"}},
     ["picture_printing"]),
])
def test_each_check_names_itself_when_it_disagrees(record, disagreed):
    out = pc.check(record, PAID)
    assert out["flag"] is True and out["disagreed"] == disagreed and out["shown"] is False


def test_nothing_read_is_not_a_disagreement():
    out = pc.check({}, PAID)
    assert out["flag"] is False and set(out["checks"].values()) == {"not_read"}
    assert pc.check({"snapped_number": "OP06-119"}, None)["checks"]["number"] == "not_read"
    assert pc.check({"snapped_number": "006/165"}, {"number": "6/165"})["checks"]["number"] == "agrees"


class _Connection:
    def __init__(self):
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append(sql)
        return PAID


def _attach(monkeypatch, *, on, founder, record=None):
    from app import live_pre_read

    async def allowed(connection, settings):
        return founder
    monkeypatch.setattr(live_pre_read, "pre_read_allowed", allowed)
    record = record if record is not None else {"snapped_number": "OP01-001"}
    connection = _Connection()
    asyncio.run(pc.attach(connection, record, "run-1", SimpleNamespace(paid_check_shadow_enabled=on)))
    return record, connection


def test_off_by_default_and_for_sellers_nothing_is_read_or_written(monkeypatch):
    assert pc.enabled(SimpleNamespace()) is False
    record, connection = _attach(monkeypatch, on=False, founder=True)
    assert "paid_check" not in record and connection.calls == []
    record, connection = _attach(monkeypatch, on=True, founder=False)
    assert "paid_check" not in record and connection.calls == []


def test_a_founder_scan_gets_the_silent_check(monkeypatch):
    record, connection = _attach(monkeypatch, on=True, founder=True)
    assert record["paid_check"]["flag"] is True and record["paid_check"]["disagreed"] == ["number"]
    assert record["paid_check"]["shown"] is False and connection.calls == [pc.PAID_TOP_SQL]


def test_a_reader_error_is_left_alone_and_a_failure_never_raises(monkeypatch):
    record, connection = _attach(monkeypatch, on=True, founder=True, record={"silence_cause": "READER_ERROR"})
    assert "paid_check" not in record

    class Broken:
        async def fetchrow(self, *args):
            raise RuntimeError("down")
    from app import live_pre_read

    async def allowed(connection, settings):
        return True
    monkeypatch.setattr(live_pre_read, "pre_read_allowed", allowed)
    record = {"snapped_number": "OP01-001"}
    asyncio.run(pc.attach(Broken(), record, "run-1", SimpleNamespace(paid_check_shadow_enabled=True)))
    assert "paid_check" not in record
