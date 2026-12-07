"""The capture trial's arms (7 Dec 2026): each arm's exact Railway values, through the real settings
parser and the real status route, give the scanner exactly the capture gate the runbook expects; a
founder gets it, an unlisted seller never does; a mistyped value is refused at start-up."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app import ownership, recognition
from app.settings import Settings
from test_capture_stage_one import base_env

TEST_OWNER = "8d1f6a7e-58c4-4d55-9a56-2b8f1e0f4c11"
BASE = {"relative": 0.9, "window": 6, "bottom_min": 0, "guide_min": 0, "fill_max": 1.03, "fill_min": 0.7,
        "ready_ms": 300, "auto_anyway_ms": 4000}
# The strings to paste on the API service, per arm (every other TCG_CAPTURE_GATE_* left unset).
ARMS = {
    "0": {"TCG_CAPTURE_GATE_ENABLED": "false"},
    "A": {"TCG_CAPTURE_GATE_ENABLED": "false"},
    "B": {"TCG_CAPTURE_GATE_ENABLED": "true", "TCG_CAPTURE_GATE_LENS": "default", "TCG_CAPTURE_GATE_ZOOM_PCT": "200"},
    "C300": {"TCG_CAPTURE_GATE_ENABLED": "true", "TCG_CAPTURE_GATE_LENS": "wide", "TCG_CAPTURE_GATE_ZOOM_PCT": "300"},
    "C400": {"TCG_CAPTURE_GATE_ENABLED": "true", "TCG_CAPTURE_GATE_LENS": "wide", "TCG_CAPTURE_GATE_ZOOM_PCT": "400"},
    "V": {"TCG_CAPTURE_GATE_ENABLED": "true", "TCG_CAPTURE_GATE_LENS": "virtual", "TCG_CAPTURE_GATE_ZOOM_PCT": "200"},
    "D": {"TCG_CAPTURE_GATE_ENABLED": "true", "TCG_CAPTURE_GATE_LENS": "wide", "TCG_CAPTURE_GATE_ZOOM_PCT": "100"},
}
EXPECTED = {
    "0": None, "A": None,
    "B": {**BASE, "zoom": 2.0, "lens": "default"},
    "C300": {**BASE, "zoom": 3.0, "lens": "wide"},
    "C400": {**BASE, "zoom": 4.0, "lens": "wide"},
    "V": {**BASE, "zoom": 2.0, "lens": "virtual"},
    "D": {**BASE, "zoom": 1.0, "lens": "wide"},
}
GATE_VARIABLES = ("TCG_CAPTURE_GATE_ENABLED", "TCG_CAPTURE_GATE_OWNER_IDS", "TCG_CAPTURE_GATE_LENS",
                  "TCG_CAPTURE_GATE_ZOOM_PCT", "TCG_CAPTURE_GATE_RELATIVE_PCT", "TCG_CAPTURE_GATE_WINDOW",
                  "TCG_CAPTURE_GATE_BOTTOM_MIN", "TCG_CAPTURE_GATE_GUIDE_MIN", "TCG_CAPTURE_GATE_FILL_MAX_PCT",
                  "TCG_CAPTURE_GATE_FILL_MIN_PCT", "TCG_CAPTURE_GATE_READY_MS", "TCG_CAPTURE_GATE_AUTO_ANYWAY_MS")


class Connection:
    def __init__(self, founder: bool, owner_id: str | None):
        self.founder, self.owner_id = founder, owner_id

    async def fetchval(self, sql, *args):
        assert sql == "select tcg.is_platform_admin()"
        return self.founder


def status_for(monkeypatch, env: dict, *, founder: bool, owner_id: str | None = None):
    base_env(monkeypatch)
    for name in GATE_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection(founder, owner_id)

    async def owner(conn):
        if conn.owner_id is None:
            raise RuntimeError("no membership")
        return {"id": conn.owner_id}

    monkeypatch.setattr(recognition, "user_connection", connection)
    monkeypatch.setattr(recognition, "get_settings", lambda: settings)
    monkeypatch.setattr(ownership, "current_owner", owner)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    return asyncio.run(recognition.recognition_status(request, SimpleNamespace(user_id="u")))["scan_settings"]


@pytest.mark.parametrize("arm", list(ARMS))
def test_each_arm_gives_a_founder_exactly_the_runbook_gate(monkeypatch, arm):
    assert status_for(monkeypatch, ARMS[arm], founder=True)["capture_gate"] == EXPECTED[arm]


@pytest.mark.parametrize("arm", ["B", "C300", "V"])
def test_an_unlisted_seller_never_gets_it_and_a_listed_test_owner_does(monkeypatch, arm):
    assert status_for(monkeypatch, ARMS[arm], founder=False, owner_id=TEST_OWNER)["capture_gate"] is None
    listed = {**ARMS[arm], "TCG_CAPTURE_GATE_OWNER_IDS": TEST_OWNER}
    assert status_for(monkeypatch, listed, founder=False, owner_id=TEST_OWNER)["capture_gate"] == EXPECTED[arm]
    assert status_for(monkeypatch, listed, founder=False, owner_id=None)["capture_gate"] is None


def test_case_and_spaces_in_the_lens_are_forgiven_and_an_unknown_lens_is_today(monkeypatch):
    assert status_for(monkeypatch, {**ARMS["C300"], "TCG_CAPTURE_GATE_LENS": " Wide "}, founder=True)["capture_gate"]["lens"] == "wide"
    assert status_for(monkeypatch, {**ARMS["C300"], "TCG_CAPTURE_GATE_LENS": "telephoto"}, founder=True)["capture_gate"]["lens"] == "default"


@pytest.mark.parametrize("name,value,field,default", [("TCG_CAPTURE_GATE_ENABLED", "ture", "capture_gate_enabled", False),
                                                    ("TCG_CAPTURE_GATE_ZOOM_PCT", "3x", "capture_gate_zoom_pct", 200),
                                                    ("TCG_CAPTURE_GATE_ZOOM_PCT", "450", "capture_gate_zoom_pct", 200),
                                                    ("TCG_CAPTURE_GATE_ZOOM_PCT", "3.0", "capture_gate_zoom_pct", 200)])
def test_a_mistyped_number_or_flag_falls_back_and_never_stops_the_api(monkeypatch, name, value, field, default):
    """Runbook: a typo leaves that setting at its default (gate off, zoom 200), with a warning; the API starts."""
    base_env(monkeypatch)
    for variable in GATE_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv(name, value)
    assert getattr(Settings.from_env(), field) == default
