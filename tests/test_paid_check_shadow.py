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


def test_the_12_dec_false_alarms_are_gone():
    """Owner session 12 Dec 12:23 (SCAN-REVIEW-2026-12-12.md): 5 of 6 R6 flags were false."""
    # Rayleigh OP13-066: two suppliers' ids, verified to one catalogue card.
    out = pc.check({"snapped_number": "OP13-066", "picture_pick": {"card_number": "OP13-066", "provider_id": "OP13-066"}},
                   {"provider_id": "569113/OP13-066", "number": "OP13-066", "catalogue_id": "85a94d5b"}, ["85a94d5b"])
    assert out["flag"] is False and out["checks"]["picture_printing"] == "agrees"
    # Pikachu: the catalogue's bare "58" is the card read as "58/102" (no longer "58102" != "58").
    out = pc.check({"snapped_number": "58/102", "picture_pick": {"card_number": "58/102", "provider_id": "base1-58"}},
                   {"provider_id": "base1-58", "number": "58", "catalogue_id": "fd53496c"})
    assert out["flag"] is False and out["checks"]["number"] == "agrees" and out["checks"]["picture_card"] == "agrees"
    # Piccolo BT23-048 and Kyros OP10-046: look-alike groups are judged at card level only.
    for number, pick in (("BT23-048", "428023:BT23-048.png"), ("OP10-046", "OP10-046_r1")):
        out = pc.check({"snapped_number": number, "picture_pick": {"card_number": number, "provider_id": pick}},
                       {"provider_id": "x", "number": number, "catalogue_id": "c1"}, ["c2"])
        assert out["flag"] is False and out["checks"]["picture_printing"] == "not_read"


def test_real_disagreements_still_flag():
    # Another printing, not verified to the paid card's catalogue card.
    out = pc.check({"snapped_number": "OP06-119", "picture_pick": {"card_number": "OP06-119", "provider_id": "OP06-119_p1"}},
                   {"provider_id": "OP06-119", "number": "OP06-119", "catalogue_id": "c1"}, ["c2"])
    assert out["disagreed"] == ["picture_printing"]
    # Another card, another set size, another number: still disagree.
    assert pc.check({"snapped_number": "58/64"}, {"number": "58/102"})["checks"]["number"] == "disagrees"
    assert pc.check({"snapped_number": "OP10-045"}, {"number": "OP10-046"})["checks"]["number"] == "disagrees"


def test_same_number_rule():
    assert pc.same_number("019/64", "019/064") and pc.same_number("58", "58/102") and pc.same_number("op06-119", "OP06-119")
    assert not pc.same_number("58/64", "58/102") and not pc.same_number("", "") and not pc.same_number("580", "58/102")
