"""R7c live part 3 (12 Dec 2026): the silent R7c shadow, after a founder or test scan's answer is sent.

A small fake world (library, reader, database) drives r7c_shadow end to end: off by default; founders and test
accounts only; today's answer first (no reader call); the game by the read when it can, by every game's pictures when
it cannot, silent when the picture vote is uncertain; the reader's busy or failed calls recorded as silences; nothing
raised and no read text stored. The reader's own additions (the "card" cut, the "shadow" lane, several indexes and
the candidates' similarities in one nearest call) are checked on the reader itself."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from app import free_number_reader as fnr
from app import live_pre_read, r7c, r7c_shadow

ROOT = Path(__file__).resolve().parents[1]
KEY = "test-reader-key-that-is-long-enough-0123456789"
OP, PK = "ONE_PIECE_CARD_GAME", "POKEMON_TCG"
LIB = [  # id, game, number, name, url
    ("00000000-0000-0000-0000-000000000001", OP, "OP06-007", "Kyros", "https://img/op06-007.png"),
    ("00000000-0000-0000-0000-000000000002", OP, "OP06-012", "Nami", "https://img/op06-012.png"),
    ("00000000-0000-0000-0000-000000000003", OP, "OP06-045", "Roronoa Zoro", "https://img/op06-045.png"),
    ("00000000-0000-0000-0000-000000000004", PK, "136/187", "Pikachu", "https://img/136-187.png"),
    ("00000000-0000-0000-0000-000000000005", PK, "020/187", "Gengar", "https://img/020-187.png"),
]


def row(i):
    id_, game, number, name, url = LIB[i]
    return {"id": id_, "system_code": game, "provider": "lib", "provider_id": f"p{i}", "language": "en",
            "image_url": url, "card_number": number, "number": number, "name": name, "set_id": number.split("-")[0],
            "rarity": "R", "card_type": None}


class World:
    def __init__(self, *, stored=None, admin=True):
        self.stored, self.admin, self.writes, self.calls = stored, admin, [], []
        self.nearest = {OP: [{"url": LIB[i][4], "sim": s} for i, s in ((0, 0.81), (1, 0.70), (2, 0.69))],
                        PK: [{"url": LIB[i][4], "sim": s} for i, s in ((3, 0.60), (4, 0.59))]}
        self.reads = {"card@0.86@det2000": {"lines": ["KYROS", "OP06-007", "ONE PIECE"]},
                      "strip@0.86": {"lines": ["OP06-007"]}, "name@0.86": {"lines": ["Kyros"]}, "lower@0.86": {"lines": []}}
        self.reader_status = {"read": 200, "nearest": 200}
        self.busy_first = {"read": 0, "nearest": 0}     # this many busy replies before the real one
        self.slept = []

    # database
    async def fetch(self, sql, *args):
        if sql == r7c_shadow.PRINTINGS_SQL:
            return [row(i) for i in range(len(LIB)) if LIB[i][2] in args[0]]
        if sql == r7c_shadow.NAME_SEARCH_SQL:
            return [row(i) for i in range(len(LIB)) if any(p.strip("%").lower() in LIB[i][3].lower() for p in args[0])]
        if sql == r7c_shadow.NAME_KEYS_SQL:
            return [{"id": l[0], "system_code": l[1], "name": l[3]} for l in LIB]
        if sql == r7c_shadow.GAMES_SQL:
            return [{"system_code": OP}, {"system_code": PK}]
        if sql == r7c_shadow.ID_ROWS_SQL:
            return [row(i) for i in range(len(LIB)) if LIB[i][0] in args[0]]
        if sql == r7c_shadow.URL_ROWS_SQL:
            return [row(i) for i in range(len(LIB)) if LIB[i][4] in args[0]]
        if sql == fnr.CANDIDATES_SQL:
            return [{"card_number": l[2], "name": l[3]} for l in LIB if l[2].startswith(args[0].rstrip("%"))]
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        assert sql == r7c_shadow.STORED_SHADOW_SQL
        return json.dumps(self.stored) if self.stored is not None else None

    async def execute(self, sql, *args):
        assert sql == r7c_shadow.RECORD_SQL
        self.writes.append(json.loads(args[0]))

    # reader
    async def post(self, settings, path, body, timeout):
        self.calls.append((path, body))
        which = "read" if path == "/v1/read" else "nearest"
        if self.busy_first[which] > 0:
            self.busy_first[which] -= 1
            return 503, {"error": "BUSY_LIVE", "lane": "shadow"}
        if path == "/v1/read":
            if self.reader_status["read"] != 200:
                return self.reader_status["read"], {"error": "BUSY_LIVE" if self.reader_status["read"] == 503 else "X"}
            return 200, {"reads": {k: v for k, v in self.reads.items()
                                   if any(k.startswith(c["name"] + "@") for c in body["cuts"])}}
        if self.reader_status["nearest"] != 200:
            return self.reader_status["nearest"], {"error": "BUSY_LIVE"}
        sims = {u: 0.5 for u in body.get("sims_for") or []}
        if "indexes" in body:
            return 200, {"by_index": {g: {"status": 200, "nearest": self.nearest[g]} for g in body["indexes"]}}
        return 200, {"nearest": self.nearest[body["index"]], "sims": sims}


@pytest.fixture
def world(monkeypatch):
    w = World()

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield w
    monkeypatch.setattr(r7c_shadow, "user_connection", connection)
    monkeypatch.setattr(r7c_shadow, "reader_post", w.post)

    async def sleep(seconds):                       # no test waits for real
        w.slept.append(seconds)
    monkeypatch.setattr(r7c_shadow, "_sleep", sleep)
    monkeypatch.setattr(r7c_shadow, "_waiting", {"n": 0})

    async def allowed(conn, settings=None):
        return w.admin
    monkeypatch.setattr(live_pre_read, "pre_read_allowed", allowed)

    async def prefixes(conn):
        return {"OP06": [3]}
    monkeypatch.setattr(fnr, "_prefixes", prefixes)
    monkeypatch.setattr(r7c_shadow, "_names", {"at": 0.0, "keys": None})
    monkeypatch.setattr(r7c_shadow, "get_settings", lambda: SimpleNamespace(
        r7c_shadow_enabled=True, ocr_shadow_enabled=True, ocr_reader_url="http://reader", ocr_reader_secret=KEY))
    return w


def go(w, record):
    asyncio.run(r7c_shadow.run(None, "user", "req", owner_id="owner", run_id="run", data=b"photo", record=record))
    return w.writes


SILENT_LIVE = {"would_accept": False, "snapped_number": "OP06-007", "_texts": {"strip": "OP06-007", "name": "Kyros"}}


def test_off_by_default_and_nothing_is_scheduled(monkeypatch):
    import dataclasses
    from app.settings import Settings
    assert {f.name: f.default for f in dataclasses.fields(Settings)}["r7c_shadow_enabled"] is False
    assert 'r7c_shadow_enabled=_failsafe_boolean("TCG_R7C_SHADOW", False)' in (ROOT / "backend/app/settings.py").read_text()
    monkeypatch.setattr(r7c_shadow, "get_settings", lambda: SimpleNamespace(
        r7c_shadow_enabled=False, ocr_shadow_enabled=True, ocr_reader_url="http://reader", ocr_reader_secret=KEY))
    tasks = SimpleNamespace(added=[], add_task=lambda *a, **k: tasks.added.append(a))
    kept = {"run_id": "r", "owner_id": "o", "image": SimpleNamespace(data=b"x")}
    r7c_shadow.schedule(tasks, None, None, kept)
    assert tasks.added == []


def test_it_runs_after_the_answer_and_after_the_free_readers_shadow():
    source = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    free, mine, ret = (source.index("schedule_free_reader_shadow(background_tasks, request, user, kept)\n"),
                       source.index("schedule_r7c_shadow(background_tasks, request, user, kept)"),
                       source.index("    return result", source.index("schedule_r7c_shadow(")))
    assert free < mine < ret
    reader = (ROOT / "backend/app/free_number_reader.py").read_text(encoding="utf-8")
    assert 'record.pop("_texts", None)' in reader, "the whole read is never stored by the free reader's shadow"


def test_a_seller_account_gets_nothing(world):
    world.admin = False
    assert go(world, SILENT_LIVE) == [] and world.calls == []


def test_every_account_is_shadowed_only_with_its_own_switch(world, monkeypatch):
    """20 Dec 2026 (owner): TCG_R7C_SHADOW_ALL_ACCOUNTS widens this shadow only, and says whose scan it was."""
    import dataclasses
    from app.settings import Settings
    assert {f.name: f.default for f in dataclasses.fields(Settings)}["r7c_shadow_all_accounts"] is False
    source = (ROOT / "backend/app/settings.py").read_text()
    assert 'r7c_shadow_all_accounts=_failsafe_boolean("TCG_R7C_SHADOW_ALL_ACCOUNTS", False)' in source
    today = {"would_accept": True, "snapped_number": "OP06-007", "accepted_by": "NAME",
             "name_text": "Kyros", "strip_text": "OP06-007"}
    out, = go(world, today)
    assert out["account"] == "listed", "a founder or test account, switch off"
    world.admin, world.writes = False, []
    assert go(world, today) == [], "another seller, switch off: nothing"
    monkeypatch.setattr(r7c_shadow, "get_settings", lambda: SimpleNamespace(
        r7c_shadow_enabled=True, r7c_shadow_all_accounts=True, ocr_shadow_enabled=True,
        ocr_reader_url="http://reader", ocr_reader_secret=KEY))
    out, = go(world, today)
    assert out["account"] == "seller" and out["by"] == "today"
    world.admin, world.writes = True, []
    out, = go(world, today)
    assert out["account"] == "listed", "a founder is still a founder with the switch on"
    # Only this shadow reads the switch: the founder/test rule itself is unchanged.
    assert "r7c_shadow_all_accounts" not in (ROOT / "backend/app/live_pre_read.py").read_text()
    users = [f.name for f in (ROOT / "backend/app").glob("*.py") if "r7c_shadow_all_accounts" in f.read_text()]
    assert sorted(users) == ["r7c_shadow.py", "settings.py"]


def test_todays_answer_stands_and_nothing_else_runs(world):
    out, = go(world, {"would_accept": True, "snapped_number": "OP06-007", "accepted_by": "NAME",
                      "name_text": "Kyros", "strip_text": "OP06-007"})
    assert out["by"] == "today" and out["answer"] == {"number": "OP06-007", "name": "Kyros"}
    assert out["confirmed_by"] == "today:NAME" and world.calls == []


def test_r7c_fills_a_silence_with_the_game_from_the_number(world):
    out, = go(world, SILENT_LIVE)
    assert out["by"] == "r7c" and out["number"] == "OP06-007" and out["answer"]["name"] == "Kyros"
    assert out["game"] == OP and out["game_by"] == "number" and out["confirmed_by"] == "number"
    (read_path, read), (near_path, near) = world.calls
    assert read["lane"] == "shadow" and read["cuts"] == [{"name": "card", "fill": 0.86, "det": 2000}], \
        "the live record's whole texts are used: only the card is read"
    assert near_path == "/v1/features/nearest" and near["index"] == OP and near["k"] == 200
    assert "https://img/op06-007.png" in near["sims_for"]
    assert not set(out) & {"text", "all_text", "strip_text", "name_text", "whole_text", "read"}, "no read text is stored"
    assert "Kyros |" not in json.dumps(out) and "ONE PIECE" not in json.dumps(out)
    assert set(out) >= {"answer", "number", "confirmed_by", "ms"}


def test_without_a_live_record_it_reads_the_cuts_and_takes_today_from_the_stored_shadow(world):
    world.stored = {"would_accept": False, "snapped_number": None}
    out, = go(world, None)
    assert out["by"] == "r7c" and out["today_known"] is True
    assert [c["name"] for c in world.calls[0][1]["cuts"]] == ["strip", "name", "lower", "card"]


def test_with_no_read_game_the_pictures_vote_and_an_uncertain_vote_is_silent(world):
    world.reads = {"card@0.86@det2000": {"lines": ["HP 60", "Basic"]}}
    record = {"would_accept": False, "_texts": {"strip": "", "name": ""}}
    out, = go(world, record)
    assert out["game_by"] == "picture" and out["game"] == OP
    assert world.calls[1][1]["indexes"] == [OP, PK]
    world.writes.clear(), world.calls.clear()
    world.nearest[PK] = [{"url": LIB[3][4], "sim": 0.80}, {"url": LIB[4][4], "sim": 0.69}]   # margin under 0.05
    out, = go(world, record)
    assert out["by"] is None and out["reason"] == "GAME_UNCERTAIN"
    assert [p for p, _ in world.calls] == ["/v1/read", "/v1/features/nearest"], "no search in an uncertain game"


@pytest.mark.parametrize("which,status,reason", [("read", 503, "READER_BUSY"), ("read", 0, "READ_X"),
                                                 ("nearest", 503, "READER_BUSY")])
def test_a_busy_or_failed_reader_is_a_recorded_silence(world, which, status, reason):
    world.reader_status[which] = status
    out, = go(world, SILENT_LIVE)
    assert out["by"] is None and out["reason"] == reason and out["error"] is None


# --- 20 Dec 2026: a busy reader is tried again (35 of the owner's 65 test shadows were READER_BUSY) -------------------


def test_a_busy_reader_is_tried_again_until_it_answers(world):
    world.busy_first["read"] = 2
    out, = go(world, SILENT_LIVE)
    assert out["by"] == "r7c" and out["number"] == "OP06-007" and out["reason"] is None
    assert out["busy"] == {"retries": 2, "waited_s": 0.8}
    assert world.slept == list(r7c_shadow.BUSY_DELAYS_S[:2])
    assert [path for path, _ in world.calls].count("/v1/read") == 3
    assert r7c_shadow._waiting["n"] == 0


def test_a_busy_picture_step_is_tried_again_without_reading_the_photo_again(world):
    world.busy_first["nearest"] = 3
    out, = go(world, SILENT_LIVE)
    assert out["by"] == "r7c" and out["busy"]["retries"] == 3
    paths = [path for path, _ in world.calls]
    assert paths.count("/v1/read") == 1 and paths.count("/v1/features/nearest") == 4


def test_the_wait_is_one_budget_for_the_whole_shadow_and_then_it_is_busy_as_before(world):
    world.reader_status["read"] = 503
    out, = go(world, SILENT_LIVE)
    assert out["by"] is None and out["reason"] == "READER_BUSY" and out["error"] is None
    assert out["busy"]["gave_up"] == "TIME"
    assert 0 < sum(world.slept) <= r7c_shadow.BUSY_BUDGET_S and out["busy"]["waited_s"] == round(sum(world.slept), 2)
    assert out["busy"]["retries"] == len(world.slept) < 30
    assert r7c_shadow._waiting["n"] == 0


def test_the_budget_is_shared_by_the_read_and_the_picture_step(world, monkeypatch):
    monkeypatch.setattr(r7c_shadow, "BUSY_BUDGET_S", 1.0)       # room for 0.3 + 0.5 only
    world.busy_first.update(read=2, nearest=5)
    out, = go(world, SILENT_LIVE)
    assert out["reason"] == "READER_BUSY" and out["busy"] == {"retries": 2, "waited_s": 0.8, "gave_up": "TIME"}


def test_past_the_waiting_limit_a_shadow_does_not_wait(world, monkeypatch):
    monkeypatch.setattr(r7c_shadow, "_waiting", {"n": r7c_shadow.MAX_WAITING})
    world.busy_first["read"] = 1
    out, = go(world, SILENT_LIVE)
    assert out["reason"] == "READER_BUSY" and out["busy"] == {"gave_up": "QUEUE_FULL"}
    assert world.slept == [] and len(world.calls) == 1
    assert r7c_shadow._waiting["n"] == r7c_shadow.MAX_WAITING


@pytest.mark.parametrize("status", [0, 500, 401])
def test_only_a_busy_reply_is_tried_again(world, status):
    world.reader_status["read"] = status
    out, = go(world, SILENT_LIVE)
    assert out["reason"] == "READ_X" and "busy" not in out and world.slept == [] and len(world.calls) == 1


def test_a_shadow_that_never_met_a_busy_reader_stores_no_busy_note(world):
    out, = go(world, SILENT_LIVE)
    assert out["by"] == "r7c" and "busy" not in out and world.slept == []


def test_the_waiting_count_is_given_back_when_a_try_fails_outright(world, monkeypatch):
    world.busy_first["read"] = 1
    real = world.post

    async def post(settings, path, body, timeout):
        if len(world.calls) >= 1:
            raise RuntimeError("reader gone")
        return await real(settings, path, body, timeout)
    monkeypatch.setattr(r7c_shadow, "reader_post", post)
    out, = go(world, SILENT_LIVE)
    assert out["error"] == "RuntimeError" and r7c_shadow._waiting["n"] == 0


def test_the_waiting_is_after_the_answer_and_last_in_line():
    """The wait must never hold anything a scan needs: the shadow is the last background task of the scan."""
    import inspect
    from app import recognition
    source = inspect.getsource(recognition)
    tail = source[source.index("schedule_r7c_shadow(background_tasks"):]
    assert tail.split("\n")[1].strip() == "return result"


def test_it_never_raises(world, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(world, "fetch", boom)
    out, = go(world, SILENT_LIVE)
    assert out["error"] == "RuntimeError" and out["by"] is None

    async def no_write(*a, **k):
        raise RuntimeError("write failed")
    monkeypatch.setattr(world, "execute", no_write)
    go(world, SILENT_LIVE)          # logged, not raised


def test_the_shadows_decision_is_r7cs_on_the_same_inputs(world):
    """The plumbing adds nothing: the stored answer is r7c.answer on the candidates the world gives."""
    out, = go(world, SILENT_LIVE)
    text = "Kyros | OP06-007 | KYROS | OP06-007 | ONE PIECE"
    url_rows = {LIB[i][4]: r7c_shadow.library_row(row(i)) for i in range(3)}
    text_cands = [{**row(0), "source": "text_number"}, {**row(0), "source": "text_name"}]
    union = [row(0)] + [r7c_shadow.library_row(row(0))]
    cands = r7c.candidates(world.nearest[OP], url_rows, text_cands, lambda u: 0.5, r7c.live_agreement(text), None, union)
    direct = r7c.answer(None, cands, text)["card"]
    assert (out["answer"]["number"], out["answer"]["image_url"]) == (direct["number"], direct["image_url"])


def test_every_statement_only_reads_except_the_one_record():
    for sql in r7c_shadow.READS:
        assert sql.strip().lower().startswith("select")
    assert "jsonb_build_object('r7c_shadow'" in r7c_shadow.RECORD_SQL
    assert "where id=$2 and owner_id=$3" in r7c_shadow.RECORD_SQL


# --- The reader's additions ---------------------------------------------------------------------------------------

READER = ROOT / "tools" / "ocr_reader"
sys.path.insert(0, str(READER))
spec = importlib.util.spec_from_file_location("ocr_reader_service_r7c", READER / "ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
import nearest  # noqa: E402


def photo(w=300, h=420):
    image = Image.new("RGB", (w, h), (10, 20, 30))
    image.paste((200, 0, 0), (100, 100, 200, 300))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return image, base64.b64encode(buffer.getvalue()).decode()


def test_the_card_cut_is_the_benchs_guide_crop_and_takes_the_large_detector():
    image, _ = photo()
    width, height = image.size
    card_w = width * 0.86
    card_h = min(height, card_w * 88 / 63)
    left, top = (width - card_w) / 2, (height - card_h) / 2
    bench = image.crop((round(left), round(top), round(left + card_w), round(top + card_h)))
    assert np.array_equal(np.asarray(service.cut(image, "card", 0.86)), np.asarray(bench))
    assert service.parse_extras([{"name": "card", "fill": 0.86, "det": 2000}]) == [{"band": None, "det": 2000}]
    assert service.read_key("card", 0.86, None, 2000) == "card@0.86@det2000"
    assert service.lane_of({"lane": "shadow"}) == "shadow" and "shadow" not in service.LIVE_LANES


def test_the_shadow_lane_stands_aside_for_any_live_read():
    source = (READER / "ocr_reader_service.py").read_text(encoding="utf-8")
    assert 'if lane_of(body) == "shadow" and live_busy(lanes):' in source


def test_one_nearest_call_searches_several_games_and_gives_the_candidates_similarities():
    def unit(i):
        v = np.zeros(384, np.float32)
        v[i] = 1.0
        return v
    stored = {f"https://lib/{i}.png": unit(i) for i in range(6)}
    g = nearest.Galleries(lambda url: stored.get(url))
    g.start("A", list(stored)[:3], run_in_thread=False)
    g.start("B", list(stored)[3:], run_in_thread=False)
    _, image_b64 = photo()
    status, out = service.handle_nearest({"indexes": ["A", "B", "C"], "k": 2, "image_b64": image_b64,
                                          "sims_for": ["https://lib/4.png", "https://lib/none.png"]},
                                         KEY, KEY, g, embed_fn=lambda card: unit(4))
    assert status == 200 and out["by_index"]["B"]["nearest"][0]["url"] == "https://lib/4.png"
    assert out["by_index"]["C"]["status"] == 404
    assert out["sims"] == {"https://lib/4.png": 1.0, "https://lib/none.png": None}
    status, out = service.handle_nearest({"index": "A", "k": 2, "image_b64": image_b64}, KEY, KEY, g,
                                         embed_fn=lambda card: unit(0))
    assert status == 200 and "sims" not in out and out["nearest"][0]["url"] == "https://lib/0.png"
    assert service.handle_nearest({"indexes": "A", "image_b64": image_b64}, KEY, KEY, g,
                                  embed_fn=lambda card: unit(0))[1]["error"] == "BAD_INDEXES"
    assert service.handle_nearest({"index": "A", "sims_for": ["x"] * 401, "image_b64": image_b64}, KEY, KEY, g,
                                  embed_fn=lambda card: unit(0))[1]["error"] == "BAD_SIMS_FOR"
