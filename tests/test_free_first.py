"""Free reader first (overnight part 2, sections B, C, E, 7 Dec 2026): what may move, and when nothing does."""
from __future__ import annotations

import asyncio
import base64
import dataclasses
from types import SimpleNamespace

import pytest

from app import free_first, recognition
from app.settings import Settings

ON = SimpleNamespace(ocr_free_first_number_picture=True, ocr_free_first_number_name=True)
OFF = SimpleNamespace(ocr_free_first_number_picture=False, ocr_free_first_number_name=False)


def cand(i, number, name, provider_id=None, rank=None, **extra):
    return {"id": f"c{i}", "rank": rank if rank is not None else i, "provider_id": provider_id, "catalogue_id": f"cat{i}",
            "candidate_snapshot": {"card_number": number, "name": name}, **extra}


PAID = {"run": {"id": "run-1", "top_catalogue_id": "cat1"},
        "candidates": [cand(1, "ST04-003", "Kaido"), cand(2, "P-040", "Kaido", "P-040"),
                       cand(3, "P-040", "Kaido", "P-040_p1"), cand(4, "OP01-120", "Shanks")]}


def test_settings_are_off_by_default():
    defaults = {f.name: f.default for f in dataclasses.fields(Settings)}
    assert defaults["ocr_free_first_number_picture"] is False and defaults["ocr_free_first_number_name"] is False


def test_a_picture_answer_moves_its_printing_first_and_nothing_else_changes():
    record = {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "P-040",
              "picture_pick": {"provider_id": "P-040_p1", "name": "Kaido"}}
    out = free_first.apply(PAID, record, ON)
    first = sorted(out["candidates"], key=lambda c: c["rank"])[0]
    assert first["id"] == "c3" and first["free_first"] is True
    assert out["run"] == PAID["run"]                                   # the scan row keeps the paid top card
    assert out["free_reader"] == {"accepted": True, "by": "PICTURE", "shown_first": True, "candidate_id": "c3"}
    assert [c["id"] for c in PAID["candidates"]] == ["c1", "c2", "c3", "c4"]   # the paid answer object untouched


def test_a_name_answer_names_one_card_and_keeps_the_paid_order_of_its_versions():
    record = {"would_accept": True, "accepted_by": "NAME", "snapped_number": "P-040", "name_text": "Kaido", "strip_text": "P-040"}
    out = free_first.apply(PAID, record, ON)
    assert sorted(out["candidates"], key=lambda c: c["rank"])[0]["id"] == "c2"
    two_cards = {**PAID, "candidates": PAID["candidates"] + [cand(5, "P-040", "Piccolo, The Strategist")]}
    both = {**record, "name_text": "Kaido Piccolo, The Strategist"}
    assert free_first.apply(two_cards, both, ON)["free_reader"]["reason"] == "NOT_AMONG_SUGGESTIONS"


@pytest.mark.parametrize("record,settings,reason", [
    ({"would_accept": False, "snapped_number": "P-040"}, ON, "NOT_ACCEPTED"),
    ({"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "P-040",
      "picture_pick": {"provider_id": "P-040", "name": "Kaido"}}, OFF, "BRANCH_OFF"),
    ({"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "OP09-118",
      "picture_pick": {"provider_id": "x", "name": "Rayleigh"}}, ON, "NOT_AMONG_SUGGESTIONS"),
])
def test_otherwise_the_answer_is_exactly_the_paid_one(record, settings, reason):
    out = free_first.apply(PAID, record, settings)
    assert out["candidates"] == PAID["candidates"] and out["free_reader"]["reason"] == reason
    assert out["free_reader"]["shown_first"] is False


def test_photo_bytes():
    assert free_first.photo_bytes("data:image/jpeg;base64," + base64.b64encode(b"jpg").decode()) == b"jpg"
    assert free_first.photo_bytes("data:text/plain;base64,AA==") is None
    assert free_first.photo_bytes("data:image/jpeg;base64,***") is None


def test_a_late_or_failed_free_read_is_ignored():
    async def scenario():
        slow = asyncio.create_task(asyncio.sleep(5, result={"would_accept": True}))
        assert await free_first.wait(slow, 0.05) is None
        await asyncio.sleep(0)
        assert slow.cancelled()

        async def boom():
            raise RuntimeError("READER_HTTP_503")
        assert await free_first.wait(asyncio.create_task(boom()), 1.0) is None
        done = asyncio.create_task(asyncio.sleep(0, result={"would_accept": True}))
        assert await free_first.wait(done, 1.0) == {"would_accept": True}
    asyncio.run(scenario())


@pytest.mark.parametrize("free", ["slow", "down", "accepts"])
def test_the_scan_answer_falls_through_when_the_free_reader_is_slow_or_down(monkeypatch, free):
    """Section E3: reader down or slower than the wait: the paid answer goes out with no error."""
    async def paid(*args, **kwargs):
        return {"run": {"id": "run-1", "top_catalogue_id": "cat1"}, "candidates": [dict(c) for c in PAID["candidates"]]}

    async def start(*args, **kwargs):
        async def slow():
            await asyncio.sleep(5)
        async def down():
            raise RuntimeError("READER_HTTP_503")
        async def accepts():
            return {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "P-040",
                    "picture_pick": {"provider_id": "P-040", "name": "Kaido"}}
        return asyncio.create_task({"slow": slow, "down": down, "accepts": accepts}[free]())

    settings = SimpleNamespace(**vars(ON), recognition_reference_downloads_per_scan=24)
    monkeypatch.setattr(recognition, "get_settings", lambda: settings)
    monkeypatch.setattr(recognition, "scan_capacity", lambda s: {"per_user_max_in_flight": 2})
    monkeypatch.setattr(recognition, "_recognize_card", paid)
    monkeypatch.setattr(recognition, "_start_free_first", start)
    monkeypatch.setattr(free_first, "FREE_FIRST_EXTRA_WAIT_S", 0.05)
    monkeypatch.setattr(free_first.wait, "__defaults__", (0.05,))
    for name in ("schedule_scan_photo_keep", "schedule_capture_quality", "schedule_free_reader_shadow"):
        monkeypatch.setattr(recognition, name, lambda *a, **k: None)
    payload = SimpleNamespace(image_data_url="data:image/jpeg;base64,AA==", capture_quality=None)
    user = SimpleNamespace(user_id="u-1")
    out = asyncio.run(recognition.recognize_card(payload, SimpleNamespace(), user, None))
    first = sorted(out["candidates"], key=lambda c: c["rank"])[0]["id"]
    if free == "accepts":
        assert first == "c2" and out["free_reader"]["shown_first"]
    else:
        assert first == "c1" and "free_reader" not in out


def test_a_shown_first_answer_leaves_a_live_marker_on_the_scan(monkeypatch):
    """The founders' health card counts live answers from provider_evidence.free_reader_live."""
    from app import free_number_reader as fr
    assert free_first.live_marker({"shown_first": True, "by": "PICTURE", "candidate_id": "c2"}) == {
        "used": True, "branch": "number_picture", "candidate_id": "c2"}
    assert free_first.live_marker({"shown_first": False, "by": "NAME"}) is None
    writes = []

    class Connection:
        async def fetchval(self, sql, *args):
            return {"card_number": "P-040"}

        async def execute(self, sql, *args):
            writes.append((sql, args[0]))

    import contextlib

    @contextlib.asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()
    monkeypatch.setattr(fr, "user_connection", connect)
    monkeypatch.setattr(fr, "get_settings", lambda: SimpleNamespace())
    record = {"would_accept": True, "snapped_number": "P-040", "live": {"used": True, "branch": "number_name"}}
    asyncio.run(fr.run_shadow(None, "u", "r", owner_id="o", run_id="run", data=b"", record=record))
    assert writes[0][0] is fr.RECORD_SQL and "live" not in writes[0][1]
    assert writes[1][0] is fr.LIVE_SQL and '"branch": "number_name"' in writes[1][1]
    writes.clear()
    asyncio.run(fr.run_shadow(None, "u", "r", owner_id="o", run_id="run", data=b"",
                              record={"would_accept": False, "snapped_number": None}))
    assert [w[0] for w in writes] == [fr.RECORD_SQL]
