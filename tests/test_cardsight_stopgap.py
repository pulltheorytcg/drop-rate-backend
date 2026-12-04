"""CardSight live stopgap: client, failure handling, mapping, short-lived cache, provenance.

Everything runs against fakes (httpx.MockTransport, fake clocks, fake database
connections). No real CardSight call, no network.
"""
from __future__ import annotations

import asyncio
import io
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pathlib import Path
from PIL import Image

from app import cardsight as cs
from app import recognition_cardsight as rcs
from app.recognition_label_policy import (
    CARDSIGHT_ACCEPTED,
    CARDSIGHT_CORRECTED_BY_SEARCH,
    CARDSIGHT_UNRESOLVED,
    OUR_MODEL_SUGGESTION,
    OUR_REJECTION,
    OUR_SEARCH,
)

KEY = "k" * 32


def identify_body(*, number="064/084", name="Bronzong", language="en", confidence="High",
                  parallels=None, card_id="cs-1"):
    card = {"id": card_id, "name": name, "number": number, "setName": "Pitch Black",
            "releaseName": "Mega Evolution", "fields": [{"key": "CARD_LANGUAGE", "value": language}]}
    if parallels is not None:
        card["parallelSuggestions"] = parallels
    return {"success": True, "requestId": "req_1", "detectedCount": 1, "identifiedCount": 1,
            "detections": [{"confidence": confidence, "card": card, "zIndex": 0}]}


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def config(**overrides):
    values = dict(enabled=True, api_key=KEY, timeout_seconds=0.5, max_retries=1, retry_backoff_seconds=0.1,
                  requests_per_second=100.0, max_pacing_wait_seconds=1.0, breaker_failures=3,
                  breaker_cooldown_seconds=60.0, usage_check_seconds=900.0)
    values.update(overrides)
    return cs.CardSightConfig(**values)


WALL = {"now": 1_796_000_000.0}  # mid-November 2026, UTC


def client_for(handler, clock=None, events=None, known_usage=True):
    clock = clock or Clock()

    def on_event(code, active, metadata):
        if events is not None:
            events.append((code, active))

    client = cs.CardSightClient(transport=httpx.MockTransport(handler), clock=clock, sleep=clock.sleep,
                                on_event=on_event, wall=lambda: WALL["now"])
    if known_usage:
        # Usage already read this month: 0 of 5000 used. No usage check unless a test asks.
        client.allowance.used, client.allowance.limit = 0, 5000
        client.allowance.period = client._period()
        client.allowance.checked_at = clock.now
    return client


def jpeg(width=800, height=1000, exif=True):
    image = Image.new("RGB", (width, height), (200, 30, 30))
    out = io.BytesIO()
    if exif:
        data = Image.Exif()
        data[0x010F] = "PhoneMaker"  # Make
        data[0x8825] = {1: "N"}      # GPS IFD
        image.save(out, format="JPEG", exif=data.tobytes())
    else:
        image.save(out, format="JPEG")
    return out.getvalue()


# ---------------------------------------------------------------- client
@pytest.mark.asyncio
async def test_identify_sends_only_the_image_with_the_key_header_and_parses_the_answer():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(200, json=identify_body(parallels=[{"name": "Holo", "confidence": "Medium"}]))

    client = client_for(handler)
    outcome = await client.identify(b"\xff\xd8jpegbytes", "image/jpeg", config())
    assert outcome.status == "OK" and outcome.attempts == 1
    card = outcome.card
    assert (card.name, card.number, card.language_iso, card.confidence, card.parallel_name) == (
        "Bronzong", "064/084", "en", "High", "Holo")
    request = seen[0]
    assert request.method == "POST" and str(request.url) == "https://api.cardsight.ai/v1/identify/card"
    assert request.headers["X-API-Key"] == KEY
    body = request.content
    assert b'name="image"' in body and body.count(b"Content-Disposition") == 1  # nothing but the image
    assert b"owner" not in body.lower() and b"user" not in body.lower()
    assert "owner" not in str(request.url) and not request.url.query


@pytest.mark.asyncio
async def test_timeout_is_retried_once_then_falls_back():
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    client = client_for(handler)
    outcome = await client.identify(b"x", "image/jpeg", config())
    assert outcome.status == "FAILED" and outcome.reason == "TIMEOUT"
    assert len(calls) == 2 and outcome.attempts == 2


@pytest.mark.asyncio
async def test_429_with_short_retry_after_is_retried_and_succeeds():
    replies = [httpx.Response(429, headers={"Retry-After": "0.2"}, json={"error": "slow down", "code": "RATE"}),
               httpx.Response(200, json=identify_body())]
    clock = Clock()
    client = client_for(lambda request: replies.pop(0), clock)
    outcome = await client.identify(b"x", "image/jpeg", config())
    assert outcome.status == "OK" and outcome.attempts == 2 and 0.2 in clock.slept


@pytest.mark.asyncio
async def test_long_retry_after_is_respected_by_not_retrying():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "x", "code": "RATE"})

    outcome = await client_for(handler).identify(b"x", "image/jpeg", config())
    assert outcome.status == "FAILED" and len(calls) == 1


@pytest.mark.asyncio
async def test_5xx_twice_fails_and_401_is_not_retried():
    calls = []

    def server_error(request):
        calls.append(1)
        return httpx.Response(503, json={"error": "down", "code": "UNAVAILABLE"})

    outcome = await client_for(server_error).identify(b"x", "image/jpeg", config())
    assert outcome.status == "FAILED" and outcome.reason == "HTTP_503" and len(calls) == 2
    calls.clear()

    def unauthorized(request):
        calls.append(1)
        return httpx.Response(401, json={"error": "Invalid API Key", "code": "UNAUTHORIZED"})

    outcome = await client_for(unauthorized).identify(b"x", "image/jpeg", config())
    assert outcome.reason == "UNAUTHORIZED" and len(calls) == 1


@pytest.mark.asyncio
async def test_invalid_provider_data_is_no_suggestion_not_an_error():
    for body in ({"success": True, "detections": [{"confidence": "High", "card": {}}]},
                 {"success": True, "detections": "nope"},
                 {"success": False},
                 identify_body(confidence="Low")):
        outcome = await client_for(lambda request, body=body: httpx.Response(200, json=body)).identify(
            b"x", "image/jpeg", config())
        assert outcome.status in {"NO_CARD", "FAILED", "LOW_CONFIDENCE"} and outcome.card is None
    outcome = await client_for(lambda request: httpx.Response(200, content=b"<html>")).identify(
        b"x", "image/jpeg", config())
    assert outcome.status == "FAILED" and outcome.reason == "INVALID_JSON"


@pytest.mark.asyncio
async def test_switch_off_or_no_key_makes_no_call():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=identify_body())

    client = client_for(handler)
    off = await client.identify(b"x", "image/jpeg", config(enabled=False))
    nokey = await client.identify(b"x", "image/jpeg", config(api_key=None))
    assert (off.status, off.reason) == ("SKIPPED", "SWITCHED_OFF")
    assert (nokey.status, nokey.reason) == ("SKIPPED", "NO_API_KEY")
    assert calls == []


def test_config_defaults_off_and_reads_env(monkeypatch):
    for name in ("TCG_CARDSIGHT_ENABLED", "TCG_CARDSIGHT_API_KEY", "TCG_CARDSIGHT_GAMES"):
        monkeypatch.delenv(name, raising=False)
    default = cs.CardSightConfig.from_env()
    assert default.enabled is False and default.api_key is None and default.active is False
    assert default.games == ("Pokemon", "One Piece", "Magic: The Gathering")
    monkeypatch.setenv("TCG_CARDSIGHT_ENABLED", "true")
    assert cs.CardSightConfig.from_env().active is False  # still no key
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", KEY)
    monkeypatch.setenv("TCG_CARDSIGHT_GAMES", "pokemon, one piece")
    monkeypatch.setenv("TCG_CARDSIGHT_SUGGESTION_TTL_SECONDS", "999999")
    monkeypatch.setenv("TCG_CARDSIGHT_MAX_RETRIES", "5")
    configured = cs.CardSightConfig.from_env()
    assert configured.active and configured.games == ("Pokemon", "One Piece")
    assert configured.suggestion_ttl_seconds == 86400  # never kept past 24 hours
    assert configured.max_retries == 1                  # at most one quick retry
    monkeypatch.setenv("TCG_CARDSIGHT_ENABLED", "false")
    assert cs.CardSightConfig.from_env().active is False  # the master switch wins at once


# ---------------------------------------------------------------- breaker
@pytest.mark.asyncio
async def test_breaker_opens_after_n_failures_skips_then_probes_and_closes():
    clock, events = Clock(), []
    healthy = {"value": False}
    calls = []

    def handler(request):
        calls.append(1)
        if healthy["value"]:
            return httpx.Response(200, json=identify_body())
        return httpx.Response(500, json={"error": "x", "code": "E"})

    client = client_for(handler, clock, events)
    cfg = config(max_retries=0, breaker_failures=3, breaker_cooldown_seconds=60)
    for _ in range(3):
        assert (await client.identify(b"x", "image/jpeg", cfg)).status == "FAILED"
    assert client.breaker.state == "OPEN" and events == [(cs.EVENT_BREAKER_OPEN, True)]
    calls.clear()
    skipped = await client.identify(b"x", "image/jpeg", cfg)
    assert (skipped.status, skipped.reason) == ("SKIPPED", "BREAKER_OPEN") and calls == []
    clock.now += 61
    probe = await client.identify(b"x", "image/jpeg", cfg)          # half-open probe fails
    assert probe.status == "FAILED" and client.breaker.state == "OPEN" and len(calls) == 1
    assert events == [(cs.EVENT_BREAKER_OPEN, True)]                 # not raised twice
    clock.now += 61
    healthy["value"] = True
    assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"
    assert client.breaker.state == "CLOSED" and events[-1] == (cs.EVENT_BREAKER_OPEN, False)


# ---------------------------------------------------------------- pacing
@pytest.mark.asyncio
async def test_pacing_spaces_calls_and_skips_rather_than_queue_long():
    clock = Clock()
    client = client_for(lambda request: httpx.Response(200, json=identify_body()), clock)
    cfg = config(requests_per_second=2.0, max_pacing_wait_seconds=1.0)
    await client.identify(b"x", "image/jpeg", cfg)
    await client.identify(b"x", "image/jpeg", cfg)
    assert clock.slept == [0.5]  # second call waited 1/rps
    tight = config(requests_per_second=0.5, max_pacing_wait_seconds=0.2)
    pacer = cs.Pacer(clock, clock.sleep)
    assert await pacer.acquire(tight.requests_per_second, tight.max_pacing_wait_seconds) is True
    assert await pacer.acquire(tight.requests_per_second, tight.max_pacing_wait_seconds) is False
    clock.now += 2.0
    assert await pacer.acquire(tight.requests_per_second, tight.max_pacing_wait_seconds) is True


@pytest.mark.asyncio
async def test_a_paced_out_call_is_skipped_and_not_counted_as_a_failure():
    clock = Clock()
    client = client_for(lambda request: httpx.Response(200, json=identify_body()), clock)
    cfg = config(requests_per_second=0.1, max_pacing_wait_seconds=0.0)
    assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"
    skipped = await client.identify(b"x", "image/jpeg", cfg)
    assert (skipped.status, skipped.reason) == ("SKIPPED", "PACING") and client.breaker.failures == 0


# ---------------------------------------------------------------- allowance (default 5,000 included a month)
def ok_or_usage(usage):
    def handler(request):
        if request.url.path == "/v1/subscription/":
            return httpx.Response(200, json={"calls": usage["calls"]})
        return httpx.Response(200, json=identify_body())
    return handler


@pytest.mark.asyncio
async def test_pro_plan_defaults(monkeypatch):
    for name in ("TCG_CARDSIGHT_REQUESTS_PER_SECOND", "TCG_CARDSIGHT_MONTHLY_ALLOWANCE",
                 "TCG_CARDSIGHT_ALLOW_OVERAGE", "TCG_CARDSIGHT_ALERT_THRESHOLDS"):
        monkeypatch.delenv(name, raising=False)
    default = cs.CardSightConfig.from_env()
    assert default.requests_per_second == 5.0 and default.monthly_allowance == 5000
    assert default.allow_overage is False and default.alert_thresholds == (0.80, 0.95)


@pytest.mark.asyncio
async def test_alerts_at_80_and_95_percent_then_stop_when_included_calls_are_used():
    events, usage = [], {"calls": 3990}
    client = client_for(ok_or_usage(usage), events=events, known_usage=False)
    cfg = config()  # 5000 included, overage off
    await client.check_usage(cfg)
    assert client.allowance.used == 3990 and events == []
    assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"   # call 3991
    await client.identify(b"x", "image/jpeg", cfg)
    assert client.allowance.used == 3992
    for _ in range(8):
        await client.identify(b"x", "image/jpeg", cfg)                         # reaches 4000 = 80 %
    assert events == [("CARDSIGHT_ALLOWANCE_80", True)]
    client.allowance.used = 4749
    await client.identify(b"x", "image/jpeg", cfg)                             # 4750 = 95 %
    assert events[-1] == ("CARDSIGHT_ALLOWANCE_95", True)
    client.allowance.used = 4999
    assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"     # call 5000, still included
    assert events[-1] == (cs.EVENT_ALLOWANCE_EXHAUSTED, True)
    skipped = await client.identify(b"x", "image/jpeg", cfg)
    assert (skipped.status, skipped.reason) == ("SKIPPED", "INCLUDED_CALLS_USED")
    assert client.allowance.used == 5000                                       # no paid call made
    assert cs.EVENT_OVERAGE_STARTED not in [code for code, _ in events]


@pytest.mark.asyncio
async def test_new_month_resets_and_resolves_the_alerts():
    events, usage = [], {"calls": 5000}
    client = client_for(ok_or_usage(usage), events=events, known_usage=False)
    cfg = config()
    await client.check_usage(cfg)
    assert {code for code, active in events if active} == {
        "CARDSIGHT_ALLOWANCE_80", "CARDSIGHT_ALLOWANCE_95", cs.EVENT_ALLOWANCE_EXHAUSTED}
    assert (await client.identify(b"x", "image/jpeg", cfg)).reason == "INCLUDED_CALLS_USED"
    WALL["now"] += 20 * 86400        # into December: the plan resets on the 1st
    usage["calls"] = 0
    try:
        assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"
        resolved = {code for code, active in events if not active}
        assert {"CARDSIGHT_ALLOWANCE_80", "CARDSIGHT_ALLOWANCE_95", cs.EVENT_ALLOWANCE_EXHAUSTED} <= resolved
    finally:
        WALL["now"] -= 20 * 86400


@pytest.mark.asyncio
async def test_overage_allowed_raises_an_alert_as_soon_as_paid_calls_start():
    events, usage = [], {"calls": 4999}
    client = client_for(ok_or_usage(usage), events=events, known_usage=False)
    cfg = config(allow_overage=True)
    await client.check_usage(cfg)
    assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"     # 5000: included
    assert cs.EVENT_OVERAGE_STARTED not in [code for code, _ in events]
    assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"     # 5001: paid
    assert events[-1] == (cs.EVENT_OVERAGE_STARTED, True)
    assert cs.EVENT_ALLOWANCE_EXHAUSTED not in [code for code, _ in events]


@pytest.mark.asyncio
async def test_unknown_usage_pauses_cardsight_when_overage_is_off():
    events, calls = [], []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/subscription/":
            return httpx.Response(500, json={"error": "x", "code": "E"})
        return httpx.Response(200, json=identify_body())

    client = client_for(handler, events=events, known_usage=False)
    outcome = await client.identify(b"x", "image/jpeg", config())
    assert (outcome.status, outcome.reason) == ("SKIPPED", "USAGE_UNKNOWN")
    assert calls == ["/v1/subscription/"] and events == [(cs.EVENT_USAGE_UNKNOWN, True)]
    # With overage allowed there is no surprise-charge risk to guard; it counts from zero.
    assert (await client.identify(b"x", "image/jpeg", config(allow_overage=True))).status == "OK"


@pytest.mark.asyncio
async def test_cardsight_refusal_stops_calls_raises_and_resolves_the_alert():
    clock, events, calls = Clock(), [], []
    state = {"refuse": True}

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/subscription/":
            return httpx.Response(200, json={"calls": 10})
        if state["refuse"]:
            return httpx.Response(402, json={"error": "Monthly quota exceeded", "code": "QUOTA_EXCEEDED"})
        return httpx.Response(200, json=identify_body())

    client = client_for(handler, clock, events)
    cfg = config()
    outcome = await client.identify(b"x", "image/jpeg", cfg)
    assert outcome.status == "FAILED" and outcome.reason == "ALLOWANCE_402" and len(calls) == 1  # no retry
    assert events == [(cs.EVENT_ALLOWANCE_EXHAUSTED, True)] and client.breaker.failures == 0
    calls.clear()
    skipped = await client.identify(b"x", "image/jpeg", cfg)
    assert (skipped.status, skipped.reason) == ("SKIPPED", "ALLOWANCE_EXHAUSTED") and calls == []
    clock.now += cfg.usage_check_seconds + 1
    state["refuse"] = False
    assert (await client.identify(b"x", "image/jpeg", cfg)).status == "OK"
    assert (cs.EVENT_ALLOWANCE_EXHAUSTED, False) in events


@pytest.mark.asyncio
async def test_quota_words_on_403_or_429_also_count_as_refused():
    reply = httpx.Response(429, json={"error": "Monthly plan limit reached", "code": "LIMIT"})
    outcome = await client_for(lambda request: reply).identify(b"x", "image/jpeg", config())
    assert outcome.reason == "ALLOWANCE_429"


@pytest.mark.asyncio
async def test_usage_endpoint_count_is_never_below_our_own_count():
    usage = {"calls": 100}
    client = client_for(ok_or_usage(usage))
    client.allowance.used = 250
    await client.check_usage(config())
    assert client.allowance.used == 250 and client.allowance.limit == 5000
    usage["calls"] = 400
    await client.check_usage(config())
    assert client.allowance.used == 400 and client.allowance.remaining == 4600


@pytest.mark.asyncio
async def test_alert_writer_raises_and_resolves_founder_action_required(monkeypatch):
    import app.action_required as action_required
    import app.channel_alerts as channel_alerts
    import app.db as db

    owner, actor, written = uuid4(), uuid4(), []

    @asynccontextmanager
    async def connection(pool, user_id, request_id):
        yield SimpleNamespace()

    async def admin_owner(conn):
        return owner

    async def upsert(conn, **kwargs):
        written.append(("OPEN", kwargs["code"], kwargs["category"], kwargs["entity_type"], kwargs["dedupe_key"]))

    async def resolve(conn, **kwargs):
        written.append(("RESOLVED", kwargs["dedupe_key"]))

    monkeypatch.setattr(db, "user_connection", connection)
    monkeypatch.setattr(channel_alerts, "_admin_owner", admin_owner)
    monkeypatch.setattr(action_required, "upsert_action_required", upsert)
    monkeypatch.setattr(action_required, "resolve_action_required", resolve)
    await rcs._write_alert(object(), cs.EVENT_BREAKER_OPEN, True, {"reason": "HTTP_500"}, actor)
    await rcs._write_alert(object(), cs.EVENT_BREAKER_OPEN, False, {}, actor)
    assert written == [("OPEN", "CARDSIGHT_UNAVAILABLE", "AUTOMATION", "OWNER", "cardsight_unavailable:cardsight"),
                       ("RESOLVED", "cardsight_unavailable:cardsight")]


@pytest.mark.asyncio
async def test_alert_failure_never_breaks_anything(monkeypatch, caplog):
    import app.db as db

    @asynccontextmanager
    async def broken(pool, user_id, request_id):
        raise RuntimeError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(db, "user_connection", broken)
    await rcs._write_alert(object(), "CARDSIGHT_ALLOWANCE_80", True, {}, uuid4())
    assert "CARDSIGHT_ALERT_FAILED" in caplog.text


# ---------------------------------------------------------------- the image sent
def test_only_a_cropped_metadata_free_card_image_is_sent():
    original = jpeg(1600, 1200)
    assert b"PhoneMaker" in original
    cropped, mime = rcs.crop_card_image(original)
    assert mime == "image/jpeg" and b"PhoneMaker" not in cropped and b"Exif" not in cropped
    image = Image.open(io.BytesIO(cropped))
    assert max(image.size) <= rcs.CROP_MAX_SIDE
    assert abs(image.size[0] / image.size[1] - rcs.CARD_ASPECT * rcs.CROP_MARGIN) < 0.05


@pytest.mark.asyncio
async def test_identify_for_scan_is_none_when_off_or_game_not_covered(monkeypatch):
    calls = []

    class Spy:
        on_event = None

        async def identify(self, *args, **kwargs):
            calls.append(args)
            return cs.CardSightOutcome("OK")

    monkeypatch.setattr(rcs, "shared_client", lambda: Spy())
    observation = SimpleNamespace(object_type="CARD", game="Pokemon", language="English")
    monkeypatch.delenv("TCG_CARDSIGHT_ENABLED", raising=False)
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", KEY)
    assert await rcs.identify_for_scan(jpeg(), observation) is None
    monkeypatch.setenv("TCG_CARDSIGHT_ENABLED", "true")
    for other in (SimpleNamespace(object_type="CARD", game="Dragon Ball Super Fusion World"),
                  SimpleNamespace(object_type="CARD", game="Disney Lorcana"),
                  SimpleNamespace(object_type="SEALED_PRODUCT", game="Pokemon"),
                  SimpleNamespace(object_type="BOOK", game="Unknown")):
        assert await rcs.identify_for_scan(jpeg(), other) is None
    assert calls == []
    assert (await rcs.identify_for_scan(jpeg(), observation)).status == "OK" and len(calls) == 1


@pytest.mark.asyncio
async def test_unexpected_client_error_and_slow_answer_fall_back():
    async def boom():
        raise RuntimeError("bug")

    task = asyncio.create_task(boom())
    assert (await rcs.await_identify(task, 1.0)).status == "FAILED"

    async def slow():
        await asyncio.sleep(5)

    task = asyncio.create_task(slow())
    outcome = await rcs.await_identify(task, 0.01)
    assert outcome.reason == "SCAN_BUDGET"
    task.cancel()
    assert await rcs.await_identify(None, 1.0) is None


# ---------------------------------------------------------------- mapping
def catalogue(cid, name, number, language="English", variant="", key=None):
    return {"candidate_key": key or f"catalogue:{cid}", "source_kind": "CATALOGUE", "catalogue_id": cid,
            "hard_rejected": False, "candidate_snapshot": {"name": name, "card_number": number,
                                                            "language": language, "variant": variant}}


def provider_row(pid, name, number, language="English", finish=""):
    return {"candidate_key": f"provider:{pid}", "source_kind": "PROVIDER", "catalogue_id": None,
            "provider": "TCGdex", "provider_id": pid, "provider_language": language, "system_code": "POKEMON_TCG",
            "hard_rejected": False,
            "candidate_snapshot": {"name": name, "base_card_id": number, "language": language, "finish": finish}}


def card(**overrides):
    values = dict(card_id="cs-1", name="Bronzong", number="064/084", set_name="Pitch Black", release_name="",
                  language_iso="en", confidence="High")
    values.update(overrides)
    return cs.CardSightCard(**values)


OBS = SimpleNamespace(object_type="CARD", game="Pokemon", language="English")


def test_maps_to_the_one_matching_candidate_of_our_own():
    ours = [catalogue("c1", "Sandile", "064/094"), provider_row("me05-064", "Bronzong", "064/84"),
            catalogue("c3", "Bronzong", "059/096")]
    assert rcs.map_to_candidates(card(), OBS, ours)["provider_id"] == "me05-064"
    assert rcs.map_to_candidates(card(number="64"), OBS, ours)["provider_id"] == "me05-064"


def _ref(pid, name, number, set_name):
    return {"provider": "TCGdex", "provider_id": pid, "name": name, "base_card_id": number, "set_name": set_name,
            "set_id": pid.split("-")[0], "language": "English", "finish": None, "system_code": "POKEMON_TCG"}


def test_exact_name_and_release_beat_a_fuzzy_name_on_the_same_number():
    # Live check, 3 Dec 2026: CardSight answered Charizard V #19, set "Checklist",
    # release "Darkness Ablaze". "Charizard" 19/113 also passes the fuzzy name
    # gate (0.9), so the mapping used to give up with two survivors.
    rows = [_ref("bw11-19", "Charizard", "19/113", "Legendary Treasures"),
            _ref("swsh3-19", "Charizard V", "19/189", "Darkness Ablaze")]
    answer = card(name="Charizard V", number="19", set_name="Checklist", release_name="Darkness Ablaze")
    assert rcs.map_to_candidates(answer, OBS, [dict(r, hard_rejected=False, source_kind="PROVIDER") for r in rows]
                                 )["provider_id"] == "swsh3-19"

    async def lookup(connection, query):
        assert query.set_name_guess == "Darkness Ablaze"   # the release, not the "Checklist" sub-list
        return rows
    mapped = asyncio.run(rcs.map_to_reference(None, answer, OBS, lookup=lookup))
    assert mapped["provider_id"] == "swsh3-19"


def test_release_name_narrows_same_name_reprints_and_ambiguity_still_refuses():
    reprints = [_ref("sv01-19", "Pikachu", "19/198", "Scarlet & Violet"),
                _ref("sv02-19", "Pikachu", "19/193", "Paldea Evolved")]
    one = card(name="Pikachu", number="19", set_name="", release_name="Paldea Evolved")
    assert rcs.map_to_candidates(one, OBS, [dict(r, hard_rejected=False, source_kind="PROVIDER")
                                            for r in reprints])["provider_id"] == "sv02-19"
    unknown_set = card(name="Pikachu", number="19", set_name="", release_name="Some Other Set")
    assert rcs.map_to_candidates(unknown_set, OBS, [dict(r, hard_rejected=False, source_kind="PROVIDER")
                                                    for r in reprints]) is None


def test_set_total_name_and_language_conflicts_give_no_suggestion():
    ours = [catalogue("c1", "Bronzong", "064/094")]
    assert rcs.map_to_candidates(card(), OBS, ours) is None                       # set total differs
    assert rcs.map_to_candidates(card(name="Sandile", number="064/094"), OBS, ours) is None  # name differs
    japanese = [catalogue("c1", "Bronzong", "064/084", language="Japanese")]
    assert rcs.map_to_candidates(card(), OBS, japanese) is None                   # language differs
    rejected = [{**catalogue("c1", "Bronzong", "064/084"), "hard_rejected": True}]
    assert rcs.map_to_candidates(card(), OBS, rejected) is None                   # never a rejected row


def test_parallels_are_never_substituted():
    base = catalogue("b", "Kikunojo", "EB04-012", variant="")
    alt = catalogue("p", "Kikunojo", "EB04-012", variant="Parallel")
    one_piece = SimpleNamespace(object_type="CARD", game="One Piece", language="English")
    plain = card(name="Kikunojo", number="EB04-012")
    assert rcs.map_to_candidates(plain, one_piece, [base, alt])["catalogue_id"] == "b"
    parallel = card(name="Kikunojo", number="EB04-012", parallel_name="Parallel", parallel_confidence="High")
    assert rcs.map_to_candidates(parallel, one_piece, [base, alt])["catalogue_id"] == "p"
    assert rcs.map_to_candidates(parallel, one_piece, [base]) is None             # sure of a parallel; ours is base
    two_bases = [base, catalogue("b2", "Kikunojo", "EB04-012", variant="Normal")]
    assert rcs.map_to_candidates(plain, one_piece, two_bases) is None             # ambiguous


@pytest.mark.asyncio
async def test_reference_lookup_is_used_when_none_of_ours_match():
    seen = []

    async def lookup(connection, query):
        seen.append(query)
        return [{"provider": "TCGdex", "provider_id": "me05-064", "system_code": "POKEMON_TCG",
                 "language": "English", "name": "Bronzong", "base_card_id": "064/84", "set_id": "me05",
                 "set_name": "Pitch Black", "finish": "", "image_url": "https://assets.tcgdex.net/x.png"},
                {"provider": "TCGdex", "provider_id": "A2a-059", "system_code": "POKEMON_TCG",
                 "language": "English", "name": "Bronzong", "base_card_id": "059/096", "set_id": "A2a",
                 "set_name": "Triumphant Light", "finish": ""}]

    @asynccontextmanager
    async def connection():
        yield object()

    suggestion, marker = await rcs.build_suggestion(
        cs.CardSightOutcome("OK", card=card()), OBS, [catalogue("c1", "Sandile", "064/094")],
        owner_id="o1", connection_factory=connection, config=config(), lookup=lookup)
    assert suggestion.provider_key == ("TCGdex", "POKEMON_TCG", "English", "me05-064")
    assert suggestion.reference["snapshot"]["name"] == "Bronzong"  # our reference row's text
    assert marker == {"provider": "CARDSIGHT", "consulted": True, "suggestion_shown": True}
    assert seen[0].card_number == "064/084" and seen[0].game == "Pokemon"
    payload = rcs.review_payload(suggestion, [])
    assert payload["candidate"]["reference_selection"]["provider_id"] == "me05-064"
    assert payload["auto_confirmed"] is False and payload["candidate"]["catalogue_id"] is None


@pytest.mark.asyncio
async def test_failures_and_mapping_errors_mean_our_own_suggestions_only():
    marker_keys = {"provider", "consulted", "suggestion_shown", "drop_reason"}
    for outcome, reason in ((cs.CardSightOutcome("FAILED", "TIMEOUT"), "FAILED"),
                            (cs.CardSightOutcome("NO_CARD"), "NO_CARD"),
                            (cs.CardSightOutcome("LOW_CONFIDENCE"), "LOW_CONFIDENCE")):
        suggestion, marker = await rcs.build_suggestion(outcome, OBS, [], owner_id="o", config=config())
        assert suggestion is None and set(marker) - {"outcome_detail"} == marker_keys
        assert marker["suggestion_shown"] is False and marker.get("outcome_detail") == (outcome.reason or None)
        assert marker["drop_reason"] == reason
    skipped = await rcs.build_suggestion(cs.CardSightOutcome("SKIPPED", "BREAKER_OPEN"), OBS, [],
                                         owner_id="o", config=config())
    assert skipped[0] is None and skipped[1]["consulted"] is False
    assert await rcs.build_suggestion(None, OBS, [], owner_id="o") == (None, None)

    async def broken_lookup(connection, query):
        raise RuntimeError("db")

    @asynccontextmanager
    async def connection():
        yield object()

    suggestion, marker = await rcs.build_suggestion(
        cs.CardSightOutcome("OK", card=card()), OBS, [], owner_id="o", connection_factory=connection,
        config=config(), lookup=broken_lookup)
    assert suggestion is None and marker["suggestion_shown"] is False
    assert marker["drop_reason"] == "MAPPING_ERROR" and marker["candidates_drop_reason"] == "NO_NUMBER_MATCH"


@pytest.mark.asyncio
async def test_the_long_term_marker_never_holds_what_cardsight_said():
    ours = [catalogue("c1", "Bronzong", "064/084")]
    suggestion, marker = await rcs.build_suggestion(cs.CardSightOutcome("OK", card=card()), OBS, ours,
                                                    owner_id="o", config=config())
    text = json.dumps(marker)
    for said in ("Bronzong", "064", "cs-1", "Pitch Black", "High", "en"):
        assert said not in text.replace("CARDSIGHT", "")
    assert suggestion.candidate_key == "catalogue:c1" and suggestion.catalogue_id == "c1"
    # The review shows OUR candidate, by id; CardSight's own text is not passed on.
    shown = rcs.review_payload(suggestion, [{**ours[0], "id": "cand-9"}])
    assert shown == {"provider": "CARDSIGHT", "label": "Suggested by CardSight", "confidence": "High",
                     "auto_confirmed": False, "candidate_id": "cand-9"}


# ---------------------------------------------------------------- short-lived cache
def test_suggestions_expire_are_purged_and_are_owner_scoped():
    clock = Clock()
    cache = rcs.SuggestionCache(clock=clock)
    cache.put("run-1", rcs.Suggestion(owner_id="o1", expires_at=clock.now + 3600, confidence="High",
                                      catalogue_id="c1"))
    assert cache.get("run-1", "o2") is None and cache.get("run-1", "o1").catalogue_id == "c1"
    clock.now += 3601
    assert cache.purge() == 1 and cache.entries == {}


@pytest.mark.asyncio
async def test_scheduled_purge_removes_everything_older_than_24_hours(monkeypatch):
    clock = Clock()
    cache = rcs.SuggestionCache(clock=clock)
    monkeypatch.setenv("TCG_CARDSIGHT_SUGGESTION_TTL_SECONDS", "999999")
    ttl = cs.CardSightConfig.from_env().suggestion_ttl_seconds
    cache.put("run-1", rcs.Suggestion(owner_id="o", expires_at=clock.now + ttl, confidence="High"))
    clock.now += 24 * 3600

    async def stop(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(rcs.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await rcs.run_suggestion_purge_loop(cache)
    assert cache.entries == {}
    assert rcs.PURGE_LOOP_SECONDS <= 3600


def test_purge_loop_is_started_with_the_app():
    from pathlib import Path
    main = (Path(__file__).resolve().parents[1] / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert "run_suggestion_purge_loop()" in main


# ---------------------------------------------------------------- provenance
class ProvenanceConnection:
    def __init__(self, profile_match=False):
        self.profile_match = profile_match
        self.queries = []

    async def fetchval(self, sql, *args):
        self.queries.append(sql)
        return self.profile_match


def evidence(shown=True, consulted=True):
    return {"items": [], "assist": {"provider": "CARDSIGHT", "consulted": consulted, "suggestion_shown": shown}}


@pytest.mark.asyncio
async def test_provenance_classes():
    clock = Clock()
    cache = rcs.SuggestionCache(clock=clock)
    run, owner = "run-1", "owner-1"
    cache.put(run, rcs.Suggestion(owner_id=owner, expires_at=clock.now + 60, confidence="High", catalogue_id="c1"))
    decide = lambda outcome, selected, ev=evidence(), conn=None: rcs.decide_provenance(  # noqa: E731
        conn or ProvenanceConnection(), run_id=run, owner_id=owner, outcome=outcome,
        selected_catalogue_id=selected, provider_evidence=ev, cache=cache)
    assert await decide("CORRECTED_TO_CANDIDATE", "c1") == (CARDSIGHT_ACCEPTED, "CARDSIGHT")
    assert await decide("CORRECTED_BY_SEARCH", "c1") == (CARDSIGHT_ACCEPTED, "CARDSIGHT")
    assert await decide("CORRECTED_BY_SEARCH", "c9") == (CARDSIGHT_CORRECTED_BY_SEARCH, "CARDSIGHT")
    assert await decide("CONFIRMED_TOP", "c9") == (OUR_MODEL_SUGGESTION, "CARDSIGHT")
    assert await decide("REJECTED_ALL", None) == (OUR_REJECTION, "CARDSIGHT")
    # No CardSight on the scan, or consulted without a suggestion: our own classes.
    assert await decide("CORRECTED_BY_SEARCH", "c1", {"items": []}) == (OUR_SEARCH, None)
    assert await decide("CONFIRMED_TOP", "c1", None) == (OUR_MODEL_SUGGESTION, None)
    assert await decide("CONFIRMED_TOP", "c1", evidence(shown=False)) == (OUR_MODEL_SUGGESTION, "CARDSIGHT")
    assert await decide("CONFIRMED_TOP", "c1", json.dumps(evidence(shown=False))) == (OUR_MODEL_SUGGESTION, "CARDSIGHT")
    # Suggestion shown but expired (or another process): fail closed.
    clock.now += 61
    assert await decide("CONFIRMED_TOP", "c9") == (CARDSIGHT_UNRESOLVED, "CARDSIGHT")


@pytest.mark.asyncio
async def test_reference_suggestion_accepted_through_the_reference_step_is_cardsight_accepted():
    cache = rcs.SuggestionCache()
    cache.put("r", rcs.Suggestion(owner_id="o", expires_at=cache.clock() + 60, confidence="High",
                                  provider_key=("TCGdex", "POKEMON_TCG", "English", "me05-064"),
                                  reference={"snapshot": {}}))
    conn = ProvenanceConnection(profile_match=True)
    assert await rcs.decide_provenance(conn, run_id="r", owner_id="o", outcome="CORRECTED_BY_SEARCH",
                                       selected_catalogue_id="new-card", provider_evidence=evidence(),
                                       cache=cache) == (CARDSIGHT_ACCEPTED, "CARDSIGHT")
    assert "HUMAN_SELECTED_REFERENCE" in conn.queries[0] and "provider_catalogue_mappings" in conn.queries[0]

    class Broken:
        async def fetchval(self, *args):
            raise RuntimeError("db")

    assert await rcs.decide_provenance(Broken(), run_id="r", owner_id="o", outcome="CORRECTED_BY_SEARCH",
                                       selected_catalogue_id="x", provider_evidence=evidence(),
                                       cache=cache) == (CARDSIGHT_UNRESOLVED, "CARDSIGHT")


# ---------------------------------------------------------------- capability check
class CapabilityConnection:
    def __init__(self, value=True, fail=False):
        self.value, self.fail, self.calls = value, fail, 0

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql):
        self.calls += 1
        if self.fail:
            raise RuntimeError("denied")
        return self.value


@pytest.mark.asyncio
async def test_provenance_capability_fails_closed_and_is_cached():
    rcs.reset_provenance_capability()
    broken = CapabilityConnection(fail=True)
    assert await rcs.provenance_ready(broken) is False
    assert await rcs.provenance_ready(broken) is False and broken.calls == 1
    rcs.reset_provenance_capability()
    ready = CapabilityConnection(True)
    assert await rcs.provenance_ready(ready) is True and await rcs.provenance_ready(ready) is True
    assert ready.calls == 1
    rcs.reset_provenance_capability()


# ---------------------------------------------------------------- founder check routes
def founder_route_world(monkeypatch, handler, events=None):
    from app import recognition_cardsight_api as api

    admins = []

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield SimpleNamespace()

    async def admin(conn):
        admins.append(conn)

    async def ready(conn):
        return True

    client = client_for(handler, events=events)
    monkeypatch.setattr(api, "user_connection", connection)
    monkeypatch.setattr(api, "require_platform_admin", admin)
    monkeypatch.setattr(api, "provenance_ready", ready)
    monkeypatch.setattr(api, "shared_client", lambda: client)
    monkeypatch.setattr(api, "get_settings", lambda: SimpleNamespace(recognition_max_image_bytes=8_000_000))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    return api, admins, request, client


@pytest.mark.asyncio
async def test_health_reports_connection_usage_and_breaker_without_the_key(monkeypatch):
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", KEY)
    monkeypatch.delenv("TCG_CARDSIGHT_ENABLED", raising=False)
    paths = []

    def handler(request):
        paths.append((request.method, request.url.path))
        if request.url.path == "/health/auth":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"calls": 120})

    api, admins, request, _ = founder_route_world(monkeypatch, handler)
    report = await api.cardsight_health(request, SimpleNamespace(user_id=uuid4()))
    assert admins and paths == [("GET", "/health/auth"), ("GET", "/v1/subscription/")]  # no identify call
    assert report["enabled"] is False and report["key_present"] is True and report["active"] is False
    assert report["reachable"] is True and report["key_accepted"] is True
    assert report["usage"]["calls_used"] == 120 and report["usage"]["monthly_allowance"] == 5000
    assert report["breaker"]["state"] == "CLOSED"
    assert KEY not in json.dumps(report)


@pytest.mark.asyncio
async def test_health_with_a_rejected_key_or_no_network(monkeypatch):
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", KEY)
    api, _, request, _ = founder_route_world(
        monkeypatch, lambda request: httpx.Response(401, json={"error": "Invalid API Key", "code": "AUTH"}))
    report = await api.cardsight_health(request, SimpleNamespace(user_id=uuid4()))
    assert report["reachable"] is True and report["key_accepted"] is False and report["usage_read"] is False

    def down(request):
        raise httpx.ConnectError("no route", request=request)

    api, _, request, _ = founder_route_world(monkeypatch, down)
    report = await api.cardsight_health(request, SimpleNamespace(user_id=uuid4()))
    assert report["reachable"] is False and report["reason"] == "NETWORK"
    monkeypatch.delenv("TCG_CARDSIGHT_API_KEY")
    report = await api.cardsight_health(request, SimpleNamespace(user_id=uuid4()))
    assert report["key_present"] is False and report["reason"] == "NO_API_KEY"


def data_url(raw: bytes) -> str:
    import base64
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode()


@pytest.mark.asyncio
async def test_test_identify_shows_the_answer_and_mapping_and_stores_nothing(monkeypatch):
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", KEY)
    monkeypatch.delenv("TCG_CARDSIGHT_ENABLED", raising=False)
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=identify_body())

    api, admins, request, _ = founder_route_world(monkeypatch, handler)

    async def lookup(connection, card, observation):
        return {"provider": "TCGdex", "provider_id": "me05-064", "system_code": "POKEMON_TCG",
                "language": "English", "name": "Bronzong", "set_name": "Pitch Black", "base_card_id": "064/84"}

    monkeypatch.setattr(api, "map_to_reference", lookup)
    rcs.SUGGESTIONS.entries.clear()
    body = api.TestIdentifyRequest(confirm="CHECK_CARDSIGHT", image_data_url=data_url(jpeg()), game="Pokemon")
    report = await api.cardsight_test_identify(body, request, SimpleNamespace(user_id=uuid4()))
    assert admins and report["stored"] is False and report["status"] == "OK"
    assert report["cardsight"]["name"] == "Bronzong" and report["mapped_reference_printing"]["provider_id"] == "me05-064"
    assert rcs.SUGGESTIONS.entries == {}                       # no suggestion cache entry
    assert b"PhoneMaker" not in sent[0].content                # cropped, metadata-free image only
    source = (Path(__file__).resolve().parents[1] / "backend" / "app" / "recognition_cardsight_api.py").read_text(
        encoding="utf-8")
    code = source.split('"""', 2)[2].lower()
    for write in ("insert into", "update tcg", "suggestions.put", "recognition_feedback", "recognition_candidates"):
        assert write not in code


def test_test_identify_needs_the_confirm_word_and_a_covered_game():
    from pydantic import ValidationError
    from app import recognition_cardsight_api as api

    with pytest.raises(ValidationError):
        api.TestIdentifyRequest(confirm="yes", image_data_url="x" * 200)
