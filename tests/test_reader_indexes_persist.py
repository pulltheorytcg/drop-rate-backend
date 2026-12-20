"""R7c live, part 1 (12 Dec 2026): the reader's nearest-picture indexes survive a restart.

Reader: a batch of games is queued and built one after another; with "persist" each game's list is saved and a new
reader process (restore) rebuilds it; a game READY for the same pictures is kept; limits refuse the whole request and
save nothing; time standing aside for live reads is reported. Backend: the founder route is off by default, sends the
bench's picture list for every game with persist, and the status marks READY / STALE / MISSING per game."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / "tools" / "ocr_reader"
sys.path.insert(0, str(READER))
spec = importlib.util.spec_from_file_location("ocr_reader_service_persist", READER / "ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
import feature_cache  # noqa: E402
import nearest  # noqa: E402

from app import reader_indexes as ri  # noqa: E402
from app.access_control import require_platform_admin_request  # noqa: E402

KEY = "test-reader-key-that-is-long-enough-0123456789"


def unit(i, n=384):
    v = np.zeros(n, np.float32)
    v[i % n] = 1.0
    return v


STORED = {f"https://lib/{g}/{i}.png": unit(i) for g in ("A", "B") for i in range(20)}
A = [u for u in STORED if "/A/" in u]
B = [u for u in STORED if "/B/" in u]


def galleries(tmp_path, **kw):
    return nearest.Galleries(lambda url: STORED.get(url), save_dir=tmp_path / "saved", **kw)


def test_a_batch_is_built_in_turn_saved_and_rebuilt_by_a_new_process(tmp_path):
    g = galleries(tmp_path)
    status, out = g.start_many([("POKEMON_TCG", A), ("ONE_PIECE_CARD_GAME", B + ["https://lib/missing.png"])],
                               persist=True, run_in_thread=False)
    assert status == 202 and out["queued"] == ["POKEMON_TCG", "ONE_PIECE_CARD_GAME"] and out["persisted"] is True
    st = g.status()
    assert st["POKEMON_TCG"]["state"] == "READY" and st["POKEMON_TCG"]["rows"] == 20
    assert st["ONE_PIECE_CARD_GAME"]["missing"] == 1 and st["ONE_PIECE_CARD_GAME"]["persisted"] is True
    saved = sorted(p.name for p in (tmp_path / "saved").iterdir())
    assert saved == ["ONE_PIECE_CARD_GAME.urls.json", "POKEMON_TCG.urls.json"], "temporary files are renamed away"
    # A restart: a new process, nothing in memory, the saved lists rebuilt.
    again = galleries(tmp_path)
    assert again.status() == {}
    status, out = again.restore(run_in_thread=False)
    assert status == 202 and sorted(out["queued"]) == ["ONE_PIECE_CARD_GAME", "POKEMON_TCG"]
    st = again.status()
    assert st["POKEMON_TCG"]["state"] == "READY" and st["POKEMON_TCG"]["restored"] is True
    assert st["POKEMON_TCG"]["digest"] == g.status()["POKEMON_TCG"]["digest"]
    near = again.nearest("POKEMON_TCG", unit(7), 1)[1]["nearest"][0]["url"]
    assert near == "https://lib/A/7.png"


def test_nothing_is_saved_unless_asked_and_a_reader_with_nothing_saved_starts_as_before(tmp_path):
    g = galleries(tmp_path)
    assert g.start_many([("POKEMON_TCG", A)], run_in_thread=False)[1]["persisted"] is False
    g.start("ONE_PIECE_CARD_GAME", B, run_in_thread=False)          # the bench's single build: never saved
    assert not (tmp_path / "saved").exists()
    assert galleries(tmp_path).restore(run_in_thread=False) == (200, {"restored": []})
    no_dir = nearest.Galleries(lambda url: STORED.get(url))
    assert no_dir.start_many([("POKEMON_TCG", A)], persist=True, run_in_thread=False)[1]["persisted"] is False


def test_a_game_ready_for_the_same_pictures_is_kept_and_a_changed_list_is_rebuilt(tmp_path):
    g = galleries(tmp_path)
    g.start_many([("POKEMON_TCG", A)], run_in_thread=False)
    matrix = g.indexes["POKEMON_TCG"].matrix
    status, out = g.start_many([("POKEMON_TCG", list(reversed(A))), ("ONE_PIECE_CARD_GAME", B)], run_in_thread=False)
    assert out["kept"] == ["POKEMON_TCG"] and out["queued"] == ["ONE_PIECE_CARD_GAME"]
    assert g.indexes["POKEMON_TCG"].matrix is matrix, "same pictures (any order): no rebuild"
    status, out = g.start_many([("POKEMON_TCG", A[:10])], run_in_thread=False)
    assert out["queued"] == ["POKEMON_TCG"] and g.status()["POKEMON_TCG"]["rows"] == 10


def test_limits_refuse_the_whole_request_and_save_nothing(tmp_path, monkeypatch):
    g = galleries(tmp_path)
    monkeypatch.setattr(nearest, "MAX_ROWS", 30)
    assert g.start_many([("POKEMON_TCG", A), ("ONE_PIECE_CARD_GAME", B)], persist=True,
                        run_in_thread=False)[1]["error"] == "TOO_MANY_ROWS"
    assert g.start_many([("POKEMON_TCG", A), ("bad name", B)], persist=True, run_in_thread=False)[1]["error"] == "BAD_NAME"
    assert g.start_many([("POKEMON_TCG", ["http://insecure"])], run_in_thread=False)[1]["error"] == "BAD_URLS"
    monkeypatch.setattr(nearest, "MAX_INDEXES", 1)
    assert g.start_many([("POKEMON_TCG", A[:5]), ("ONE_PIECE_CARD_GAME", B[:5])],
                        run_in_thread=False)[1]["error"] == "TOO_MANY_INDEXES"
    assert g.status() == {} and not (tmp_path / "saved").exists()


def test_a_damaged_or_foreign_saved_file_is_skipped(tmp_path):
    g = galleries(tmp_path)
    g.start_many([("POKEMON_TCG", A)], persist=True, run_in_thread=False)
    (tmp_path / "saved" / "BROKEN.urls.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "saved" / "OTHER.urls.json").write_text(json.dumps({"name": "POKEMON_TCG", "urls": B}), encoding="utf-8")
    assert [name for name, _ in galleries(tmp_path).saved()] == ["POKEMON_TCG"]


def test_a_second_batch_while_one_builds_is_refused_and_pauses_are_reported(tmp_path):
    busy = {"on": True}
    g = galleries(tmp_path, busy=lambda: busy["on"])
    assert g.start_many([("POKEMON_TCG", A), ("ONE_PIECE_CARD_GAME", B)])[0] == 202
    time.sleep(0.2)
    st = g.status()
    assert st["POKEMON_TCG"]["state"] == "BUILDING" and st["ONE_PIECE_CARD_GAME"]["state"] == "QUEUED"
    assert g.start_many([("POKEMON_TCG", A)])[1]["error"] == "BUSY"
    assert g.nearest("ONE_PIECE_CARD_GAME", unit(1), 1)[1]["error"] == "INDEX_NOT_READY"
    busy["on"] = False
    g.thread.join(timeout=5)
    st = g.status()
    assert st["POKEMON_TCG"]["state"] == st["ONE_PIECE_CARD_GAME"]["state"] == "READY"
    assert st["POKEMON_TCG"]["paused_s"] >= 0.1


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("OCR_READER_SECRET", KEY)
    monkeypatch.setenv("OCR_FEATURE_DIR", str(tmp_path))
    monkeypatch.setattr(service, "engine", lambda: object())
    monkeypatch.setattr(feature_cache, "store", lambda: object())
    monkeypatch.setattr(nearest, "store_loader", lambda store: (lambda url: STORED.get(url)))
    with TestClient(service.build_app()) as client:
        yield client


def _wait_ready(client, names):
    for _ in range(200):
        states = client.get("/v1/features/index", headers={"X-OCR-Reader-Key": KEY}).json()["indexes"]
        if all((states.get(n) or {}).get("state") == "READY" for n in names):
            return states
        time.sleep(0.02)
    raise AssertionError(states)


def test_the_batch_route_needs_the_key_checks_its_body_and_persists(app, tmp_path):
    body = {"indexes": [{"name": "POKEMON_TCG", "urls": A}, {"name": "ONE_PIECE_CARD_GAME", "urls": B}], "persist": True}
    assert app.post("/v1/features/indexes", json=body).status_code == 401
    assert app.post("/v1/features/indexes", headers={"X-OCR-Reader-Key": KEY}, json={"indexes": []}).status_code == 400
    assert app.post("/v1/features/indexes", headers={"X-OCR-Reader-Key": KEY},
                    json={"indexes": [{"name": "X", "urls": "nope"}]}).status_code == 400
    response = app.post("/v1/features/indexes", headers={"X-OCR-Reader-Key": KEY}, json=body)
    assert response.status_code == 202 and response.json()["persisted"] is True
    _wait_ready(app, ["POKEMON_TCG", "ONE_PIECE_CARD_GAME"])
    assert (tmp_path / "nearest-indexes" / "POKEMON_TCG.urls.json").exists()


def test_a_restarted_reader_rebuilds_the_saved_games_on_start(monkeypatch, tmp_path):
    monkeypatch.setenv("OCR_READER_SECRET", KEY)
    monkeypatch.setenv("OCR_FEATURE_DIR", str(tmp_path))
    monkeypatch.setattr(service, "engine", lambda: object())
    monkeypatch.setattr(feature_cache, "store", lambda: object())
    monkeypatch.setattr(nearest, "store_loader", lambda store: (lambda url: STORED.get(url)))
    nearest.Galleries(lambda url: STORED.get(url), save_dir=nearest.saved_dir()).save("POKEMON_TCG", A)
    with TestClient(service.build_app()) as client:          # startup runs the restore
        states = _wait_ready(client, ["POKEMON_TCG"])
    assert states["POKEMON_TCG"]["restored"] is True and states["POKEMON_TCG"]["rows"] == 20


def test_a_reader_without_the_feature_cache_starts_as_before(monkeypatch, tmp_path):
    monkeypatch.setenv("OCR_READER_SECRET", KEY)
    monkeypatch.setattr(service, "engine", lambda: object())
    monkeypatch.setattr(feature_cache, "store", lambda: None)
    with TestClient(service.build_app()) as client:
        assert client.get("/v1/features/index", headers={"X-OCR-Reader-Key": KEY}).json() == {"enabled": False, "indexes": {}}


# --- Backend: the founder route -------------------------------------------------------------------------------------


def test_status_marks_ready_stale_and_missing_games():
    out = ri.report({"POKEMON_TCG": 20, "ONE_PIECE_CARD_GAME": 20, "NARUTO_KAYOU": 5},
                    {"POKEMON_TCG": {"state": "READY", "urls": 20, "rows": 20, "paused_s": 1.5},
                     "ONE_PIECE_CARD_GAME": {"state": "READY", "urls": 18},
                     "OLD_GAME": {"state": "READY", "urls": 3}})
    games = out["games"]
    assert games["POKEMON_TCG"]["state"] == "READY" and games["POKEMON_TCG"]["paused_s"] == 1.5
    assert games["ONE_PIECE_CARD_GAME"]["state"] == "STALE" and games["NARUTO_KAYOU"]["state"] == "MISSING"
    assert out["ready"] == ["POKEMON_TCG"] and out["all_ready"] is False
    assert ri.report({"POKEMON_TCG": 20}, {"POKEMON_TCG": {"state": "READY", "urls": 20}})["all_ready"] is True
    assert ri.report({}, {})["all_ready"] is False


def test_the_picture_list_is_the_benchs_and_every_statement_only_reads():
    assert ri.GALLERY_URLS_SQL == ("select distinct image_url from tcg.reference_cards "
                                   "where image_url like 'https://%' and system_code = $1")
    for sql in (ri.GALLERY_URLS_SQL, ri.GAMES_SQL, ri.COUNTS_SQL):
        assert sql.lower().startswith("select ")
        for word in ("insert", "update", "delete", "truncate", "alter", "drop"):
            assert f" {word} " not in f" {sql.lower()} "


def test_routes_are_founder_only_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in ri.router.dependencies)
    assert {(r.path, tuple(sorted(r.methods))) for r in ri.router.routes} == {
        ("/api/v1/founder/recognition/reader-indexes", ("GET",)),
        ("/api/v1/founder/recognition/reader-indexes", ("POST",))}
    assert "app.include_router(reader_indexes_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")


class FakeConnection:
    async def fetch(self, sql, *args):
        if sql == ri.GAMES_SQL:
            return [{"system_code": "POKEMON_TCG"}, {"system_code": "ONE_PIECE_CARD_GAME"}]
        if sql == ri.GALLERY_URLS_SQL:
            return [{"image_url": u} for u in (A if args[0] == "POKEMON_TCG" else B)]
        if sql == ri.COUNTS_SQL:
            return [{"system_code": "POKEMON_TCG", "pictures": 20}, {"system_code": "ONE_PIECE_CARD_GAME", "pictures": 20}]
        raise AssertionError(sql)


@pytest.fixture
def backend(monkeypatch):
    calls = []
    settings = SimpleNamespace(r7c_reader_indexes_enabled=False, ocr_reader_url="http://reader", ocr_reader_secret=KEY)

    @asynccontextmanager
    async def connection(*args, **kwargs):
        assert kwargs.get("readonly_snapshot") is True
        yield FakeConnection()

    async def admin(conn):
        return None

    async def call(settings_, method, path, body=None, timeout=10.0):
        calls.append((method, path, body))
        if method == "POST":
            return 202, {"queued": [i["name"] for i in body["indexes"]], "persisted": True}
        return 200, {"enabled": True, "indexes": {"POKEMON_TCG": {"state": "READY", "urls": 20, "rows": 20}}}
    monkeypatch.setattr(ri, "get_settings", lambda: settings)
    monkeypatch.setattr(ri, "user_connection", connection)
    monkeypatch.setattr(ri, "require_platform_admin", admin)
    monkeypatch.setattr(ri, "reader_call", call)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="t"))
    return settings, calls, request, SimpleNamespace(user_id="u")


def test_the_post_is_off_by_default_and_sends_nothing(backend):
    settings, calls, request, user = backend
    with pytest.raises(HTTPException) as refused:
        asyncio.run(ri.build_reader_indexes(request, user))
    assert refused.value.status_code == 409 and calls == []


def test_the_post_sends_every_games_list_once_with_persist(backend):
    settings, calls, request, user = backend
    settings.r7c_reader_indexes_enabled = True
    out = asyncio.run(ri.build_reader_indexes(request, user))
    assert out["sent"] == {"POKEMON_TCG": 20, "ONE_PIECE_CARD_GAME": 20}
    (method, path, body), = calls
    assert (method, path, body["persist"]) == ("POST", "/v1/features/indexes", True)
    assert {i["name"]: sorted(i["urls"]) for i in body["indexes"]} == {"POKEMON_TCG": sorted(A), "ONE_PIECE_CARD_GAME": sorted(B)}


def test_the_post_reports_a_refusing_or_unreachable_reader(backend, monkeypatch):
    settings, calls, request, user = backend
    settings.r7c_reader_indexes_enabled = True
    for status, code in ((409, 409), (0, 502)):
        async def call(*a, status=status, **k):
            return status, {"error": "TOO_MANY_ROWS" if status else "ConnectError"}
        monkeypatch.setattr(ri, "reader_call", call)
        with pytest.raises(HTTPException) as refused:
            asyncio.run(ri.build_reader_indexes(request, user))
        assert refused.value.status_code == code
    settings.ocr_reader_secret = "short"
    with pytest.raises(HTTPException) as refused:
        asyncio.run(ri.build_reader_indexes(request, user))
    assert refused.value.status_code == 409


def test_the_get_reports_each_game(backend):
    settings, calls, request, user = backend
    out = asyncio.run(ri.reader_indexes(request, user))
    assert out["reader"] == "OK" and out["enabled"] is False
    assert out["games"]["POKEMON_TCG"]["state"] == "READY" and out["games"]["ONE_PIECE_CARD_GAME"]["state"] == "MISSING"
    assert calls == [("GET", "/v1/features/index", None)]


def test_settings_default_off():
    import dataclasses
    from app.settings import Settings
    assert {f.name: f.default for f in dataclasses.fields(Settings)}["r7c_reader_indexes_enabled"] is False
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert 'r7c_reader_indexes_enabled=_failsafe_boolean("TCG_R7C_READER_INDEXES", False)' in source


def test_the_founder_page_has_the_index_card_and_its_ui_test():
    """20 Dec 2026: Check and Build on the founders page (founder-reader-indexes.js), over the two routes above."""
    html = (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-reader-indexes.js?v=' in html
    script = (ROOT / "backend/app/static/founder-reader-indexes.js").read_text(encoding="utf-8")
    assert '"/api/v1/founder/recognition/reader-indexes"' in script and "innerHTML" not in script
    assert "founder-reader-indexes.cjs" in (ROOT / "tests/ui/package.json").read_text(encoding="utf-8")
