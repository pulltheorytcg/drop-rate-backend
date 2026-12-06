"""A test session scores itself, and the phone's wait is measured (4 Dec 2026).

The owner's phone test produced 95 scans with 13 answers: most results were
never marked right or wrong, and only the server's own stages were timed.
These checks pin the change: a one-tap Right / Wrong on each result (Right is
the existing pick record, without Add), and client_ms kept in the run's
capture record.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import recognition_picks
from app.recognition_capture_quality import CLIENT_TIMING_SQL, ClientTiming

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")


def _section(start: str, end: str) -> str:
    return JS[JS.index(start):JS.index(end, JS.index(start))]


def test_right_saves_the_first_suggestion_as_the_answer_and_wrong_opens_the_choices():
    right = _section("    scoreRight(item) {", "    scoreWrong(item) {")
    assert "this.recordPick(item, item.suggested, {fromSearch: false})" in right
    assert "saveAll" not in right and "quickAdd" not in right        # scoring never adds
    wrong = _section("    scoreWrong(item) {", "/* One tap adds the suggestion")
    assert "this.openDetails(item)" in wrong and "recordPick" not in wrong
    scoreable = _section("    scoreable(item) {", "    scoreRight(item) {")
    assert "item.suggested" in scoreable and "!graded(item)" in scoreable and "!book(item)" in scoreable
    # Phone test 6 Dec 2026: one score row, at the top of the review row and of the details sheet.
    score_row = _section("    scoreRow(item) {", "    addedOther(item) {")
    assert 'button("Right", () => this.scoreRight(item)' in score_row and 'button("Wrong", () => this.scoreWrong(item)' in score_row
    row = _section("renderReview() {", "quickAddable(item) {")
    assert "row.append(this.scoreRow(item))" in row
    assert row.index("row.append(this.scoreRow(item))") < row.index('const body = node("div", "dr-scan-review-body")')
    details = _section("    renderDetails() {", '    const content = node("div", "dr-scan-details-content");'.strip())
    assert "this.details.append(this.scoreRow(item))" in details


def test_the_phone_marks_each_stage_and_sends_them_once_after_drawing():
    assert "item.timing = {captured: Date.now()}" in JS
    assert "item.timing.requested = Date.now()" in JS and "item.timing.answered = Date.now()" in JS
    assert "item.timing.quickShown = Date.now()" in JS
    send = _section("    sendClientTiming(item) {", "    scoreable(item) {")
    for field in ("capture_to_request", "request_to_response", "response_to_render", "quick_shown_at"):
        assert field in send
    assert '"/client-timing"' in send and "t.sent = true" in send and "requestAnimationFrame" in send
    assert "this.sendClientTiming(item);" in JS


def test_the_timing_is_numbers_only_and_bounded():
    ok = ClientTiming.model_validate({"capture_to_request": 120, "request_to_response": 20400,
                                      "response_to_render": 35, "quick_shown_at": None})
    assert ok.quick_shown_at is None
    for bad in ({"capture_to_request": -1, "request_to_response": 1, "response_to_render": 1},
                {"capture_to_request": 1, "request_to_response": 600_001, "response_to_render": 1},
                {"capture_to_request": 1, "request_to_response": 1, "response_to_render": 1, "user_agent": "x"},
                {"capture_to_request": "1", "request_to_response": 1, "response_to_render": 1}):
        with pytest.raises(ValidationError):
            ClientTiming.model_validate(bad)


def test_the_timing_is_merged_into_this_owners_capture_record():
    assert "jsonb_build_object('client_ms',$1::jsonb)" in CLIENT_TIMING_SQL
    assert "coalesce(provider_evidence->'capture_quality','{}'::jsonb)" in CLIENT_TIMING_SQL
    assert "where id=$2 and owner_id=$3" in CLIENT_TIMING_SQL
    paths = {route.path for route in recognition_picks.router.routes}
    assert "/api/v1/recognition/runs/{run_id}/client-timing" in paths


def test_the_route_stores_the_numbers_for_the_callers_own_run(monkeypatch):
    owner_id, run_id, seen = uuid4(), uuid4(), {}

    class Connection:
        async def fetchval(self, sql, *args):
            seen["sql"], seen["args"] = sql, args
            return run_id

    class Scope:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, *exc):
            return False

    async def owner(connection):
        return {"id": owner_id}

    monkeypatch.setattr(recognition_picks, "user_connection", lambda *a, **k: Scope())
    monkeypatch.setattr(recognition_picks, "_owner", owner)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    payload = ClientTiming(capture_to_request=90, request_to_response=20000, response_to_render=40, quick_shown_at=400)
    result = asyncio.run(recognition_picks.recognition_client_timing(run_id, payload, request,
                                                                    SimpleNamespace(user_id=uuid4())))
    assert result == {"kept": True}
    assert seen["sql"] == CLIENT_TIMING_SQL and seen["args"][1:] == (run_id, owner_id)
    assert json.loads(seen["args"][0]) == {"capture_to_request": 90, "request_to_response": 20000,
                                           "response_to_render": 40, "quick_shown_at": 400}


def test_a_pre_read_lock_is_kept_with_the_timing_and_logged_once(monkeypatch, caplog):
    """Plan 25 (6 Dec 2026): a 2-read exact lock can be checked against the scan's saved answer."""
    owner_id, run_id, seen = uuid4(), uuid4(), {}

    class Connection:
        async def fetchval(self, sql, *args):
            seen["args"] = args
            return run_id

    class Scope:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, *exc):
            return False

    async def owner(connection):
        return {"id": owner_id}

    monkeypatch.setattr(recognition_picks, "user_connection", lambda *a, **k: Scope())
    monkeypatch.setattr(recognition_picks, "_owner", owner)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    lock = {"number": "OP01-080", "agree": 2, "exact": True, "frames": 3, "lock_ms": 2500}
    payload = ClientTiming(capture_to_request=90, request_to_response=20000, response_to_render=40, pre_read=lock)
    with caplog.at_level("WARNING"):
        asyncio.run(recognition_picks.recognition_client_timing(run_id, payload, request,
                                                               SimpleNamespace(user_id=uuid4())))
    assert json.loads(seen["args"][0])["pre_read"] == lock
    lines = [r.getMessage() for r in caplog.records if "LIVE_PRE_READ_LOCK" in r.getMessage()]
    assert lines == [f"LIVE_PRE_READ_LOCK run={run_id} number=OP01-080 agree=2 exact=True frames=3 lock_ms=2500"]
    for bad in ({**lock, "agree": 1}, {**lock, "number": ""}, {**lock, "extra": 1}, {**lock, "lock_ms": -1}):
        with pytest.raises(ValidationError):
            ClientTiming.model_validate({"capture_to_request": 1, "request_to_response": 1,
                                         "response_to_render": 1, "pre_read": bad})


def test_a_score_tap_is_kept_on_the_scan_apart_from_the_answer(monkeypatch, caplog):
    """Phone test 6 Dec 2026: a Right tap was saved only as an ordinary answer, so taps could not be counted."""
    from app.recognition_picks import SCORE_TAP_SQL, ScoreTap

    owner_id, run_id, seen = uuid4(), uuid4(), {}

    class Connection:
        async def fetchval(self, sql, *args):
            seen["sql"], seen["args"] = sql, args
            return run_id

    class Scope:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, *exc):
            return False

    async def owner(connection):
        return {"id": owner_id}

    monkeypatch.setattr(recognition_picks, "user_connection", lambda *a, **k: Scope())
    monkeypatch.setattr(recognition_picks, "_owner", owner)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    with caplog.at_level("WARNING"):
        result = asyncio.run(recognition_picks.recognition_score_tap(run_id, ScoreTap(tap="WRONG"), request,
                                                                    SimpleNamespace(user_id=uuid4())))
    assert result == {"kept": True, "tap": "WRONG"}
    assert seen["sql"] == SCORE_TAP_SQL and seen["args"] == ("WRONG", run_id, owner_id)
    assert "coalesce(provider_evidence,'{}'::jsonb)" in SCORE_TAP_SQL and "'score_tap'" in SCORE_TAP_SQL
    assert "where id=$2 and owner_id=$3" in SCORE_TAP_SQL
    assert f"SCAN_SCORE_TAP run={run_id} tap=WRONG" in caplog.text
    for bad in ({"tap": "MAYBE"}, {"tap": "RIGHT", "extra": 1}, {}):
        with pytest.raises(ValidationError):
            ScoreTap.model_validate(bad)
    assert "/api/v1/recognition/runs/{run_id}/score" in {route.path for route in recognition_picks.router.routes}


def test_pre_read_counts_ride_along_with_the_timing():
    """Phone test 6 Dec 2026: 4 pre-read frames for 33 scans; each photo now says how the pre-read ran."""
    stats = {"on": True, "sent": 9, "answered": 8, "no_strip": 0, "timeouts": 1, "refused": 0}
    timing = ClientTiming.model_validate({"capture_to_request": 1, "request_to_response": 1, "response_to_render": 1,
                                          "pre_read_stats": stats})
    assert timing.pre_read_stats.model_dump(exclude_none=True) == stats
    for bad in ({**stats, "sent": -1}, {**stats, "extra": 1}, {k: v for k, v in stats.items() if k != "on"}):
        with pytest.raises(ValidationError):
            ClientTiming.model_validate({"capture_to_request": 1, "request_to_response": 1, "response_to_render": 1,
                                         "pre_read_stats": bad})
    assert "if (t.preReadStats) body.pre_read_stats = t.preReadStats;" in JS
