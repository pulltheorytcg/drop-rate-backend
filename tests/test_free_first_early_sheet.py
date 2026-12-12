"""The early sheet (8 Dec 2026, TCG_FREE_FIRST_EARLY_SHEET): one scan request, the free reader's card streamed
first, today's answer last. Off by default; founder and test accounts only; failures arrive as error events."""
from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import free_first, recognition
from app.auth import AuthenticatedUser, require_user
from app.recognition_capture_quality import ClientTiming
from app.recognition_picks import EARLY_TAP_SQL, EarlyTap
from app.settings import Settings, get_settings

ROOT = Path(__file__).resolve().parents[1]
USER = AuthenticatedUser(user_id="00000000-0000-0000-0000-000000000001", session_id="s", email="f@example.test")
BODY = {"image_data_url": "data:image/jpeg;base64," + "A" * 200}
FREE = {"card": {"number": "OP13-066", "name": "Silvers Rayleigh"}, "printings": [{"provider_id": "p1"}], "by": "NAME"}


@pytest.fixture
def app(monkeypatch):
    from app.main import create_app
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    monkeypatch.setenv("TCG_FREE_FIRST_EARLY_SHEET", "true")
    get_settings.cache_clear()
    try:
        application = create_app()
        application.state.db_pool = object()
        application.dependency_overrides[require_user] = lambda: USER
        yield application
    finally:
        get_settings.cache_clear()


def events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.split("\n\n"):
        lines = block.splitlines()
        name = next((line[7:] for line in lines if line.startswith("event: ")), None)
        data = "".join(line[6:] for line in lines if line.startswith("data: "))
        if name:
            out.append((name, json.loads(data)))
    return out


def test_off_by_default():
    defaults = {f.name: f.default for f in dataclasses.fields(Settings)}
    assert defaults["free_first_early_sheet_enabled"] is False


def test_free_first_then_result_on_one_request(app, monkeypatch):
    async def fake_resolve(payload, request, user, background_tasks, settings, *, on_free=None, early=None):
        await on_free(FREE)
        await asyncio.sleep(0.05)
        assert early["shown"] is True and early["number"] == "OP13-066"
        return {"run": {"id": "r"}, "candidates": []}
    monkeypatch.setattr(recognition, "_resolve", fake_resolve)
    response = TestClient(app).post("/api/v1/recognition/resolve", json=BODY, headers={"Accept": "text/event-stream"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert [name for name, _ in events(response.text)] == ["free", "result"]
    assert events(response.text)[0][1]["card"]["name"] == "Silvers Rayleigh"


def test_the_early_card_is_stamped_ready_written_and_the_result_written(app, monkeypatch):
    """12 Dec 2026: the early card was ready about 2 s after the photo yet reached the phone with the paid answer when
    scans overlapped. The stream stamps, in ms from the request's start, when the card was ready, when it was written,
    and when the result was written; the stored record shares the dict, so stamps written later are kept."""
    seen = {}

    async def fake_resolve(payload, request, user, background_tasks, settings, *, on_free=None, early=None):
        seen["early"] = early
        await on_free(FREE)
        await asyncio.sleep(0.05)
        return {"run": {"id": "r"}, "candidates": []}
    monkeypatch.setattr(recognition, "_resolve", fake_resolve)
    response = TestClient(app).post("/api/v1/recognition/resolve", json=BODY, headers={"Accept": "text/event-stream"})
    assert [name for name, _ in events(response.text)] == ["free", "result"]
    early = seen["early"]
    assert {"ready_ms", "written_ms", "result_written_ms"} <= set(early)
    assert early["ready_ms"] <= early["written_ms"] <= early["result_written_ms"]
    assert early["result_written_ms"] - early["written_ms"] >= 40        # the card went out before the result


def test_the_stored_record_shares_the_live_early_dict():
    source = Path(recognition.__file__).read_text(encoding="utf-8")
    assert 'kept["free_record"]["early"] = early' in source


@pytest.mark.parametrize("raised,status", [(HTTPException(429, "Too many", headers={"Retry-After": "2"}), 429),
                                           (RuntimeError("boom"), 500)])
def test_failures_are_error_events_so_the_scanner_retries_as_today(app, monkeypatch, raised, status):
    async def fake_resolve(*args, **kwargs):
        raise raised
    monkeypatch.setattr(recognition, "_resolve", fake_resolve)
    response = TestClient(app).post("/api/v1/recognition/resolve", json=BODY, headers={"Accept": "text/event-stream"})
    (name, data), = events(response.text)
    assert name == "error" and data["status"] == status
    assert "boom" not in response.text                                     # no internal detail leaks


def test_without_the_header_or_the_flag_the_answer_is_todays_json(app, monkeypatch):
    seen = []

    async def fake_resolve(payload, request, user, background_tasks, settings, *, on_free=None, early=None):
        seen.append(on_free)
        return {"run": {"id": "r"}, "candidates": []}
    monkeypatch.setattr(recognition, "_resolve", fake_resolve)
    response = TestClient(app).post("/api/v1/recognition/resolve", json=BODY)
    assert response.json() == {"run": {"id": "r"}, "candidates": []} and seen == [None]
    monkeypatch.setenv("TCG_FREE_FIRST_EARLY_SHEET", "false")
    get_settings.cache_clear()
    response = TestClient(app).post("/api/v1/recognition/resolve", json=BODY, headers={"Accept": "text/event-stream"})
    assert response.headers["content-type"].startswith("application/json") and seen == [None, None]


class FakeConnection:
    def __init__(self, rows, names=None):
        self.rows, self.names = rows, names or {}

    async def fetch(self, sql, *args):
        if "reference_cards" in sql and "image_url like" in sql and "limit 40" in sql:
            return self.rows
        return [{"card_number": k, "name": n} for k, ns in self.names.items() for n in ns]


def test_early_card_lists_the_printings_of_that_card_and_preselects_none(monkeypatch):
    rows = [{"provider": "Punk Records", "provider_id": "OP13-066", "name": "Silvers Rayleigh", "card_number": "OP13-066",
             "language": "English", "set_id": "OP13", "rarity": "SR", "image_url": "https://x/a.png"},
            {"provider": "Punk Records", "provider_id": "OP13-066_p1", "name": "Silvers Rayleigh", "card_number": "OP13-066",
             "language": "English", "set_id": "OP13", "rarity": "SR", "image_url": "https://x/b.png"},
            {"provider": "Punk Records", "provider_id": "OP13-066_x", "name": "Someone Else", "card_number": "OP13-066",
             "language": "English", "set_id": "OP13", "rarity": "C", "image_url": "https://x/c.png"}]
    picture = {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "OP13-066",
               "picture_pick": {"provider_id": "OP13-066_p1", "name": "Silvers Rayleigh", "language": "English"}}
    out = asyncio.run(free_first.early_card(FakeConnection(rows), picture))
    assert out["card"] == {"number": "OP13-066", "name": "Silvers Rayleigh", "language": "English"}
    assert [p["provider_id"] for p in out["printings"]] == ["OP13-066", "OP13-066_p1"]
    assert "selected" not in json.dumps(out) and out["picture_pick"] == "OP13-066_p1"     # information only

    async def candidates(connection, reads):
        return {"OP13-066": {"Silvers Rayleigh", "Someone Else"}}
    monkeypatch.setattr("app.free_number_reader._candidates", candidates)
    named = {"would_accept": True, "accepted_by": "NAME", "snapped_number": "OP13-066", "name_text": "Silvers Rayleigh",
             "strip_text": "OP13-066"}
    assert asyncio.run(free_first.early_card(FakeConnection(rows), named))["card"]["name"] == "Silvers Rayleigh"
    assert asyncio.run(free_first.early_card(FakeConnection(rows), {"would_accept": False})) is None
    # 8 Dec 2026: the late name read (NAME_BAND) keeps its name in name_band_text; the early card names it too,
    # as choose() does (before, the early sheet stayed empty on every late-read scan).
    late = {"would_accept": True, "accepted_by": "NAME_BAND", "snapped_number": "OP13-066", "name_text": "garbled",
            "strip_text": "OP13-066", "name_band_text": "Silvers Rayleigh"}
    out = asyncio.run(free_first.early_card(FakeConnection(rows), late))
    assert out["card"]["name"] == "Silvers Rayleigh" and out["by"] == "NAME_BAND"
    candidates_ = [{"id": "c1", "rank": 1, "candidate_snapshot": {"card_number": "OP13-066", "name": "Silvers Rayleigh"}}]
    assert free_first.choose(late, candidates_)["id"] == "c1"                    # the same card choose() puts first


def test_agreement_is_the_paid_first_card_being_the_early_card():
    early = {"number": "OP13-066", "name": "Silvers Rayleigh"}

    def result(number, name):
        return {"candidates": [{"candidate_snapshot": {"card_number": number, "name": name}}]}
    assert free_first.early_agrees(early, result("OP13-66", "Silvers Rayleigh"))
    assert not free_first.early_agrees(early, result("OP13-066", "Zoro"))
    assert not free_first.early_agrees(early, {"candidates": []})


def test_the_phone_reports_its_own_times_and_taps_are_kept_with_the_run():
    base = {"capture_to_request": 1, "request_to_response": 2, "response_to_render": 3}
    timing = ClientTiming(**base, early={"first_card_ms": 1800, "first_card_by": "free", "shown_early": True,
                                         "printings": 2, "acted_before_paid": True, "agreed": False})
    assert timing.early.first_card_ms == 1800
    with pytest.raises(ValidationError):
        ClientTiming(**base, early={"first_card_ms": 1, "first_card_by": "server", "shown_early": True})
    assert EarlyTap(shown_by="paid", action="another_possibility_add", before_paid=False).shown_by == "paid"
    with pytest.raises(ValidationError):
        EarlyTap(shown_by="free", action="add", before_paid=True, extra=1)
    assert "jsonb_array_length" in EARLY_TAP_SQL and "< 20" in EARLY_TAP_SQL and "owner_id=$3" in EARLY_TAP_SQL


def test_the_status_route_tells_founder_and_test_accounts_only():
    source = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    assert ('if scan_settings.get("free_first_early") and not await _founder_scanner(request, _user, settings):\n'
            '        scan_settings["free_first_early"] = False') in source
    # Both pages' apiRequest hand a stream to the scanner (8 Dec live check: only app.js did, and the owner hub, the
    # page the early sheet runs in, read it as JSON). The scanner asks for a stream only where the page says it can.
    for page in ("app.js", "owner-portal.js"):           # through the one shared reader (hub-session.js)
        js = (ROOT / "backend/app/static" / page).read_text(encoding="utf-8")
        assert "window.PullTheoryHubSession.streamedAnswer(response, options)" in js, page
        assert "apiRequest.supportsStreams = true;" in js, page
    shared = (ROOT / "backend/app/static/hub-session.js").read_text(encoding="utf-8")
    assert 'error.code = "STREAM_UNREADABLE"' in shared
    owner = (ROOT / "backend/app/static/owner-recognition.js").read_text(encoding="utf-8")
    assert 'streams: typeof apiRequest === "function" && apiRequest.supportsStreams === true,' in owner


def test_mine_isnt_here_lists_every_version_of_the_number_with_its_label(monkeypatch):
    """Fable, 8 Dec: catalogue cards first (with the label of the library printing they hold), then every library
    printing no catalogue card holds; nothing collapsed by shared art, filtered by name or capped at 12."""
    library = [{"provider": "P", "system_code": "OP", "language": "English", "provider_id": f"OP10-046{s}", "name": n,
                "card_number": "OP10-046", "set_id": "OP10", "rarity": "R", "image_url": "https://x/same.png"}
               for s, n in (("", "Kyros"), ("_p1", "Kyros"), ("_p2", "Kyros (Parallel)"), ("_r1", "Kyros"))]

    class Connection:
        async def fetch(self, sql, *args):
            if "from tcg.reference_cards r" in sql and "limit 80" in sql:
                return library
            return [{"id": "11111111-1111-4111-8111-111111111111", "name": "Kyros", "set_name": "Royal Blood",
                     "card_number": "OP10-046", "variant": "Normal", "rarity": "R", "language": "English",
                     "system_code": "OP", "provider_ids": ["OP10-046"]}]

    async def labels_for(connection, printings):
        return {("P", "OP", "English", pid): {"label": {"OP10-046": "Base", "OP10-046_p1": "Parallel",
                                                         "OP10-046_p2": "Alternate art", "OP10-046_r1": "Reprint"}[pid]}
                for _p, _s, _l, pid in printings}
    monkeypatch.setattr("app.printing_labels.labels_for", labels_for)
    items = asyncio.run(free_first.all_versions(Connection(), "OP10-046"))
    assert [i["source_kind"] for i in items] == ["CATALOGUE", "REFERENCE", "REFERENCE", "REFERENCE"]
    assert items[0]["catalogue_id"] and items[0]["printing_label"] == "Base"
    assert [i["provider_id"] for i in items[1:]] == ["OP10-046_p1", "OP10-046_p2", "OP10-046_r1"]   # same art, all kept
    assert [i["printing_label"] for i in items[1:]] == ["Parallel", "Alternate art", "Reprint"]
    assert all(i["requires_materialization"] for i in items[1:])


def test_the_versions_route_is_for_founder_and_test_accounts_and_the_tap_is_kept():
    from app.recognition_picks import EarlyTap, router
    paths = {(route.path, tuple(sorted(route.methods))) for route in router.routes}
    assert ("/api/v1/recognition/early-versions", ("GET",)) in paths
    assert EarlyTap(shown_by="free", action="not_here", before_paid=True).action == "not_here"
    import inspect
    from app import recognition_picks
    assert "pre_read_allowed" in inspect.getsource(recognition_picks.recognition_early_versions)


def test_early_tiles_carry_a_proxied_picture_a_set_name_and_a_printing_label(monkeypatch):
    """Live check 8 Dec 2026: the publisher's site refuses cross-site picture loads, so a tile gets our own proxy path;
    and its words are the printing label and the set's name, not the library's internal set number."""
    rows = [{"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "provider_id": f"EB01-003{s}", "name": "Kid & Killer",
             "card_number": "EB01-003", "language": "English", "set_id": set_id, "set_name": set_name, "rarity": "Rare",
             "image_url": f"https://en.onepiece-cardgame.com/images/cardlist/card/EB01-003{s}.png?251017"}
            for s, set_id, set_name in (("", "569201", "EXTRA BOOSTER -MEMORIAL COLLECTION- [EB-01]"), ("_p2", "569901", "Promotion card"))]

    async def labels_for(connection, printings):
        return {p: {"label": "Base" if p[3] == "EB01-003" else "Parallel"} for p in printings}
    monkeypatch.setattr("app.printing_labels.labels_for", labels_for)
    record = {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "EB01-003",
              "picture_pick": {"provider_id": "EB01-003", "name": "Kid & Killer", "language": "English"}}
    out = asyncio.run(free_first.early_card(FakeConnection(rows), record))
    tiles = out["printings"]
    assert [t["printing_label"] for t in tiles] == ["Base", "Parallel"]
    assert [t["set_name"] for t in tiles] == ["EXTRA BOOSTER -MEMORIAL COLLECTION- [EB-01]", "Promotion card"]
    assert all(t["reference_image_path"].startswith("/api/v1/catalogue-browser/reference-image?provider=Punk+Records")
               and f"provider_id={t['provider_id']}" in t["reference_image_path"] for t in tiles)
    assert "reference_sets" in free_first.EARLY_PRINTINGS_SQL and "r.system_code" in free_first.EARLY_PRINTINGS_SQL
