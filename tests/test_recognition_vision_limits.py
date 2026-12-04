"""Package 24-D part 3: an exhausted quota and a true rate limit are two things.

The real vision client talks to httpx.MockTransport through a gate whose clock
and sleep are fakes: no network, no waiting.
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException

from app import book_recognition, recognition, recognition_vision_limits as limits
from app.recognition_vision import OpenAIRecognitionVisionClient, RecognitionVisionError
from app.settings import Settings

import test_recognition_magic_scan_end_to_end as magic
from test_recognition_magic_scan_end_to_end import photo, scanner  # noqa: F401  (fixture)
from test_recognition_scan_speed import base_env
from test_recognition_vision_transport import observation_payload

SECRET_KEY = "sk-test-never-logged"
BODY_MARKER = "billing-details-never-logged"
QUOTA_BODY = {"error": {"message": "You exceeded your current quota. " + BODY_MARKER,
                        "type": "insufficient_quota", "param": None, "code": "insufficient_quota"}}
RATE_BODY = {"error": {"message": "Rate limit reached for requests. " + BODY_MARKER,
                       "type": "requests", "param": None, "code": "rate_limit_exceeded"}}


class Clock:
    def __init__(self):
        self.now, self.slept = 1_000.0, []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def gate(monkeypatch):
    clock = Clock()
    fresh = limits.VisionGate(clock=clock, sleep=clock.sleep)
    fresh.retry_seconds = 6.0
    fresh.time = clock
    fresh.alerts = []
    fresh.on_alert = lambda active: fresh.alerts.append(active) or True
    monkeypatch.setattr(limits, "GATE", fresh)
    return fresh


class Provider:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if answer == "ok":
            return httpx.Response(200, json={"id": "resp", "model": "m", "output_text": json.dumps(observation_payload()),
                                             "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}})
        status, body, headers = answer
        return httpx.Response(status, json=body, headers=headers or {})


def client_for(provider, **options):
    return OpenAIRecognitionVisionClient(
        api_key=SECRET_KEY, model="vision-model",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)), **options)


def rate(retry_after=None, body=RATE_BODY):
    return (429, body, {"Retry-After": str(retry_after)} if retry_after is not None else None)


QUOTA = (429, QUOTA_BODY, None)


# --- 1. Which 429 is it --------------------------------------------------------

@pytest.mark.parametrize("body,kind", [
    (QUOTA_BODY, limits.QUOTA_EXHAUSTED),
    ({"error": {"type": "insufficient_quota"}}, limits.QUOTA_EXHAUSTED),
    ({"error": {"code": "Insufficient_Quota "}}, limits.QUOTA_EXHAUSTED),
    (RATE_BODY, limits.RATE_LIMITED),
    ({"error": {"type": "tokens", "code": "rate_limit_exceeded"}}, limits.RATE_LIMITED),
    ({"error": {"message": "insufficient_quota"}}, limits.RATE_LIMITED),   # only the type and code words count
    ({"error": "insufficient_quota"}, limits.RATE_LIMITED),
    ({}, limits.RATE_LIMITED),
    ([], limits.RATE_LIMITED),
])
def test_a_429_is_quota_only_when_the_provider_says_so_by_name(body, kind):
    assert limits.classify_429(httpx.Response(429, json=body)) == kind


def test_an_unreadable_429_is_a_rate_limit_as_before():
    assert limits.classify_429(httpx.Response(429, content=b"<html>busy</html>")) == limits.RATE_LIMITED
    assert limits.classify_429(httpx.Response(429)) == limits.RATE_LIMITED


@pytest.mark.parametrize("headers,expected", [
    ({"Retry-After": "2"}, 2.0), ({"retry-after": "0.5"}, 0.5), ({"retry-after-ms": "250"}, 0.25),
    ({"retry-after-ms": "250", "Retry-After": "9"}, 0.25), ({}, None), ({"Retry-After": "soon"}, None),
    ({"Retry-After": "-1"}, None), ({"Retry-After": "3600"}, None),
    ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),
])
def test_the_providers_wait_is_used_only_when_it_is_a_usable_number(headers, expected):
    assert limits.retry_after_seconds(httpx.Response(429, headers=headers)) == expected


# --- 2. A true rate limit: wait, retry, inside the budget ----------------------

@pytest.mark.asyncio
async def test_a_rate_limit_is_retried_after_the_providers_wait_and_the_reading_succeeds(gate):
    provider = Provider(rate(2), "ok")
    result = await client_for(provider).observe_with_telemetry(photo())
    assert result.observation.card_number == "OP01-016"
    assert provider.calls == 2 and gate.time.slept == [2.0]
    assert gate.state() == {"in_flight_limit": None, "retries": 1, "quota_paused": False}
    assert gate.alerts == [False], "a success only ever closes an alert"


@pytest.mark.asyncio
async def test_without_a_retry_after_the_back_off_is_short_and_bounded(gate):
    provider = Provider(rate(), rate(), rate())
    with pytest.raises(RecognitionVisionError) as error:
        await client_for(provider).observe_with_telemetry(photo())
    assert provider.calls == 3 and gate.time.slept == [0.5, 1.0], "two retries, never more"
    assert (error.value.code, error.value.status_code, error.value.retryable) == (limits.RATE_LIMITED, 429, True)
    assert error.value.detail == "Recognition vision rate limit reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [7, 30])
async def test_a_wait_longer_than_the_budget_is_not_slept_through(gate, wait):
    provider = Provider(rate(wait), "ok")
    with pytest.raises(RecognitionVisionError) as error:
        await client_for(provider).observe_with_telemetry(photo())
    assert provider.calls == 1 and gate.time.slept == []
    assert (error.value.code, error.value.retry_after) == (limits.RATE_LIMITED, float(wait))


@pytest.mark.asyncio
async def test_the_budget_is_never_longer_than_the_requests_own_deadline(gate):
    provider = Provider(rate(3), "ok")
    with pytest.raises(RecognitionVisionError):
        await client_for(provider, timeout_seconds=2).observe_with_telemetry(photo())
    assert provider.calls == 1 and gate.time.slept == []
    # Waits add up against one budget: 3 s then 4 s does not fit 6 s.
    provider = Provider(rate(3), rate(4), "ok")
    with pytest.raises(RecognitionVisionError):
        await client_for(provider).observe_with_telemetry(photo())
    assert provider.calls == 2 and gate.time.slept == [3.0]


@pytest.mark.asyncio
async def test_with_no_budget_a_rate_limit_is_reported_at_once_exactly_as_before(gate):
    gate.retry_seconds = 0.0
    provider = Provider(rate(1), "ok")
    with pytest.raises(RecognitionVisionError) as error:
        await client_for(provider).observe_with_telemetry(photo())
    assert provider.calls == 1 and gate.time.slept == [] and gate.limit is None
    assert (error.value.detail, error.value.status_code, error.value.retryable) == (
        "Recognition vision rate limit reached", 429, True)


@pytest.mark.asyncio
async def test_switching_the_budget_off_lifts_a_lower_limit(gate):
    gate.limit, gate.retry_seconds = 1, 0.0
    provider = Provider("ok")
    await client_for(provider).observe_with_telemetry(photo())
    assert provider.calls == 1 and gate.limit is None


def test_the_retry_budget_setting(monkeypatch):
    base_env(monkeypatch)
    assert Settings.from_env().recognition_rate_limit_retry_seconds == 6
    assert Settings.from_env().recognition_resolve_stream_enabled is True
    monkeypatch.setenv("TCG_RECOGNITION_RATE_LIMIT_RETRY_SECONDS", "0")
    monkeypatch.setenv("TCG_RECOGNITION_RESOLVE_STREAM_ENABLED", "false")
    settings = Settings.from_env()
    assert settings.recognition_rate_limit_retry_seconds == 0 and settings.recognition_resolve_stream_enabled is False
    monkeypatch.setenv("TCG_RECOGNITION_RATE_LIMIT_RETRY_SECONDS", "45")
    with pytest.raises(RuntimeError, match="TCG_RECOGNITION_RATE_LIMIT_RETRY_SECONDS"):
        Settings.from_env()


def test_configure_reads_the_budget_and_binds_the_alert_once(gate):
    gate.on_alert = None
    limits.configure(SimpleNamespace(recognition_rate_limit_retry_seconds=4), None)
    assert gate.retry_seconds == 4.0 and gate.on_alert is None
    limits.configure(SimpleNamespace(), object())          # settings from before this package
    assert gate.retry_seconds == 0.0 and gate.on_alert is not None
    bound = gate.on_alert
    limits.configure(SimpleNamespace(recognition_rate_limit_retry_seconds="x"), object())
    assert gate.retry_seconds == 0.0 and gate.on_alert is bound


# --- 3. Fewer requests in flight after a rate limit ----------------------------

class Slow:
    """Provider requests the test finishes by hand."""

    def __init__(self):
        self.waiting: list[asyncio.Future] = []

    async def __call__(self):
        future = asyncio.get_running_loop().create_future()
        self.waiting.append(future)
        return await future


async def turn(times=5):
    for _ in range(times):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_rate_limit_halves_what_may_be_in_flight_and_successes_restore_it(gate):
    post = Slow()
    sends = [asyncio.create_task(gate.send(post, timeout_seconds=45)) for _ in range(4)]
    await turn()
    assert gate.in_flight == 4 and gate.limit is None and len(post.waiting) == 4

    post.waiting[0].set_result(httpx.Response(429, json=RATE_BODY, headers={"Retry-After": "0"}))
    await turn()
    assert gate.limit == 2, "half of the four that were in flight"
    assert gate.in_flight == 3 and len(post.waiting) == 4, "the refused request waits for a free place"
    late = asyncio.create_task(gate.send(post, timeout_seconds=45))
    await turn()
    assert len(post.waiting) == 4, "a new request also waits"

    ok = httpx.Response(200, json={})
    post.waiting[1].set_result(ok)
    await turn()
    assert gate.in_flight == 2 and len(post.waiting) == 4, "still at the limit"
    post.waiting[2].set_result(ok)
    await turn()
    # Two successes at a limit of two: one more may fly, and a waiter takes the place.
    assert gate.limit == 3 and len(post.waiting) == 6 and gate.in_flight == 3
    for future in post.waiting[3:]:
        future.set_result(ok)
    assert [response.status_code for response in await asyncio.gather(*sends, late)] == [200] * 5
    assert gate.limit is None, "back to the earlier level: no limit of its own"
    assert gate.in_flight == 0 and not gate.waiters


@pytest.mark.asyncio
async def test_a_request_that_cannot_get_a_place_inside_its_budget_is_a_rate_limit_not_a_hang(gate):
    post = Slow()
    first = asyncio.create_task(gate.send(post, timeout_seconds=45))
    await turn()
    gate.limit = 1
    gate.time.now += 10              # past any 6 s budget before it even starts waiting

    async def late():
        started = gate.clock()
        gate.clock = lambda: started if not gate.waiters and gate.in_flight < 1 else started + 10
        return await gate.send(post, timeout_seconds=45)

    with pytest.raises(limits.VisionLimit) as refused:
        await late()
    assert refused.value.kind == limits.RATE_LIMITED and len(post.waiting) == 1, "no provider request was made"
    post.waiting[0].set_result(httpx.Response(200, json={}))
    await first


# --- 4. An exhausted quota: no retry, pause, one alert, closed on success ------

@pytest.mark.asyncio
async def test_an_exhausted_quota_is_not_retried_and_later_requests_are_not_sent(gate):
    provider = Provider(QUOTA)
    client = client_for(provider)
    with pytest.raises(RecognitionVisionError) as error:
        await client.observe_with_telemetry(photo())
    assert provider.calls == 1 and gate.time.slept == [], "no retry, no waiting"
    assert (error.value.code, error.value.status_code, error.value.retryable) == (limits.QUOTA_EXHAUSTED, 429, False)
    assert limits.seller_message(error.value) == limits.SELLER_PAUSED
    assert gate.state()["quota_paused"] is True

    for _ in range(3):                                   # a retry storm reaches nobody
        with pytest.raises(RecognitionVisionError) as again:
            await client.observe_with_telemetry(photo())
        assert again.value.code == limits.QUOTA_EXHAUSTED
    assert provider.calls == 1

    gate.time.now += limits.QUOTA_PAUSE_SECONDS + 1     # one probe a minute
    with pytest.raises(RecognitionVisionError):
        await client.observe_with_telemetry(photo())
    assert provider.calls == 2
    with pytest.raises(RecognitionVisionError):
        await client.observe_with_telemetry(photo())
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_the_alert_is_raised_once_and_closed_by_the_next_success(gate):
    provider = Provider(QUOTA, QUOTA, "ok", "ok", QUOTA, "ok")
    client = client_for(provider)
    for _ in range(2):
        with pytest.raises(RecognitionVisionError):
            await client.observe_with_telemetry(photo())
        gate.time.now += limits.QUOTA_PAUSE_SECONDS + 1
    assert gate.alerts == [True], "two refusals, one alert"
    await client.observe_with_telemetry(photo())
    assert gate.alerts == [True, False] and gate.state()["quota_paused"] is False
    await client.observe_with_telemetry(photo())
    assert gate.alerts == [True, False], "nothing more while all is well"
    with pytest.raises(RecognitionVisionError):
        await client.observe_with_telemetry(photo())
    gate.time.now += limits.QUOTA_PAUSE_SECONDS + 1
    await client.observe_with_telemetry(photo())
    assert gate.alerts == [True, False, True, False], "a new outage is a new alert"


@pytest.mark.asyncio
async def test_after_a_restart_the_first_success_closes_an_alert_left_open(gate):
    client = client_for(Provider("ok"))
    await client.observe_with_telemetry(photo())
    await client.observe_with_telemetry(photo())
    assert gate.alerts == [False]


@pytest.mark.asyncio
async def test_an_alert_that_could_not_be_written_is_tried_again(gate):
    gate.on_alert = None                                  # nowhere to write yet
    client = client_for(Provider(QUOTA))
    with pytest.raises(RecognitionVisionError):
        await client.observe_with_telemetry(photo())
    assert gate.alert_open is None
    gate.on_alert = lambda active: gate.alerts.append(active) or True
    gate.time.now += limits.QUOTA_PAUSE_SECONDS + 1
    with pytest.raises(RecognitionVisionError):
        await client.observe_with_telemetry(photo())
    assert gate.alerts == [True]

    def broken(active):
        raise RuntimeError("alert store down")

    gate.on_alert, gate.alert_open = broken, None
    gate.time.now += limits.QUOTA_PAUSE_SECONDS + 1
    with pytest.raises(RecognitionVisionError) as error:  # the scan still gets its plain answer
        await client.observe_with_telemetry(photo())
    assert error.value.code == limits.QUOTA_EXHAUSTED


@pytest.mark.asyncio
async def test_other_failures_neither_pause_nor_alert(gate):
    for answer in [(500, {}, None), (400, {"error": {"type": "invalid_request_error"}}, None)]:
        with pytest.raises(RecognitionVisionError) as error:
            await client_for(Provider(answer)).observe_with_telemetry(photo())
        assert error.value.code is None and limits.seller_message(error.value) is None
    assert gate.alerts == [] and gate.state()["quota_paused"] is False


@pytest.mark.asyncio
async def test_neither_the_key_nor_the_providers_reply_is_logged(gate, caplog):
    caplog.set_level(logging.DEBUG)
    for provider in (Provider(QUOTA), Provider(rate(), rate(), rate())):
        with pytest.raises(RecognitionVisionError) as error:
            await client_for(provider).observe_with_telemetry(photo())
        assert BODY_MARKER not in error.value.detail and SECRET_KEY not in error.value.detail
        gate.time.now += limits.QUOTA_PAUSE_SECONDS + 1
    logged = caplog.text
    assert "RECOGNITION_VISION_QUOTA_EXHAUSTED" in logged and "RECOGNITION_VISION_RATE_LIMITED" in logged
    for forbidden in (SECRET_KEY, BODY_MARKER, "You exceeded", "data:image"):
        assert forbidden not in logged


# --- 5. The founder alert row --------------------------------------------------

@pytest.mark.asyncio
async def test_the_alert_is_one_action_required_item_raised_then_resolved(monkeypatch):
    from app import action_required, channel_alerts, db, settings as settings_module

    admin, actor, written = UUID(int=1), UUID(int=7), []

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id, **options):
        assert user_id == actor
        yield "connection"

    async def admin_owner(connection):
        return admin

    async def upsert(connection, **values):
        written.append(("OPEN", values))

    async def resolve(connection, **values):
        written.append(("RESOLVED", values))

    monkeypatch.setattr(db, "user_connection", user_connection)
    monkeypatch.setattr(channel_alerts, "_admin_owner", admin_owner)
    monkeypatch.setattr(action_required, "upsert_action_required", upsert)
    monkeypatch.setattr(action_required, "resolve_action_required", resolve)
    monkeypatch.setattr(settings_module, "get_settings",
                        lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(actor)))
    sink = limits.alert_sink(object())
    assert sink(True) is True and sink(True) is True and sink(False) is True
    await turn(10)
    (_, first), (_, second), (state, closed) = written
    assert first == second, "the same dedupe key: the table keeps one row however often it is raised"
    assert first["dedupe_key"] == limits.ALERT_DEDUPE_KEY and first["code"] == limits.ALERT_CODE
    assert (first["owner_id"], first["category"], first["severity"], first["entity_type"]) == (admin, "AUTOMATION", "HIGH", "OWNER")
    assert "quota" in first["title"].lower() and "closes itself" in first["recommended_action"]
    assert first["metadata"] == {"provider": "AI reader"}, "no key, no reply, no seller"
    assert state == "RESOLVED" and closed == {"owner_id": admin, "dedupe_key": limits.ALERT_DEDUPE_KEY, "actor_user_id": actor}

    # No system admin configured, or the store is down: logged, never raised.
    monkeypatch.setattr(settings_module, "get_settings", lambda: SimpleNamespace())
    await limits.write_alert(object(), True)

    async def down(connection):
        raise RuntimeError("database down")

    monkeypatch.setattr(channel_alerts, "_admin_owner", down)
    await limits.write_alert(object(), True, actor)
    assert len(written) == 3


def test_the_alert_sink_needs_a_running_loop():
    assert limits.alert_sink(object())(True) is False


# --- 6. What the seller is told, and what is kept ------------------------------

def test_the_seller_wording():
    assert limits.SELLER_PAUSED == ("Scanning is paused: our recognition service has reached its limit. "
                                    "Your photo is saved; try again shortly.")
    assert "could not complete" not in limits.SELLER_PAUSED and "could not complete" not in limits.SELLER_BUSY
    assert limits.seller_message(RecognitionVisionError("x", status_code=429, code=limits.RATE_LIMITED)) == limits.SELLER_BUSY
    assert limits.seller_message(RecognitionVisionError("x", status_code=429)) is None
    assert limits.error_code(RecognitionVisionError("x", code="SOMETHING_ELSE")) is None


def failing_scanner(scanner, monkeypatch, error):  # noqa: F811
    """The scan fixture with a reader that fails, and a recorder for the failed row."""
    calls = {"vision": 0}

    class Vision:
        def __init__(self, **options):
            pass

        async def observe_with_telemetry(self, image_data_url):
            calls["vision"] += 1
            raise error

    original = magic.Connection.execute

    async def execute(self, sql, *args):
        if "status='FAILED'" in sql and "error_code=$6" in sql:
            self.store.sql.append(sql)
            self.store.runs[args[2]].update(status="FAILED", decision="FAILED", error_code=args[5],
                                            error_detail=args[0], decision_reasons=json.loads(args[1]),
                                            provider_evidence=json.loads(args[4]))
            return
        return await original(self, sql, *args)

    monkeypatch.setattr(magic.Connection, "execute", execute)
    monkeypatch.setattr(recognition, "OpenAIRecognitionVisionClient", Vision)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("code,retryable,message", [
    (limits.QUOTA_EXHAUSTED, False, limits.SELLER_PAUSED),
    (limits.RATE_LIMITED, True, limits.SELLER_BUSY),
])
async def test_a_scan_stopped_by_a_limit_stores_its_code_and_the_sellers_sentence(scanner, monkeypatch, gate, code, retryable, message):  # noqa: F811
    calls = failing_scanner(scanner, monkeypatch, RecognitionVisionError(
        "internal words", status_code=429, retryable=retryable, code=code))
    result = await scanner.run()
    run = result["run"]
    assert calls["vision"] == 1
    assert (run["status"], run["error_code"], run["error_detail"]) == ("FAILED", code, message)
    assert run["decision_reasons"] == [message] and "internal words" not in json.dumps(run, default=str)
    assert run["provider_evidence"]["vision_error"] == {"http_status": 429, "retryable": retryable, "code": code}
    assert result["candidates"] == [], "nothing is suggested, selected or added from a failed scan"
    # The item is not lost: the same photo can be read again ("Retry this photo" sends force_refresh).
    again = await scanner.run(force_refresh=True)
    assert calls["vision"] == 2 and again["run"]["id"] != run["id"]
    assert len(scanner.store.runs) == 2, "the failed row stays as it was"


@pytest.mark.asyncio
async def test_any_other_reader_failure_keeps_its_old_code_and_words(scanner, monkeypatch, gate):  # noqa: F811
    failing_scanner(scanner, monkeypatch, RecognitionVisionError("Recognition vision request timed out", retryable=True))
    run = (await scanner.run())["run"]
    assert (run["error_code"], run["error_detail"]) == ("VISION_PROVIDER_ERROR", "Recognition vision request timed out")
    assert run["provider_evidence"]["vision_error"] == {"http_status": None, "retryable": True}


@pytest.mark.asyncio
async def test_a_scan_binds_the_retry_budget_and_the_alert(scanner, monkeypatch, gate):  # noqa: F811
    gate.on_alert, gate.retry_seconds = None, 0.0
    settings = recognition.get_settings()
    settings.recognition_rate_limit_retry_seconds = 6
    monkeypatch.setattr(recognition, "get_settings", lambda: settings)
    await scanner.run()
    assert gate.retry_seconds == 6.0 and gate.on_alert is not None


# --- 7. Books read through the same client and gate ----------------------------

@pytest.mark.asyncio
async def test_the_book_reader_goes_through_the_same_gate(gate):
    provider = Provider(QUOTA)
    reader = book_recognition.BookVisionClient(
        api_key=SECRET_KEY, model="vision-model",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)))
    with pytest.raises(RecognitionVisionError) as error:
        await reader.observe_with_telemetry([photo()])
    assert error.value.code == limits.QUOTA_EXHAUSTED and provider.calls == 1 and gate.alerts == [True]
    # The card reader is paused by the book reader's answer: one account, one quota.
    card_provider = Provider("ok")
    with pytest.raises(RecognitionVisionError) as card:
        await client_for(card_provider).observe_with_telemetry(photo())
    assert card.value.code == limits.QUOTA_EXHAUSTED and card_provider.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("code,message", [
    (limits.QUOTA_EXHAUSTED, limits.SELLER_PAUSED),
    (limits.RATE_LIMITED, limits.SELLER_BUSY),
    (None, "Book scan could not finish. Try again later or enter the details manually."),
])
async def test_a_book_scan_stopped_by_a_limit_says_so_and_stores_the_code(monkeypatch, gate, code, message):
    executed = []

    class Db:
        async def execute(self, sql, *args):
            executed.append((sql, args))

        async def fetchrow(self, sql, *args):
            return None

        async def fetchval(self, sql, *args):
            return 0 if "count(*)" in sql else UUID(int=5)

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id, **options):
        yield Db()

    class Reader:
        def __init__(self, **options):
            pass

        async def observe_with_telemetry(self, images):
            raise RecognitionVisionError("internal words", status_code=429 if code else 503, code=code)

    monkeypatch.setattr(book_recognition, "user_connection", user_connection)
    monkeypatch.setattr(book_recognition, "BookVisionClient", Reader)
    monkeypatch.setattr(book_recognition, "get_settings", lambda: SimpleNamespace(
        openai_api_key="k", recognition_model="m", recognition_max_image_bytes=10_000_000))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="book-1"))
    payload = book_recognition.BookScanRequest(images=[photo()])
    with pytest.raises(HTTPException) as refused:
        await book_recognition.recognize_book(payload, request, SimpleNamespace(user_id=UUID(int=11)),
                                              {"owner_id": UUID(int=101)})
    assert (refused.value.status_code, refused.value.detail) == (503, message)
    sql, args = next(item for item in executed if "status='FAILED'" in item[0])
    assert "error_code=$4" in sql
    assert args[3] == (code or "BOOK_VISION_ERROR")
    assert args[0] == (message if code else "internal words")


def test_every_reader_is_built_on_the_gated_client():
    """Card scans, graded slabs (the same scan) and books: one client class,
    one ``_post``. A new reader that posts by itself would skip the limits."""
    from pathlib import Path
    app = Path(recognition.__file__).parent
    assert issubclass(book_recognition.BookVisionClient, OpenAIRecognitionVisionClient)
    assert "_post" not in vars(book_recognition.BookVisionClient) and "_send" not in vars(book_recognition.BookVisionClient)
    source = (app / "recognition_vision.py").read_text()
    assert source.count("await self._post(body)") == 2 and source.count("self._send(body)") == 1
    assert "vision_limits.GATE.send(" in source
