"""Task 17c: scan speed without changing what a scan decides.

No network and no AI provider: vision goes through httpx.MockTransport or a
fake client, TCGdex through a counting fake, the database through the
in-memory recorder of the Magic end-to-end test.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException

from app import recognition, recognition_images, recognition_speed
from app import tcgdex_client
from app import recognition_vision as vision_module
from app.recognition_engine import discover_provider_evidence
from app.recognition_vision import (
    OpenAIRecognitionVisionClient,
    RecognitionObservation,
    RecognitionVisionError,
    RecognitionVisionResult,
    RecognitionVisionTelemetry,
    first_pass_unsure_reasons,
    model_accepts_reasoning_effort,
    observe_with_first_pass,
    vision_clients_from_settings,
)
from app.settings import Settings

from test_recognition_magic_scan_end_to_end import scanner  # noqa: F401  (fixture)
from test_recognition_vision_transport import observation_payload

SPEED_ENV = (
    "TCG_RECOGNITION_IMAGE_DETAIL", "TCG_RECOGNITION_MAX_OUTPUT_TOKENS", "TCG_RECOGNITION_REASONING_EFFORT",
    "TCG_RECOGNITION_FAST_MODEL", "TCG_RECOGNITION_FAST_MODEL_TIMEOUT_SECONDS",
    "TCG_RECOGNITION_CLIENT_CONCURRENCY", "TCG_RECOGNITION_PER_USER_MAX_IN_FLIGHT",
    "TCG_RECOGNITION_DB_CONNECTIONS_PER_SCAN", "TCG_RECOGNITION_REFERENCE_DOWNLOADS_PER_SCAN",
    "TCG_RECOGNITION_QUICK_MATCH_ENABLED",
)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for name in SPEED_ENV:
        monkeypatch.delenv(name, raising=False)
    recognition_speed.reset_shared_hints()
    recognition_speed._IN_FLIGHT.clear()
    tcgdex_client.reset_tcgdex_cache()
    vision_module._REFUSED_REASONING.clear()
    yield
    recognition_speed.reset_shared_hints()
    recognition_speed._IN_FLIGHT.clear()
    tcgdex_client.reset_tcgdex_cache()


def base_env(monkeypatch):
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://example")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.test/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")


# --- 1. Settings: today's values are the defaults, bad values refused ------

def test_scan_speed_settings_default_to_todays_behaviour(monkeypatch):
    base_env(monkeypatch)
    settings = Settings.from_env()
    assert (settings.recognition_image_detail, settings.recognition_max_output_tokens) == ("high", 3000)
    assert settings.recognition_reasoning_effort is None and settings.recognition_fast_model is None
    assert settings.recognition_client_concurrency == 2
    assert settings.recognition_per_user_max_in_flight == 4
    assert settings.recognition_reference_downloads_per_scan == 24
    assert settings.recognition_db_connections_per_scan == 2
    assert settings.recognition_quick_match_enabled is True
    assert recognition._vision_settings_tag(settings) == "", "default idempotency keys are unchanged"


@pytest.mark.parametrize("name,value", [
    ("TCG_RECOGNITION_IMAGE_DETAIL", "ultra"),
    ("TCG_RECOGNITION_MAX_OUTPUT_TOKENS", "100"),
    ("TCG_RECOGNITION_MAX_OUTPUT_TOKENS", "lots"),
    ("TCG_RECOGNITION_REASONING_EFFORT", "maximum"),
    ("TCG_RECOGNITION_CLIENT_CONCURRENCY", "0"),
    ("TCG_RECOGNITION_CLIENT_CONCURRENCY", "7"),
    ("TCG_RECOGNITION_PER_USER_MAX_IN_FLIGHT", "13"),
    ("TCG_RECOGNITION_DB_CONNECTIONS_PER_SCAN", "0"),
    ("TCG_RECOGNITION_REFERENCE_DOWNLOADS_PER_SCAN", "49"),
    ("TCG_RECOGNITION_QUICK_MATCH_ENABLED", "maybe"),
])
def test_scan_speed_settings_refuse_bad_values(monkeypatch, name, value):
    base_env(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        Settings.from_env()


def test_scan_speed_settings_read_their_variables(monkeypatch):
    base_env(monkeypatch)
    for name, value in {"TCG_RECOGNITION_IMAGE_DETAIL": "LOW", "TCG_RECOGNITION_MAX_OUTPUT_TOKENS": "1500",
                        "TCG_RECOGNITION_REASONING_EFFORT": "low", "TCG_RECOGNITION_FAST_MODEL": "fast-model",
                        "TCG_RECOGNITION_CLIENT_CONCURRENCY": "4", "TCG_RECOGNITION_QUICK_MATCH_ENABLED": "false"}.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    assert (settings.recognition_image_detail, settings.recognition_max_output_tokens,
            settings.recognition_reasoning_effort, settings.recognition_fast_model) == ("low", 1500, "low", "fast-model")
    assert recognition_speed.client_scan_settings(settings) == {
        "max_concurrent_scans": 4, "per_user_max_in_flight": 4, "quick_match": False}
    assert recognition._vision_settings_tag(settings) == ":vlow-1500-low-fast-model"


def test_client_is_never_told_more_than_the_per_user_cap():
    settings = SimpleNamespace(recognition_client_concurrency=6, recognition_per_user_max_in_flight=3)
    assert recognition_speed.client_scan_settings(settings)["max_concurrent_scans"] == 3


# --- 2. The vision request ---------------------------------------------------

def _provider(captured: list, *, refuse_reasoning=False):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if refuse_reasoning and "reasoning" in body:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: reasoning"}})
        return httpx.Response(200, json={"id": "resp", "model": body["model"], "usage": {},
                                         "output_text": json.dumps(observation_payload())})
    return httpx.MockTransport(handler)


def _read(captured, **options):
    async def run():
        async with httpx.AsyncClient(transport=_provider(captured, refuse_reasoning=options.pop("refuse", False))) as http:
            client = OpenAIRecognitionVisionClient(api_key="k", http_client=http, **options)
            return await client.observe_with_telemetry("data:image/jpeg;base64,ZmFrZQ==")
    return asyncio.run(run())


def test_vision_settings_change_only_their_own_request_fields():
    default, tuned = [], []
    _read(default, model="gpt-5.6-sol")
    result = _read(tuned, model="gpt-5.6-sol", image_detail="low", max_output_tokens=1500, reasoning_effort="low")
    assert default[0]["input"][0]["content"][1]["detail"] == "high"
    assert default[0]["max_output_tokens"] == 3000 and "reasoning" not in default[0]
    assert tuned[0]["input"][0]["content"][1]["detail"] == "low"
    assert tuned[0]["max_output_tokens"] == 1500
    assert tuned[0]["reasoning"] == {"effort": "low"}
    same = lambda body: {k: v for k, v in body.items() if k not in {"max_output_tokens", "reasoning", "input"}}
    assert same(default[0]) == same(tuned[0]), "schema, model and storage are untouched"
    assert default[0]["input"][0]["content"][0] == tuned[0]["input"][0]["content"][0], "same instructions"
    settings = result.telemetry.to_dict()["settings"]
    assert settings == {"model": "gpt-5.6-sol", "image_detail": "low", "max_output_tokens": 1500,
                        "reasoning_effort_requested": "low", "reasoning_effort_sent": "low",
                        "reasoning_effort_rejected": False, "timeout_seconds": 45.0}


@pytest.mark.parametrize("model,accepts", [
    ("gpt-5.6-sol", True), ("gpt-5", True), ("gpt-5-mini", True), ("o4-mini", True), ("gpt-10.1", True),
    ("gpt-4.1", False), ("gpt-4o", False), ("gpt-5-chat-latest", False), ("vision-test", False), ("", False),
])
def test_reasoning_effort_is_only_sent_to_models_that_take_it(model, accepts):
    assert model_accepts_reasoning_effort(model) is accepts
    if model:
        captured = []
        _read(captured, model=model, reasoning_effort="low")
        assert ("reasoning" in captured[0]) is accepts


def test_a_refused_reasoning_setting_falls_back_to_todays_request_once():
    captured = []
    result = _read(captured, model="gpt-5.6-sol", reasoning_effort="minimal", refuse=True)
    assert len(captured) == 2 and "reasoning" in captured[0] and "reasoning" not in captured[1]
    assert result.observation.card_number == "OP01-016"
    settings = result.telemetry.settings
    assert settings["reasoning_effort_rejected"] is True and settings["reasoning_effort_sent"] is None
    # The next scan in this process does not send the refused setting again.
    again = []
    later = _read(again, model="gpt-5.6-sol", reasoning_effort="minimal", refuse=True)
    assert len(again) == 1 and "reasoning" not in again[0]
    assert later.telemetry.settings["reasoning_effort_rejected"] is True


def test_other_rejections_are_not_retried():
    def handler(request):
        return httpx.Response(400, json={})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = OpenAIRecognitionVisionClient(api_key="k", model="gpt-4.1", http_client=http, reasoning_effort="low")
            await client.observe_with_telemetry("data:image/jpeg;base64,ZmFrZQ==")
    with pytest.raises(RecognitionVisionError, match="rejected"):
        asyncio.run(run())


def test_invalid_vision_settings_are_refused_at_construction():
    for options in ({"image_detail": "ultra"}, {"reasoning_effort": "max"}, {"max_output_tokens": 0}):
        with pytest.raises(ValueError):
            OpenAIRecognitionVisionClient(api_key="k", model="m", **options)


# --- 3. Optional fast first pass -----------------------------------------------

def observation(**changes):
    return RecognitionObservation(**{**observation_payload(), "object_type": "CARD",
                                     "object_type_confidence": 0.99, **changes})


class FakeVision:
    def __init__(self, model, result=None, error=None, ms=100.0):
        self.model, self.result, self.error, self.ms, self.calls = model, result, error, ms, 0

    def settings_snapshot(self):
        return {"model": self.model}

    async def observe_with_telemetry(self, image):
        self.calls += 1
        if self.error:
            raise self.error
        return RecognitionVisionResult(observation=self.result, telemetry=RecognitionVisionTelemetry(
            request_ms=self.ms, response_id="r", response_model=self.model, input_tokens=1,
            output_tokens=1, total_tokens=2, cached_input_tokens=0, reasoning_tokens=0))


def test_without_a_fast_model_the_main_model_reads_every_photo():
    main = FakeVision("main", observation())
    result = asyncio.run(observe_with_first_pass("img", primary=main))
    assert main.calls == 1 and result.telemetry.settings == {"model": "main", "first_pass": None}


def test_a_sure_first_pass_is_used_and_the_main_model_is_not_called():
    main, fast = FakeVision("main", observation()), FakeVision("fast", observation(name_guess="Fast"), ms=3000)
    result = asyncio.run(observe_with_first_pass("img", primary=main, first_pass=fast))
    assert (main.calls, fast.calls) == (0, 1) and result.observation.name_guess == "Fast"
    assert result.telemetry.settings["model"] == "fast"
    assert result.telemetry.settings["first_pass"]["used"] is True


@pytest.mark.parametrize("changes,reason", [
    ({"card_number_confidence": 0.84}, "CARD_NUMBER_UNSURE"),
    ({"card_number": ""}, "CARD_NUMBER_UNSURE"),
    ({"game": "Unknown"}, "GAME_UNSURE"),
    ({"game_confidence": 0.89}, "GAME_UNSURE"),
    ({"language": "Unknown"}, "LANGUAGE_UNSURE"),
    ({"name_confidence": 0.5}, "NAME_UNSURE"),
    ({"object_type": "SEALED_PRODUCT"}, "OBJECT_NOT_A_CARD"),
    ({"object_type": "BOOK", "game": "Unknown"}, "OBJECT_NOT_A_CARD"),
    ({"object_type_confidence": 0.8}, "OBJECT_TYPE_UNSURE"),
    ({"image_quality": "POOR"}, "POOR_IMAGE"),
    ({"counterfeit_concerns": ["odd font"]}, "COUNTERFEIT_CONCERNS_NOTED"),
])
def test_an_unsure_first_pass_falls_back_to_the_main_model(changes, reason):
    assert reason in first_pass_unsure_reasons(observation(**changes))
    main = FakeVision("main", observation(name_guess="Main"), ms=15000)
    fast = FakeVision("fast", observation(**changes), ms=3000)
    result = asyncio.run(observe_with_first_pass("img", primary=main, first_pass=fast))
    assert (main.calls, fast.calls) == (1, 1) and result.observation.name_guess == "Main"
    settings = result.telemetry.settings
    assert settings["model"] == "main" and settings["first_pass"]["used"] is False
    assert reason in settings["first_pass"]["unsure_reasons"]
    assert result.telemetry.request_ms == 18000, "the seller waited for both calls"


def test_a_failed_first_pass_falls_back_and_a_failed_main_model_still_fails():
    fast = FakeVision("fast", error=RecognitionVisionError("timed out", retryable=True))
    main = FakeVision("main", observation(name_guess="Main"))
    result = asyncio.run(observe_with_first_pass("img", primary=main, first_pass=fast))
    assert result.observation.name_guess == "Main"
    assert result.telemetry.settings["first_pass"]["unsure_reasons"] == ["FIRST_PASS_ERROR"]
    broken = FakeVision("main", error=RecognitionVisionError("down", status_code=503, retryable=True))
    with pytest.raises(RecognitionVisionError):
        asyncio.run(observe_with_first_pass("img", primary=broken, first_pass=fast))


def test_clients_are_built_from_settings_with_todays_defaults_for_missing_fields():
    made = []
    factory = lambda **options: made.append(options) or SimpleNamespace(**options)
    primary, first = vision_clients_from_settings(
        SimpleNamespace(openai_api_key="k", recognition_model="main"), factory)
    assert first is None and made == [{"model": "main", "api_key": "k", "image_detail": "high",
                                       "max_output_tokens": 3000, "reasoning_effort": None}]
    made.clear()
    primary, first = vision_clients_from_settings(SimpleNamespace(
        openai_api_key="k", recognition_model="main", recognition_fast_model="fast",
        recognition_fast_model_timeout_seconds=12), factory)
    assert (primary.model, first.model, first.timeout_seconds) == ("main", "fast", 12.0)
    _, none = vision_clients_from_settings(SimpleNamespace(
        openai_api_key="k", recognition_model="main", recognition_fast_model="main"), factory)
    assert none is None, "a fast model equal to the main model is not a first pass"


# --- 4. Quick match ------------------------------------------------------------

def hint(catalogue, similarity, trust="VERIFIED"):
    return {"catalogue_id": catalogue, "similarity": similarity, "trust_level": trust, "system_code": "POKEMON"}


def test_a_strong_unique_verified_reference_match_is_a_quick_match():
    decision = recognition_speed.quick_match_from_hints([hint("a", 0.97), hint("b", 0.86)])
    assert decision["reason"] == "STRONG_UNIQUE_REFERENCE_MATCH"
    assert decision["match"]["catalogue_id"] == "a" and decision["match"]["runner_up_similarity"] == 0.86


@pytest.mark.parametrize("hints,reason", [
    ([], "NO_REFERENCE_MATCH"),
    ([hint("a", 0.93)], "TOP_MATCH_TOO_WEAK"),
    ([hint("a", 0.99, "PROVISIONAL")], "TOP_MATCH_NOT_VERIFIED"),
    ([hint("a", 0.97), hint("b", 0.90)], "NOT_UNIQUE"),
    ([hint("b", 0.96, "PROVISIONAL"), hint("a", 0.97)], "NOT_UNIQUE"),
])
def test_weak_unverified_or_shared_matches_are_not_quick_matches(hints, reason):
    decision = recognition_speed.quick_match_from_hints(hints)
    assert decision == {"match": None, "reason": reason}


def test_thresholds_are_the_documented_conservative_ones():
    assert recognition_speed.QUICK_MATCH_MIN_SIMILARITY == 0.94
    assert recognition_speed.QUICK_MATCH_MIN_MARGIN == 0.10
    assert recognition_speed.QUICK_MATCH_TRUST == "VERIFIED"


def test_the_quick_match_and_the_full_scan_share_one_hint_lookup():
    async def run():
        calls = []
        gate = asyncio.Event()

        async def loader():
            calls.append(1)
            await gate.wait()
            return [hint("a", 0.97)]

        first = asyncio.ensure_future(recognition_speed.shared_reference_hints(("u", "sha"), loader))
        second = asyncio.ensure_future(recognition_speed.shared_reference_hints(("u", "sha"), loader))
        await asyncio.sleep(0)
        gate.set()
        a, b = await asyncio.gather(first, second)
        assert a == b and len(calls) == 1
        again = await recognition_speed.shared_reference_hints(("u", "sha"), loader)
        assert again == a and len(calls) == 1
        other_user = await recognition_speed.shared_reference_hints(("v", "sha"), loader)
        assert len(calls) == 2 and other_user == a

        async def broken():
            raise RuntimeError("database away")
        with pytest.raises(RuntimeError):
            await recognition_speed.shared_reference_hints(("u", "other"), broken)
        assert ("u", "other") not in recognition_speed._HINT_CACHE, "failures are not kept"
    asyncio.run(run())


# --- 5. Limits: per-user scans, connections per scan, picture downloads --------

def test_per_user_scan_slots_refuse_beyond_the_cap_and_free_on_exit():
    async def run():
        async with recognition_speed.user_scan_slot("u", 2):
            async with recognition_speed.user_scan_slot("u", 2):
                with pytest.raises(recognition_speed.ScanSlotsFull):
                    async with recognition_speed.user_scan_slot("u", 2):
                        pass
                async with recognition_speed.user_scan_slot("other", 2):
                    pass
        assert recognition_speed.scans_in_flight("u") == 0
        with pytest.raises(ValueError):
            async with recognition_speed.user_scan_slot("u", 1):
                raise ValueError("scan failed")
        assert recognition_speed.scans_in_flight("u") == 0
    asyncio.run(run())


def test_one_scan_holds_at_most_its_connection_limit():
    async def run():
        state = {"open": 0, "peak": 0}

        @asynccontextmanager
        async def factory():
            state["open"] += 1
            state["peak"] = max(state["peak"], state["open"])
            try:
                yield object()
            finally:
                state["open"] -= 1

        connection = recognition_speed.limited_connections(factory, 2)

        async def lookup():
            async with connection():
                await asyncio.sleep(0.01)
        await asyncio.gather(*(lookup() for _ in range(5)))
        assert state == {"open": 0, "peak": 2}
    asyncio.run(run())


def test_reference_downloads_per_scan_are_capped_and_cache_hits_are_free(monkeypatch):
    downloads = []

    async def fake_download(url, **_):
        downloads.append(url)
        return (1, 2, 3)

    monkeypatch.setattr(recognition_images, "_reference_image_hashes_uncached", fake_download)
    recognition_images._REFERENCE_HASH_CACHE.clear()

    async def run():
        urls = [f"https://assets.tcgdex.net/en/x/{i}/high.webp" for i in range(4)]
        with recognition_images.reference_download_budget(2) as budget:
            results = [await recognition_images.reference_image_hashes(url) for url in urls]
            cached_again = await recognition_images.reference_image_hashes(urls[0])
        assert results == [(1, 2, 3), (1, 2, 3), None, None]
        assert cached_again == (1, 2, 3)
        assert budget.to_dict() == {"limit": 2, "downloads": 2, "refused": 2}
        # Outside a scan (other jobs) there is no budget at all.
        assert await recognition_images.reference_image_hashes(urls[3]) == (1, 2, 3)
    asyncio.run(run())
    assert len(downloads) == 3
    recognition_images._REFERENCE_HASH_CACHE.clear()


# --- 6. TCGdex: same evidence, fewer calls ---------------------------------------

class CountingTcgDex(tcgdex_client.TcgDexClient):
    SETS = [{"id": "sv01", "name": "Scarlet & Violet", "cardCount": {"official": 198}}]
    CARD = {"id": "sv01-025", "localId": "025", "name": "Pikachu", "rarity": "Common", "category": "Pokemon",
            "set": {"id": "sv01", "cardCount": {"official": 198}},
            "variants": {"normal": True, "reverse": True, "holo": False},
            "image": "https://assets.tcgdex.net/en/sv/sv01/025"}

    def __init__(self):
        super().__init__()
        self.requests = []

    async def _fetch_json(self, path, *, params=None):
        self.requests.append((path, tuple(sorted((params or {}).items()))))
        await asyncio.sleep(0)
        if path == "/en/sets":
            return [dict(item) for item in self.SETS]
        if path == "/en/sets/sv01/025":
            return json.loads(json.dumps(self.CARD))
        raise tcgdex_client.TcgDexApiError("TCGdex record was not found", status_code=404)


def pokemon(**changes):
    return observation(**{"game": "Pokemon", "language": "English", "name_guess": "Pikachu",
                          "set_name_guess": "Scarlet & Violet", "card_number": "025/198",
                          "finish_text": "", "finish_confidence": 0.0, **changes})


def test_tcgdex_finishes_give_the_same_evidence_with_fewer_calls(monkeypatch):
    async def run():
        # Before: no cache, one finish after another (the old behaviour).
        uncached = CountingTcgDex()
        monkeypatch.setattr(uncached, "_get_json", uncached._fetch_json)
        before = await discover_provider_evidence(pokemon(), tcgdex=uncached)
        tcgdex_client.reset_tcgdex_cache()
        cached = CountingTcgDex()
        after = await discover_provider_evidence(pokemon(), tcgdex=cached)
        return before, after, uncached.requests, cached.requests
    before, after, old_calls, new_calls = asyncio.run(run())
    assert after == before
    assert [item["finish_key"] for item in after["items"]] == ["normal", "reverse"]
    assert len(old_calls) == 6 and len(new_calls) == 2, (old_calls, new_calls)


def test_tcgdex_answers_are_kept_an_hour_and_errors_are_not_kept(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(tcgdex_client.time, "monotonic", lambda: clock[0])

    async def run():
        client = CountingTcgDex()
        await client._get_json("/en/sets", params={"name": "Scarlet & Violet"})
        await CountingTcgDex()._get_json("/en/sets", params={"name": "Scarlet & Violet"})
        assert len(client.requests) == 1, "a second scan (new client) reuses the answer"
        clock[0] += tcgdex_client.TCGDEX_CACHE_TTL_SECONDS + 1
        await client._get_json("/en/sets", params={"name": "Scarlet & Violet"})
        assert len(client.requests) == 2, "an hour later it asks again"
        for _ in range(2):
            with pytest.raises(tcgdex_client.TcgDexApiError):
                await client._get_json("/en/sets/none/1")
        assert len(client.requests) == 4, "a 404 is asked again next time"
        answer = await client._get_json("/en/sets", params={"name": "Scarlet & Violet"})
        answer[0]["name"] = "changed by a caller"
        again = await client._get_json("/en/sets", params={"name": "Scarlet & Violet"})
        assert again[0]["name"] == "Scarlet & Violet", "callers get their own copy"
    asyncio.run(run())


def test_tcgdex_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(tcgdex_client, "TCGDEX_CACHE_MAX_ENTRIES", 3)

    async def run():
        client = CountingTcgDex()
        for index in range(5):
            await client._get_json("/en/sets", params={"name": f"set {index}"})
        assert len(tcgdex_client._TCGDEX_CACHE) == 3
    asyncio.run(run())


def test_tcgdex_errors_for_one_finish_are_reported_as_before(monkeypatch):
    class Flaky(CountingTcgDex):
        async def _fetch_json(self, path, *, params=None):
            raise tcgdex_client.TcgDexApiError("TCGdex service is unavailable", status_code=503, retryable=True)

    result = asyncio.run(discover_provider_evidence(pokemon(), tcgdex=Flaky()))
    assert result["items"] == []
    assert result["errors"] == [{"provider": "TCGdex", "reason": "TCGdex service is unavailable", "retryable": True}] * 3


# --- 7. Through the real /resolve and /quick-match endpoint functions ---------

def _request(store):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                           state=SimpleNamespace(request_id="request-" + str(len(store.sql))))


@pytest.mark.asyncio
async def test_a_scan_records_its_vision_settings_downloads_and_connection_limit(scanner):  # noqa: F811
    result = await scanner.run()
    evidence = result["run"]["provider_evidence"]
    assert evidence["vision_telemetry"]["settings"] == {"model": None, "first_pass": None}
    assert evidence["reference_downloads"]["limit"] == 24
    assert evidence["db_connections_per_scan"] == 2


@pytest.mark.asyncio
async def test_a_scan_never_holds_more_than_its_connection_limit(scanner, monkeypatch):  # noqa: F811
    from test_recognition_magic_scan_end_to_end import Connection
    state = {"open": 0, "peak": 0}

    @asynccontextmanager
    async def counting(pool, user_id, request_id, **options):
        state["open"] += 1
        state["peak"] = max(state["peak"], state["open"])
        try:
            await asyncio.sleep(0)
            yield Connection(scanner.store)
        finally:
            state["open"] -= 1

    async def slow_lookup(*args, **kwargs):
        await asyncio.sleep(0.01)
        return []

    monkeypatch.setattr(recognition, "user_connection", counting)
    for name in ("discover_learning_candidate_hints", "reference_candidates", "discover_provider_reference_visual_hints"):
        monkeypatch.setattr(recognition, name, slow_lookup)
    result = await scanner.run()
    assert result["run"]["status"] == "NEEDS_REVIEW"
    assert state["peak"] == 2, "four lookups used to take four connections together"


@pytest.mark.asyncio
async def test_too_many_scans_for_one_seller_are_refused_before_any_work(scanner, monkeypatch):  # noqa: F811
    async with recognition_speed.user_scan_slot(UUID(int=11), 4):
        async with recognition_speed.user_scan_slot(UUID(int=11), 4):
            async with recognition_speed.user_scan_slot(UUID(int=11), 4):
                async with recognition_speed.user_scan_slot(UUID(int=11), 4):
                    with pytest.raises(HTTPException) as busy:
                        await scanner.run()
    assert busy.value.status_code == 429 and busy.value.headers == {"Retry-After": "2"}
    assert scanner.vision_calls == 0 and scanner.store.runs == {} and scanner.store.sql == []
    assert recognition_speed.scans_in_flight(UUID(int=11)) == 0
    await scanner.run()
    assert scanner.vision_calls == 1


@pytest.mark.asyncio
async def test_non_default_vision_settings_never_replay_a_reading_made_with_other_settings(scanner, monkeypatch):  # noqa: F811
    from test_recognition_magic_scan_end_to_end import photo
    image = photo()
    await scanner.run(image)
    defaults = recognition.get_settings()
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(
        **vars(defaults), recognition_image_detail="low"))
    await scanner.run(image)
    assert scanner.vision_calls == 2
    keys = sorted(run["idempotency_key"] for run in scanner.store.runs.values())
    assert keys[0].endswith(":vlow-3000-x-x") or keys[1].endswith(":vlow-3000-x-x")


def _quick_store(monkeypatch, hints, row):
    calls = {"hints": 0, "owner": 0, "rows": []}

    class Conn:
        async def fetchrow(self, sql, *args):
            calls["rows"].append(args)
            assert "from tcg.catalogue_products p" in sql and "where p.id=$1" in sql
            return row

    @asynccontextmanager
    async def connection(pool, user_id, request_id, **options):
        yield Conn()

    async def lookup(connection, hashes, **kwargs):
        calls["hints"] += 1
        return hints

    async def owner(connection):
        calls["owner"] += 1
        return {"id": UUID(int=101), "role": "OWNER"}

    monkeypatch.setattr(recognition, "user_connection", connection)
    monkeypatch.setattr(recognition, "discover_reference_candidate_hints", lookup)
    monkeypatch.setattr(recognition, "_owner", owner)
    return calls


@pytest.mark.asyncio
async def test_quick_match_endpoint_offers_a_strong_unique_match_as_checking_only(scanner, monkeypatch):  # noqa: F811
    from test_recognition_magic_scan_end_to_end import photo
    card = UUID(int=555)
    calls = _quick_store(monkeypatch, [hint(card, 0.98), hint(UUID(int=556), 0.70)],
                         {"game": "Pokemon", "name": "Pikachu", "set_name": "Base", "card_number": "58/102",
                          "variant": None, "rarity": "Common", "language": "English"})
    data = await recognition.recognition_quick_match(
        recognition.RecognitionQuickMatchRequest(image_data_url=photo()), _request(scanner.store), scanner_user())
    quick = data["quick_match"]
    assert quick["catalogue_id"] == str(card) and quick["state"] == "QUICK_MATCH_CHECKING"
    assert quick["confirmed"] is False and data["final"] is False
    assert quick["candidate_snapshot"]["name"] == "Pikachu"
    assert calls["owner"] == 1 and scanner.vision_calls == 0


@pytest.mark.asyncio
async def test_quick_match_endpoint_offers_nothing_for_a_weak_or_shared_match_or_when_off(scanner, monkeypatch):  # noqa: F811
    from test_recognition_magic_scan_end_to_end import photo
    calls = _quick_store(monkeypatch, [hint(UUID(int=1), 0.97), hint(UUID(int=2), 0.95)], None)
    data = await recognition.recognition_quick_match(
        recognition.RecognitionQuickMatchRequest(image_data_url=photo()), _request(scanner.store), scanner_user())
    assert data == {"quick_match": None, "reason": "NOT_UNIQUE", "final": False}
    assert calls["rows"] == [] and calls["owner"] == 1
    defaults = recognition.get_settings()
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(
        **vars(defaults), recognition_quick_match_enabled=False))
    off = await recognition.recognition_quick_match(
        recognition.RecognitionQuickMatchRequest(image_data_url=photo(shade=10)), _request(scanner.store), scanner_user())
    assert off == {"quick_match": None, "reason": "QUICK_MATCH_OFF", "final": False}
    assert calls["hints"] == 1


@pytest.mark.asyncio
async def test_a_quick_match_never_changes_the_full_scan_decision(scanner, monkeypatch):  # noqa: F811
    """The same photo, with and without a quick match first: identical result."""
    from test_recognition_magic_scan_end_to_end import photo
    image = photo()
    strong = [hint(UUID(int=999), 0.99)]

    async def hints(connection, hashes, **kwargs):
        return strong

    monkeypatch.setattr(recognition, "discover_reference_candidate_hints", hints)
    plain = await scanner.run(image)
    plain_run = {k: v for k, v in plain["run"].items() if k not in {"id", "idempotency_key", "provider_evidence"}}
    scanner.store.runs.clear(); scanner.store.candidates.clear()
    recognition_speed.reset_shared_hints()
    original = recognition.user_connection

    @asynccontextmanager
    async def connection(pool, user_id, request_id, **options):
        async with original(pool, user_id, request_id) as conn:
            async def fetchrow(sql, *args, _inner=conn.fetchrow):
                if "from tcg.catalogue_products p" in sql:
                    return {"game": "Magic: The Gathering", "name": "Other", "set_name": "x", "card_number": "1",
                            "variant": None, "rarity": None, "language": "English"}
                return await _inner(sql, *args)
            conn.fetchrow = fetchrow
            yield conn

    monkeypatch.setattr(recognition, "user_connection", connection)
    quick = await recognition.recognition_quick_match(
        recognition.RecognitionQuickMatchRequest(image_data_url=image), _request(scanner.store), scanner_user())
    assert quick["quick_match"]["catalogue_id"] == str(UUID(int=999))
    full = await scanner.run(image)
    full_run = {k: v for k, v in full["run"].items() if k not in {"id", "idempotency_key", "provider_evidence"}}
    assert full_run == plain_run, "the decision, flags and top card are exactly as without a quick match"
    assert full["run"]["top_catalogue_id"] != UUID(int=999)
    assert [c["candidate_key"] for c in full["candidates"]] == [c["candidate_key"] for c in plain["candidates"]]


def scanner_user():
    return SimpleNamespace(user_id=UUID(int=11))
