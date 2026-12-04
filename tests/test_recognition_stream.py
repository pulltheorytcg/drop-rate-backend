"""Package 24-D part 3: POST /api/v1/recognition/resolve-stream.

The real endpoint function and the real scan (``_recognize_card``) run against
the in-memory recorder of the Magic end-to-end test. A "slow database" is an
asyncio.Event the test opens by hand: no sleeps.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import recognition, recognition_speed, recognition_stream as stream, recognition_vision_limits as limits
from app.recognition_vision import RecognitionVisionError

import test_recognition_magic_scan_end_to_end as magic
from test_recognition_magic_scan_end_to_end import USER, photo, scanner  # noqa: F401  (fixture)
from test_recognition_vision_limits import failing_scanner

APP = Path(recognition.__file__).parent


def request_for(store):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                           state=SimpleNamespace(request_id="stream-" + str(len(store.sql))))


async def open_stream(scanner, image=None, **options):  # noqa: F811
    payload = recognition.RecognitionRequest(image_data_url=image or photo(), **options)
    return await stream.recognize_card_stream(payload, request_for(scanner.store), USER)


async def next_event(iterator):
    return json.loads(await iterator.__anext__())


async def events_of(response):
    return [json.loads(line) async for line in response.body_iterator]


async def finish_background():
    while stream._RUNNING:
        await asyncio.gather(*list(stream._RUNNING), return_exceptions=True)
        await asyncio.sleep(0)          # let the finished scans leave the set


def decided(result):
    run = {key: value for key, value in result["run"].items() if key not in {"id", "idempotency_key", "provider_evidence"}}
    return run, [(item["candidate_key"], item["rank"], item["score"], item["hard_rejected"]) for item in result["candidates"]]


class Gate:
    """A database that holds the scan's result writes until the test lets go."""

    def __init__(self, monkeypatch, *, fail=None):
        self.open, self.reached, self.fail = asyncio.Event(), asyncio.Event(), fail
        original = magic.Connection.execute
        gate = self

        async def execute(connection, sql, *args):
            if "insert into tcg.recognition_candidates" in sql or "set status=$1,decision=$1" in sql:
                gate.reached.set()
                await gate.open.wait()
                if gate.fail is not None:
                    raise gate.fail
            return await original(connection, sql, *args)

        monkeypatch.setattr(magic.Connection, "execute", execute)


# --- 1. Order and content ------------------------------------------------------

@pytest.mark.asyncio
async def test_reading_then_suggestion_then_final_and_final_is_the_resolve_answer(scanner):  # noqa: F811
    old = await scanner.run()
    scanner.store.runs.clear(); scanner.store.candidates.clear()

    response = await open_stream(scanner)
    assert response.media_type == "application/x-ndjson"
    assert response.headers["cache-control"] == "no-store" and response.headers["x-accel-buffering"] == "no"
    events = await events_of(response)
    assert [event["event"] for event in events] == ["reading", "suggestion", "final"]
    reading, suggestion, final = events

    assert reading == {"event": "reading", "object_type": "CARD", "game": scanner.observation.game,
                       "language": scanner.observation.language, "name": scanner.observation.name_guess,
                       "name_english": scanner.observation.name_english_guess,
                       "card_number": scanner.observation.card_number, "set_code": scanner.observation.set_code}

    assert final["ok"] is True and final["run_id"] == final["result"]["run"]["id"]
    assert decided(final["result"]) == decided(json.loads(json.dumps(old, default=str))), "the same run as /resolve"
    assert set(final["result"]) == set(old), "the same keys as /resolve"

    quick = suggestion["quick_match"]
    first = next(item for item in final["result"]["candidates"] if not item["hard_rejected"])
    assert set(suggestion) == {"event", "quick_match"}
    assert (quick["state"], quick["confirmed"], quick["source"]) == ("QUICK_MATCH_CHECKING", False, "READING")
    assert quick["candidate_snapshot"]["name"] == first["candidate_snapshot"]["name"]
    assert quick["candidate_snapshot"]["card_number"] == first["candidate_snapshot"]["card_number"]
    assert quick["reference"] == {"provider": first["provider"], "provider_id": first["provider_id"]}
    # Display only: nothing a client could mistake for the decision.
    for forbidden in ("score", "decision", "status", "rank", "signals", "selected", "run_id", "candidate_key"):
        assert forbidden not in quick and forbidden not in suggestion
    assert scanner.vision_calls == 2 and len(scanner.store.runs) == 1


@pytest.mark.asyncio
async def test_the_old_endpoint_is_untouched_by_the_stream(scanner):  # noqa: F811
    result = await scanner.run()
    assert set(result) == {"run", "candidates", "needs_choice", "choices", "storage_catalogue_notice"} or "run" in result
    timings = result["run"]["provider_evidence"]["timings_ms"]
    assert "suggestion_sent" not in timings, "no event work on /resolve"
    source = (APP / "recognition.py").read_text()
    start = source.index('@router.post("/resolve")')
    body = source[start:source.index("async def _open_scan_run")]
    assert "_events" not in body and "StreamingResponse" not in body
    assert "schedule_scan_photo_keep(background_tasks, request, user, kept, result)" in body
    old = {route.path: route for route in recognition.router.routes}["/api/v1/recognition/resolve"]
    new = {route.path: route for route in stream.router.routes}
    assert set(new) == {"/api/v1/recognition/resolve-stream"}
    assert old.endpoint is recognition.recognize_card and old.methods == {"POST"} == new["/api/v1/recognition/resolve-stream"].methods
    main = (APP / "main.py").read_text()
    assert "    app.include_router(recognition_router)\n    app.include_router(recognition_stream_router)\n" in main


def test_the_scanner_is_told_whether_the_stream_is_on():
    settings = SimpleNamespace(recognition_resolve_stream_enabled=True)
    assert "resolve_stream" not in recognition_speed.client_scan_settings(settings), "the shared helper is unchanged"
    source = (APP / "recognition.py").read_text()
    assert '"resolve_stream": bool(getattr(settings, "recognition_resolve_stream_enabled", False))' in source


# --- 2. The suggestion does not wait for the database --------------------------

@pytest.mark.asyncio
async def test_the_suggestion_is_sent_before_anything_is_stored(scanner, monkeypatch):  # noqa: F811
    gate = Gate(monkeypatch)
    kept = []
    monkeypatch.setattr(recognition, "schedule_scan_photo_keep",
                        lambda tasks, request, user, kept_values, result: kept.append(result["run"]["status"]))
    response = await open_stream(scanner)
    lines = response.body_iterator
    assert (await next_event(lines))["event"] == "reading"
    suggestion = await next_event(lines)
    assert suggestion["event"] == "suggestion" and suggestion["quick_match"]["candidate_snapshot"]["name"]

    # The seller has the suggestion; the database has not been written yet.
    await gate.reached.wait()
    run = next(iter(scanner.store.runs.values()))
    assert scanner.store.candidates == [] and run["status"] not in recognition.TERMINAL_STATUSES
    assert kept == [], "the photo is kept after the answer, not before"
    pending = asyncio.ensure_future(lines.__anext__())
    await asyncio.sleep(0)
    assert not pending.done(), "final waits for the stored run"

    gate.open.set()
    final = json.loads(await pending)
    assert final["event"] == "final" and final["ok"] is True
    assert final["result"]["run"]["status"] in recognition.TERMINAL_STATUSES and scanner.store.candidates
    assert final["result"]["run"]["provider_evidence"]["timings_ms"]["suggestion_sent"] >= 0
    await finish_background()
    assert kept == [final["result"]["run"]["status"]], "kept once, after final"


def test_the_outside_helper_and_the_writes_come_after_the_suggestion_in_the_scan():
    source = (APP / "recognition.py").read_text()
    told = source.index('_events("suggestion", resolved["candidates"])')
    assert told < source.index("await_cardsight(\n            cardsight_task"), "CardSight's wait cannot delay it"
    assert told < source.index("insert into tcg.recognition_candidates(")
    assert told < source.index("set status=$1,decision=$1,provider_evidence=$2::jsonb")
    assert source.index("reader.second(") < told, "a second reading is decided first: one suggestion a scan"
    assert source.count('_events("suggestion"') == 1 and source.count('_events("reading"') == 1


# --- 3. Cut connections and retries --------------------------------------------

@pytest.mark.asyncio
async def test_a_cut_stream_still_stores_the_run_and_a_retry_returns_it(scanner, monkeypatch):  # noqa: F811
    gate = Gate(monkeypatch)
    response = await open_stream(scanner)
    lines = response.body_iterator
    await next_event(lines); await next_event(lines)          # reading, suggestion
    await gate.reached.wait()

    # While it is still running, the same photo gets the existing "in progress" answer.
    with pytest.raises(HTTPException) as busy:
        await scanner.run()
    assert busy.value.status_code == 409 and "already in progress" in busy.value.detail
    with pytest.raises(HTTPException) as busy_stream:
        await open_stream(scanner)
    assert busy_stream.value.status_code == 409

    await lines.aclose()                                       # the phone lost its connection
    gate.open.set()
    await finish_background()
    run = next(iter(scanner.store.runs.values()))
    assert run["status"] in recognition.TERMINAL_STATUSES and scanner.store.candidates, "stored without a listener"

    # The retry (either endpoint) is the stored run: no second reading, no second row.
    again = await scanner.run()
    replay = await events_of(await open_stream(scanner))
    assert [event["event"] for event in replay] == ["final"]
    assert str(again["run"]["id"]) == str(run["id"]) == replay[0]["run_id"]
    assert scanner.vision_calls == 1 and len(scanner.store.runs) == 1
    assert len({item["candidate_key"] for item in scanner.store.candidates}) == len(scanner.store.candidates)


@pytest.mark.asyncio
async def test_a_stream_dropped_before_its_first_line_also_finishes(scanner, monkeypatch):  # noqa: F811
    started, release = asyncio.Event(), asyncio.Event()
    original = scanner.observation

    class Vision:
        def __init__(self, **options):
            pass

        async def observe_with_telemetry(self, image):
            started.set()
            await release.wait()
            scanner.vision_calls += 1
            return magic.RecognitionVisionResult(observation=original, telemetry=magic.RecognitionVisionTelemetry(
                request_ms=1.0, response_id="r", response_model="m", input_tokens=1, output_tokens=1,
                total_tokens=2, cached_input_tokens=0, reasoning_tokens=0))

    monkeypatch.setattr(recognition, "OpenAIRecognitionVisionClient", Vision)
    request = asyncio.ensure_future(open_stream(scanner))
    await started.wait()
    request.cancel()                                           # the client went away mid-reading
    with pytest.raises(asyncio.CancelledError):
        await request
    release.set()
    await finish_background()
    run = next(iter(scanner.store.runs.values()))
    assert run["status"] in recognition.TERMINAL_STATUSES and scanner.vision_calls == 1


# --- 4. Failures ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_failure_after_the_suggestion_still_ends_with_a_plain_final(scanner, monkeypatch):  # noqa: F811
    gate = Gate(monkeypatch, fail=RuntimeError("connection reset by peer: secret-dsn"))
    gate.open.set()
    events = await events_of(await open_stream(scanner))
    assert [event["event"] for event in events] == ["reading", "suggestion", "final"]
    final = events[-1]
    run_id = str(next(iter(scanner.store.runs)))
    assert final == {"event": "final", "ok": False, "run_id": run_id, "reason": stream.FAILED_AFTER_START, "retry": True}
    assert "secret-dsn" not in json.dumps(events) and "result" not in final
    await finish_background()


@pytest.mark.asyncio
async def test_an_http_refusal_after_the_suggestion_gives_its_own_words(scanner):  # noqa: F811
    scanner.owner_switch_after = 1                              # the owner changes before the result is stored
    events = await events_of(await open_stream(scanner))
    assert [event["event"] for event in events] == ["reading", "suggestion", "final"]
    assert events[-1]["ok"] is False and events[-1]["reason"] == "Owner context changed during recognition"
    assert scanner.store.candidates == []
    await finish_background()


@pytest.mark.asyncio
async def test_refusals_before_anything_is_sent_are_the_same_http_errors_as_resolve(scanner, monkeypatch):  # noqa: F811
    # Not an image.
    with pytest.raises(HTTPException) as bad:
        await open_stream(scanner, image="data:image/png;base64," + "A" * 200)
    with pytest.raises(HTTPException) as old_bad:
        await scanner.run(image="data:image/png;base64," + "A" * 200)
    assert (bad.value.status_code, bad.value.detail) == (old_bad.value.status_code, old_bad.value.detail) and bad.value.status_code == 422

    # Too many of this seller's scans at once: nothing read, same 429 and Retry-After.
    @asynccontextmanager
    async def full(user_id, cap):
        raise recognition.ScanSlotsFull()
        yield

    monkeypatch.setattr(recognition, "user_scan_slot", full)
    with pytest.raises(HTTPException) as busy:
        await open_stream(scanner)
    with pytest.raises(HTTPException) as old_busy:
        await scanner.run()
    assert (busy.value.status_code, busy.value.detail, busy.value.headers) == (
        old_busy.value.status_code, old_busy.value.detail, old_busy.value.headers) == (
        429, "Too many scans are being read at once. This one will start in a moment.", {"Retry-After": "2"})
    assert scanner.vision_calls == 0 and scanner.store.runs == {}
    await finish_background()


@pytest.mark.asyncio
async def test_a_scan_that_outlasts_the_resolve_deadline_answers_and_frees_its_slot(scanner, monkeypatch):  # noqa: F811
    from app.request_deadlines import DEADLINES, REQUEST_TOO_SLOW
    assert stream.SCAN_DEADLINE_SECONDS == DEADLINES[("POST", "/api/v1/recognition/resolve")] == 55
    limits_seen = []

    def deadline(seconds):
        assert seconds == 55
        limits_seen.append(asyncio.timeout(seconds))
        return limits_seen[-1]

    def time_is_up():
        limits_seen[-1].reschedule(asyncio.get_running_loop().time())

    monkeypatch.setattr(stream, "_deadline", deadline)
    gate = Gate(monkeypatch)                                    # the database never answers
    response = await open_stream(scanner)
    lines = response.body_iterator
    assert [(await next_event(lines))["event"], (await next_event(lines))["event"]] == ["reading", "suggestion"]
    await gate.reached.wait()
    time_is_up()
    final = await next_event(lines)
    assert final["ok"] is False and final["reason"] == REQUEST_TOO_SLOW and final["retry"] is True
    await finish_background()
    assert recognition_speed.scans_in_flight(USER.user_id) == 0, "the reading slot is free again"

    # Lost before anything was read: the same 504 the middleware gives /resolve (it maps TimeoutError).
    started, never = asyncio.Event(), asyncio.Event()

    class Vision:
        def __init__(self, **options):
            pass

        async def observe_with_telemetry(self, image):
            started.set()
            await never.wait()

    monkeypatch.setattr(recognition, "OpenAIRecognitionVisionClient", Vision)
    request = asyncio.ensure_future(open_stream(scanner, image=photo(90)))
    await started.wait()
    time_is_up()
    with pytest.raises(TimeoutError):
        await request
    await finish_background()
    assert recognition_speed.scans_in_flight(USER.user_id) == 0
    source = (APP / "main.py").read_text()
    assert "except TimeoutError:" in source and '"detail": REQUEST_TOO_SLOW' in source


@pytest.mark.asyncio
async def test_not_configured_and_switched_off(scanner, monkeypatch):  # noqa: F811
    settings = recognition.get_settings()
    settings.recognition_resolve_stream_enabled = False
    monkeypatch.setattr(recognition, "get_settings", lambda: settings)
    with pytest.raises(HTTPException) as off:
        await open_stream(scanner)
    assert off.value.status_code == 404, "the scanner then uses /resolve"
    settings.recognition_resolve_stream_enabled = True
    settings.openai_api_key = ""
    with pytest.raises(HTTPException) as unset:
        await open_stream(scanner)
    assert (unset.value.status_code, unset.value.detail) == (409, "Recognition vision is not configured yet")
    await finish_background()


@pytest.mark.asyncio
async def test_a_reader_limit_is_a_final_line_with_the_failed_run_and_the_sellers_sentence(scanner, monkeypatch):  # noqa: F811
    failing_scanner(scanner, monkeypatch, RecognitionVisionError(
        "internal", status_code=429, code=limits.QUOTA_EXHAUSTED))
    events = await events_of(await open_stream(scanner))
    assert [event["event"] for event in events] == ["final"], "nothing was read, so nothing is suggested"
    run = events[0]["result"]["run"]
    assert events[0]["ok"] is True, "the scan answered: its run says FAILED, as /resolve does"
    assert (run["status"], run["error_code"], run["error_detail"]) == ("FAILED", limits.QUOTA_EXHAUSTED, limits.SELLER_PAUSED)
    await finish_background()


# --- 5. What may be suggested --------------------------------------------------

def candidate(name, number, *, rejected=False, score=0.5, **snapshot):
    return {"candidate_key": name, "hard_rejected": rejected, "score": score, "catalogue_id": None,
            "system_code": "ONE_PIECE_CARD_GAME", "provider": "cardtrader", "provider_id": "ref-" + name,
            "provider_language": "English",
            "candidate_snapshot": {"name": name, "card_number": number, "game": "One Piece", **snapshot}}


def test_a_hard_rejected_candidate_is_never_suggested():
    best_but_rejected = candidate("Rejected", "OP01-001", rejected=True, score=0.99)
    allowed = candidate("Nami", "OP01-016", score=0.6, image_url="https://images.example/nami.png")
    event = stream.suggestion_event([best_but_rejected, allowed])
    assert event["quick_match"]["candidate_snapshot"]["name"] == "Nami"
    assert event["quick_match"]["image_url"] == "https://images.example/nami.png"
    assert stream.suggestion_event([best_but_rejected]) is None
    assert stream.suggestion_event([]) is None and stream.suggestion_event(None) is None
    assert stream.suggestion_event([candidate("", "")]) is None, "nothing to show"


def test_the_first_suggested_is_the_first_the_result_lists():
    rows = [candidate("B", "OP01-002", score=0.7), candidate("A", "OP01-001", score=0.9), candidate("C", "OP01-003", score=0.8)]
    first = sorted(rows, key=recognition.candidate_display_order)[0]
    assert stream.suggestion_event(rows)["quick_match"]["candidate_snapshot"]["name"] == first["candidate_snapshot"]["name"]


@pytest.mark.parametrize("snapshot,picture", [
    ({"image_url": "https://images.example/a.png"}, "https://images.example/a.png"),
    ({"display_image_url": "https://cdn.example/d.png", "image_url": "https://images.example/a.png"}, "https://cdn.example/d.png"),
    ({"reference_image_url": "https://images.example/r.png"}, "https://images.example/r.png"),
    ({"image_url": "http://images.example/a.png"}, None),
    ({"image_url": "javascript:alert(1)"}, None),
    ({}, None),
])
def test_only_an_https_picture_is_sent(snapshot, picture):
    assert stream.suggestion_event([candidate("Nami", "OP01-016", **snapshot)])["quick_match"]["image_url"] == picture


@pytest.mark.asyncio
async def test_no_candidate_means_no_suggestion_line(scanner, monkeypatch):  # noqa: F811
    scanner.observation = scanner.observation.model_copy(update={
        "name_guess": "Zzzz Qqqq", "name_english_guess": "", "card_number": "999", "set_code": "ZZZ"})
    events = await events_of(await open_stream(scanner))
    assert [event["event"] for event in events] == ["reading", "final"]
    assert not any(not item["hard_rejected"] for item in events[-1]["result"]["candidates"])
    await finish_background()


@pytest.mark.asyncio
async def test_a_broken_progress_line_never_breaks_the_scan(scanner, monkeypatch):  # noqa: F811
    def broken(observation):
        raise ValueError("bad field")

    monkeypatch.setattr(stream, "reading_event", broken)
    events = await events_of(await open_stream(scanner))
    assert [event["event"] for event in events] == ["suggestion", "final"] and events[-1]["ok"] is True
    await finish_background()
