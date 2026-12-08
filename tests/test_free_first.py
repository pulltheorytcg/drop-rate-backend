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
def test_the_paid_answer_shows_as_soon_as_it_arrives_when_the_free_reader_is_slow_or_down(monkeypatch, free):
    """Reader down or not ready: the paid answer goes out unchanged, with no error."""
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


VARIANT_ON = SimpleNamespace(ocr_free_first_variant_picture=True, ocr_picture_margin_bps=800, ocr_picture_floor_bps=5000,
                             ocr_reader_url="http://reader.internal", ocr_reader_secret="k" * 40)


def test_variant_branch_reads_every_way_and_lets_the_picture_decide(monkeypatch):
    """#1444's replay: held-out +2, 0 wrong at the production pair (distinct + ORB, 0.08 / 0.50)."""
    from app import free_number_reader as fr
    import contextlib
    # Phone test 7 Dec 2026: the main read never carries the variant cuts; they are a second, late read.
    body = fr.read_request_body(b"jpg", variants=True)
    assert [c["name"] for c in body["cuts"]] == list(fr.VARIANT_CUTS) and body["lane"] == "scan"
    assert [c["name"] for c in fr.read_request_body(b"jpg")["cuts"]] == ["strip", "name", "lower"]
    F = fr.STRIP_FILL
    reply = {"reads": {f"strip@{F}": {"lines": ["OPC9-118EE"]}}}
    late_reads = []

    async def late(data, settings, variants=False):
        late_reads.append(variants)
        return {"reads": {f"strip_eq@{F}": {"lines": ["OP08-118"]}, f"strip_big@{F}": {"lines": ["OP08-183"]}}}
    monkeypatch.setattr(fr, "_read", late)
    refs = {"OP08-118": [{"card_number": "OP08-118", "name": "Silvers Rayleigh", "provider_id": "r1", "image_url": "https://x/r1"}],
            "OP08-183": [{"card_number": "OP08-183", "name": "Somebody", "provider_id": "s1", "image_url": "https://x/s1"}]}

    class Connection:
        async def fetch(self, sql, forms):
            if sql is fr.REFS_SQL:
                return refs.get(forms[0], [])
            return []

    @contextlib.asynccontextmanager
    async def connect():
        yield Connection()

    async def candidates(connection, reads):
        return {"OP08-118": {"Silvers Rayleigh"}, "OP08-183": {"Somebody"}}

    async def pick(data, urls, settings):
        assert urls == ["https://x/r1", "https://x/s1"]
        return {"scores": [{"index": 0, "whole": 0.9, "art": 0.9, "orb": 40}, {"index": 1, "whole": 0.6, "art": 0.6, "orb": 3}]}
    monkeypatch.setattr(fr, "_candidates", candidates)
    monkeypatch.setattr(fr, "_pick", pick)
    prefixes = {"OP08": [3]}
    silent = {"would_accept": False, "silence_cause": "NOT_VALID_NUMBER", "snapped_number": None}
    out = asyncio.run(fr.add_variant_picture(dict(silent), reply, b"jpg", connect, VARIANT_ON, prefixes))
    assert out["would_accept"] and out["accepted_by"] == "VARIANT_PICTURE" and out["snapped_number"] == "OP08-118"
    assert out["variant_numbers"] == 2 and late_reads == [True]                    # one late read, variants only
    off = SimpleNamespace(**{**vars(VARIANT_ON), "ocr_free_first_variant_picture": False})
    assert asyncio.run(fr.add_variant_picture(dict(silent), reply, b"jpg", connect, off, prefixes)) == silent
    answered = {**silent, "would_accept": True, "accepted_by": "NAME"}
    assert asyncio.run(fr.add_variant_picture(dict(answered), reply, b"jpg", connect, VARIANT_ON, prefixes)) == answered
    assert late_reads == [True]                                                     # off or answered: no late read
    shown = free_first.apply({"run": {"id": "r"}, "candidates": [cand(1, "OP08-118", "Silvers Rayleigh", "r1")]}, out,
                             SimpleNamespace(**vars(OFF), ocr_free_first_variant_picture=True))
    assert shown["free_reader"]["shown_first"] and free_first.live_marker(shown["free_reader"])["branch"] == "variant_picture"


def _scan_with(monkeypatch, *, free_read, founder_delay=0.0, paid_s=0.2):
    """recognize_card with the real _start_free_first and free_first.wait; the paid read and the free read
    faked. Returns (seconds the answer took, when the paid read started, what the shadow was given)."""
    from app import free_number_reader as fr
    marks: dict = {}

    async def paid(*args, **kwargs):
        marks["paid_started"] = asyncio.get_running_loop().time() - marks["began"]
        await asyncio.sleep(paid_s)
        return {"run": {"id": "run-1", "top_catalogue_id": "cat1"}, "candidates": [dict(c) for c in PAID["candidates"]]}

    async def founder(*args, **kwargs):
        await asyncio.sleep(founder_delay)
        return True

    settings = SimpleNamespace(**vars(ON), recognition_reference_downloads_per_scan=24)
    monkeypatch.setattr(recognition, "get_settings", lambda: settings)
    monkeypatch.setattr(recognition, "scan_capacity", lambda s: {"per_user_max_in_flight": 2})
    monkeypatch.setattr(recognition, "_recognize_card", paid)
    monkeypatch.setattr(recognition, "_founder_scanner", founder)
    monkeypatch.setattr(free_first, "wanted", lambda s: True)
    monkeypatch.setattr(fr, "free_read", free_read)
    shadow: dict = {}
    for name in ("schedule_scan_photo_keep", "schedule_capture_quality"):
        monkeypatch.setattr(recognition, name, lambda *a, **k: None)
    monkeypatch.setattr(recognition, "schedule_free_reader_shadow",
                        lambda bg, request, user, kept: shadow.update(kept))
    payload = SimpleNamespace(image_data_url="data:image/jpeg;base64,AA==", capture_quality=None)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="req-1"))

    async def run():
        marks["began"] = asyncio.get_running_loop().time()
        out = await recognition.recognize_card(payload, request, SimpleNamespace(user_id="u-1"), None)
        return out, asyncio.get_running_loop().time() - marks["began"]
    out, took = asyncio.run(run())
    return out, took, marks["paid_started"], shadow


def test_rule_4_a_hung_reader_adds_nothing_to_the_paid_answer(monkeypatch):
    """What the seller sees, rule 4 (Fable, 7 Dec 2026): the free reader may only make a scan faster, never
    slower. A reader that never answers adds 0 s, and the shadow records it instead of reading again."""
    async def hung(*args, progress=None, **kwargs):
        await asyncio.sleep(3600)
    out, took, paid_started, shadow = _scan_with(monkeypatch, free_read=hung, paid_s=0.2)
    assert free_first.FREE_FIRST_EXTRA_WAIT_S == 0.0                   # the real setting: no extra wait
    assert took < 0.2 + 0.15, f"a hung reader added {took - 0.2:.2f} s"
    assert sorted(out["candidates"], key=lambda c: c["rank"])[0]["id"] == "c1" and "free_reader" not in out
    failed = shadow["free_record"]
    assert failed["from_live_failure"] and failed["silence_cause"] == "READER_LATE" and failed["error"] == "NOT_READY"


def test_rule_1_the_paid_read_starts_at_once_even_when_the_account_check_is_slow(monkeypatch):
    async def hung(*args, progress=None, **kwargs):
        await asyncio.sleep(3600)
    _out, took, paid_started, _shadow = _scan_with(monkeypatch, free_read=hung, founder_delay=0.5, paid_s=0.2)
    assert paid_started < 0.05 and took < 0.35


ACCEPTED = {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "P-040",
            "picture_pick": {"provider_id": "P-040", "name": "Kaido"}}


def test_rule_2_an_accepted_free_answer_ready_before_the_paid_one_is_shown_first(monkeypatch):
    async def quick(*args, progress=None, **kwargs):
        progress["reader_replied"] = True
        await asyncio.sleep(0.05)                      # ready at 0.05 s; the paid answer comes at 0.2 s
        return dict(ACCEPTED)
    out, took, _paid, shadow = _scan_with(monkeypatch, free_read=quick, paid_s=0.2)
    assert out["free_reader"]["shown_first"] and sorted(out["candidates"], key=lambda c: c["rank"])[0]["id"] == "c2"
    assert took < 0.35 and shadow["free_record"]["would_accept"] is True


def test_rule_3_a_free_answer_still_coming_when_the_paid_one_arrives_is_not_waited_for(monkeypatch):
    async def replied_late(*args, progress=None, **kwargs):
        progress["reader_replied"] = True
        await asyncio.sleep(0.4)                       # the picture step ends after the paid answer at 0.2 s
        return dict(ACCEPTED)
    out, took, _paid, shadow = _scan_with(monkeypatch, free_read=replied_late, paid_s=0.2)
    assert "free_reader" not in out and sorted(out["candidates"], key=lambda c: c["rank"])[0]["id"] == "c1"
    assert took < 0.35, f"waited {took - 0.2:.2f} s for the free answer"
    assert shadow["free_record"]["silence_cause"] == "READER_LATE" and shadow["free_record"]["error"] == "LATE"


def test_rule_2_an_answer_no_live_branch_accepted_is_never_shown_first(monkeypatch):
    async def silent(*args, progress=None, **kwargs):
        progress["reader_replied"] = True
        return {"would_accept": False, "silence_cause": "UNREADABLE"}
    out, took, _paid, _shadow = _scan_with(monkeypatch, free_read=silent, paid_s=0.2)
    assert out["free_reader"]["shown_first"] is False and out["free_reader"]["reason"] == "NOT_ACCEPTED"
    assert sorted(out["candidates"], key=lambda c: c["rank"])[0]["id"] == "c1"


def test_a_failed_live_read_is_recorded_by_the_shadow_without_a_second_read(monkeypatch):
    async def down(*args, progress=None, **kwargs):
        raise RuntimeError("READER_HTTP_503")
    _out, took, _paid, shadow = _scan_with(monkeypatch, free_read=down, paid_s=0.2)
    assert took < 0.35 and shadow["free_record"]["error"] == "READER_HTTP_503"
    from app import free_number_reader as fr
    import contextlib
    writes, reads = [], []

    class Connection:
        async def execute(self, sql, *args):
            writes.append((sql, args[0]))

    @contextlib.asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def no_read(*args, **kwargs):
        reads.append(1)
        return {}
    monkeypatch.setattr(fr, "user_connection", connect)
    monkeypatch.setattr(fr, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(fr, "free_read", no_read)
    asyncio.run(fr.run_shadow(None, "u", "r", owner_id="o", run_id="run", data=b"x", record=dict(shadow["free_record"])))
    assert reads == [] and writes[0][0] is fr.RECORD_SQL
    assert '"silence_cause": "READER_ERROR"' in writes[0][1] and "from_live_failure" not in writes[0][1]


def _ranked(out):
    return [(c["id"], c["rank"]) for c in out["candidates"]]


def test_the_chosen_card_is_first_with_ranks_one_to_n_never_zero():
    """8 Dec 2026 (Sunny's recording): the chosen card got rank min-1 = 0 and the phone sorted it LAST."""
    record = {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "P-040",
              "picture_pick": {"provider_id": "P-040_p1", "name": "Kaido"}}
    out = free_first.apply(PAID, record, ON)                              # chosen card at rank 3
    assert _ranked(out) == [("c3", 1), ("c1", 2), ("c2", 3), ("c4", 4)] and out["candidates"][0]["free_first"] is True
    assert all(c["rank"] >= 1 for c in out["candidates"])
    assert [c["rank"] for c in PAID["candidates"]] == [1, 2, 3, 4]       # the paid answer object untouched
    first = {**PAID, "candidates": [cand(1, "P-040", "Kaido", "P-040_p1"), cand(2, "ST04-003", "Kaido"),
                                    cand(3, "OP01-120", "Shanks")]}
    out = free_first.apply(first, record, ON)                             # chosen card already at rank 1
    assert _ranked(out) == [("c1", 1), ("c2", 2), ("c3", 3)] and out["candidates"][0]["free_first"] is True


def test_ranks_are_renumbered_in_their_existing_order_even_with_gaps_or_missing():
    record = {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "P-040",
              "picture_pick": {"provider_id": "P-040_p1", "name": "Kaido"}}
    gappy = {**PAID, "candidates": [cand(1, "ST04-003", "Kaido", rank=5), cand(2, "OP01-120", "Shanks", rank=2),
                                    cand(3, "P-040", "Kaido", "P-040_p1", rank=9), {**cand(4, "OP01-001", "Zoro"), "rank": None}]}
    assert _ranked(free_first.apply(gappy, record, ON)) == [("c3", 1), ("c2", 2), ("c1", 3), ("c4", 4)]
