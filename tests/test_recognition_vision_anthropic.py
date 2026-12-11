"""Claude card reader behind the provider seam (default stays OpenAI).

No network: the Anthropic SDK client is replaced by a fake stream that yields
the same event shapes and final message the SDK returns.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import recognition
from app.book_observation import BOOK_VISION_INSTRUCTIONS
from app.recognition_vision import (
    OBSERVATION_SCHEMA,
    VISION_INSTRUCTIONS,
    FailoverVisionClient,
    RecognitionVisionError,
    RecognitionVisionResult,
    RecognitionVisionTelemetry,
    observe_with_first_pass,
    vision_clients_from_settings,
    vision_configured,
    vision_model,
    vision_provider_label,
)
from app.recognition_vision_anthropic import (
    AnthropicBookVisionClient,
    AnthropicRecognitionVisionClient,
    _map_sdk_error,
    claude_output_schema,
)
from app.settings import Settings
from test_recognition_vision_transport import observation_payload

PHOTO = "data:image/png;base64," + "A" * 200
UNSUPPORTED = {"minimum", "maximum", "minLength", "maxLength", "maxItems", "multipleOf", "pattern"}


class FakeStream:
    def __init__(self, events, message):
        self._events = events
        self._message = message

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        async def gen():
            for event in self._events:
                yield event
        return gen()

    async def get_final_message(self):
        return self._message


class FakeSDK:
    def __init__(self, text=None, *, stop_reason="end_turn", error=None, usage=None):
        self.calls = []
        text = json.dumps(observation_payload()) if text is None else text
        half = len(text) // 2
        self._events = [
            SimpleNamespace(type="message_start"),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="thinking_delta", thinking="")),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=text[:half])),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=text[half:])),
        ]
        self._message = SimpleNamespace(
            id="msg_fixture", model="claude-sonnet-5-5", stop_reason=stop_reason,
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
            usage=usage or SimpleNamespace(
                input_tokens=1600, cache_read_input_tokens=2100, cache_creation_input_tokens=0,
                output_tokens=900, output_tokens_details=SimpleNamespace(thinking_tokens=300),
            ),
        )
        self._error = error
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **params):
        self.calls.append(params)
        if self._error is not None:
            raise self._error
        return FakeStream(self._events, self._message)


def reader(sdk, **options):
    return AnthropicRecognitionVisionClient(api_key="fixture-key", sdk_client=sdk, **options)


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


# --- Schema -------------------------------------------------------------------

def test_claude_schema_keeps_the_fields_and_drops_only_unsupported_keywords():
    schema = claude_output_schema(OBSERVATION_SCHEMA)
    assert schema["required"] == OBSERVATION_SCHEMA["required"]
    assert list(schema["properties"]) == list(OBSERVATION_SCHEMA["properties"])
    assert not any(UNSUPPORTED & set(node) for node in walk(schema))
    assert all(node.get("additionalProperties") is False for node in walk(schema) if node.get("type") == "object")
    assert schema["properties"]["image_quality"]["enum"] == ["GOOD", "FAIR", "POOR"]
    # The original (OpenAI) schema is untouched.
    assert OBSERVATION_SCHEMA["properties"]["name_confidence"]["maximum"] == 1


# --- Request shape: cached instructions first, photo after ----------------------

def test_request_puts_the_cached_instructions_first_and_the_photo_after():
    params = reader(FakeSDK()).request_params(PHOTO)
    assert params["system"] == [{"type": "text", "text": VISION_INSTRUCTIONS, "cache_control": {"type": "ephemeral"}}]
    content = params["messages"][0]["content"]
    assert content[0] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 200}}
    assert content[-1]["type"] == "text"
    assert params["output_config"]["format"]["type"] == "json_schema"
    assert "thinking" not in params and "effort" not in params["output_config"]
    assert "temperature" not in params and "top_p" not in params


def test_identical_photos_send_byte_identical_prefixes():
    sdk = FakeSDK()
    one, two = reader(sdk).request_params(PHOTO), reader(sdk).request_params(PHOTO)
    assert json.dumps(one["system"], sort_keys=True) == json.dumps(two["system"], sort_keys=True)


def test_thinking_off_uses_the_form_each_model_accepts():
    assert reader(FakeSDK(), model="claude-haiku-5-5", thinking="off").request_params(PHOTO)["thinking"] == {
        "type": "disabled"}
    assert reader(FakeSDK(), model="claude-sonnet-5-5", thinking="off").request_params(PHOTO)["thinking"] == {
        "type": "between_tools"}
    with pytest.raises(ValueError):
        reader(FakeSDK(), model="claude-opus-5-5", thinking="off")
    assert reader(FakeSDK(), effort="low").request_params(PHOTO)["output_config"]["effort"] == "low"
    with pytest.raises(ValueError):
        reader(FakeSDK(), effort="max")


def test_a_photo_that_is_not_a_data_url_is_refused_before_any_request():
    sdk = FakeSDK()
    with pytest.raises(RecognitionVisionError):
        asyncio.run(reader(sdk).observe_with_telemetry("https://example.test/a.jpg"))
    assert sdk.calls == []


# --- Reading and telemetry --------------------------------------------------------

def test_reading_returns_the_same_observation_and_the_token_split():
    result = asyncio.run(reader(FakeSDK()).observe_with_telemetry(PHOTO))
    assert result.observation.card_number == "OP01-016" and result.observation.name_guess == "Nami"
    t = result.telemetry
    assert (t.input_tokens, t.cached_input_tokens, t.cache_creation_input_tokens) == (3700, 2100, 0)
    assert (t.output_tokens, t.reasoning_tokens, t.total_tokens) == (900, 300, 4600)
    assert t.provider == "Anthropic" and t.response_model == "claude-sonnet-5-5"
    assert t.first_token_ms is not None and t.identity_fields_ms is not None
    assert t.first_token_ms <= t.identity_fields_ms <= t.request_ms
    data = t.to_dict()
    assert data["provider"] == "Anthropic" and data["settings"]["provider"] == "Anthropic"
    assert "fixture-key" not in json.dumps(data)


def test_openai_telemetry_dict_is_unchanged_by_the_new_fields():
    t = RecognitionVisionTelemetry(request_ms=1.0, response_id="r", response_model="m", input_tokens=1,
                                   output_tokens=1, total_tokens=2, cached_input_tokens=0, reasoning_tokens=0)
    assert set(t.to_dict()) == {"request_ms", "response_id", "response_model", "input_tokens", "output_tokens",
                                "total_tokens", "cached_input_tokens", "reasoning_tokens"}


def test_refusal_truncation_and_bad_json_fail_like_the_openai_reader():
    for sdk, detail in (
        (FakeSDK(stop_reason="refusal"), "declined"),
        (FakeSDK(stop_reason="max_tokens"), "schema validation"),
        (FakeSDK(text="not json"), "schema validation"),
        (FakeSDK(text="   "), "no structured observation"),
    ):
        with pytest.raises(RecognitionVisionError) as caught:
            asyncio.run(reader(sdk).observe_with_telemetry(PHOTO))
        assert detail in caught.value.detail
        assert caught.value.status_code is None


def test_book_reader_uses_the_book_instructions_and_schema():
    client = AnthropicBookVisionClient(api_key="k", sdk_client=FakeSDK())
    params = client.request_params([PHOTO, PHOTO])
    assert params["system"][0]["text"] == BOOK_VISION_INSTRUCTIONS
    assert [block["type"] for block in params["messages"][0]["content"]] == ["image", "image", "text"]
    assert "fields" in params["output_config"]["format"]["schema"]["properties"]


# --- Provider errors: limits are "busy", never "No match found" ---------------------

def sdk_error(name, status):
    anthropic = pytest.importorskip("anthropic")
    httpx2 = pytest.importorskip("httpx2")
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    if name == "APITimeoutError":
        return anthropic.APITimeoutError(request=request)
    if name == "APIConnectionError":
        return anthropic.APIConnectionError(request=request)
    return getattr(anthropic, name)(name, response=httpx2.Response(status, request=request), body=None)


@pytest.mark.parametrize("name,status,expected", [
    ("RateLimitError", 429, (429, True, "RATE_LIMITED")),
    ("EnforcedSpendLimitReachedError", 429, (429, False, "QUOTA_EXHAUSTED")),
    ("PaymentRequiredError", 402, (429, False, "QUOTA_EXHAUSTED")),
    ("OverloadedError", 529, (529, True, None)),
    ("InternalServerError", 500, (500, True, None)),
    ("AuthenticationError", 401, (401, False, None)),
    ("BadRequestError", 400, (400, False, None)),
    ("APITimeoutError", 0, (None, True, None)),
    ("APIConnectionError", 0, (None, True, None)),
])
def test_sdk_errors_map_to_the_readers_errors(name, status, expected):
    error = sdk_error(name, status)
    mapped = _map_sdk_error(error)
    assert (mapped.status_code, mapped.retryable, mapped.limit_kind) == expected
    with pytest.raises(RecognitionVisionError) as caught:
        asyncio.run(reader(FakeSDK(error=error)).observe_with_telemetry(PHOTO))
    assert caught.value.status_code == expected[0]


def test_a_bug_in_our_code_is_not_hidden_as_a_provider_error():
    with pytest.raises(KeyError):
        asyncio.run(reader(FakeSDK(error=KeyError("bug"))).observe_with_telemetry(PHOTO))


def test_a_provider_limit_ends_the_scan_as_busy_not_no_match():
    error = RecognitionVisionError("Recognition vision rate limit reached", status_code=429, retryable=True)
    error.limit_kind = "RATE_LIMITED"
    evidence = recognition._vision_terminal_evidence(timings_ms={}, pipeline_started=0.0, vision_error=error)
    assert evidence["vision_error"] == {"http_status": 429, "retryable": True}


# --- The seam ---------------------------------------------------------------------

def openai_factory(**options):
    return SimpleNamespace(provider="OpenAI", **options)


def test_default_provider_is_openai_exactly_as_today():
    settings = SimpleNamespace(openai_api_key="k", recognition_model="main", anthropic_api_key="a")
    primary, first = vision_clients_from_settings(settings, openai_factory)
    assert first is None and primary.provider == "OpenAI" and primary.model == "main"
    assert (vision_provider_label(settings), vision_model(settings), vision_configured(settings)) == (
        "OpenAI", "main", True)


def test_anthropic_provider_builds_the_claude_reader_without_the_openai_first_pass():
    settings = SimpleNamespace(
        openai_api_key="k", recognition_model="main", recognition_fast_model="fast",
        recognition_vision_provider="anthropic", anthropic_api_key="a",
        recognition_anthropic_model="claude-haiku-5-5", recognition_anthropic_effort="low",
        recognition_anthropic_thinking="off", recognition_anthropic_max_tokens=4000,
    )
    primary, first = vision_clients_from_settings(settings, openai_factory)
    assert first is None and isinstance(primary, AnthropicRecognitionVisionClient)
    assert primary.settings_snapshot() == {
        "provider": "Anthropic", "model": "claude-haiku-5-5", "max_output_tokens": 4000, "effort": "low",
        "thinking": "off", "timeout_seconds": 45.0, "instructions_cached": True}
    assert (vision_provider_label(settings), vision_model(settings)) == ("Anthropic", "claude-haiku-5-5")


def test_anthropic_without_its_key_is_not_configured():
    settings = SimpleNamespace(openai_api_key="k", recognition_model="main", recognition_vision_provider="anthropic",
                               anthropic_api_key=None)
    assert vision_configured(settings) is False


def test_fallback_is_off_by_default_and_needs_the_other_key():
    settings = SimpleNamespace(openai_api_key="k", recognition_model="main", anthropic_api_key="a")
    assert not isinstance(vision_clients_from_settings(settings, openai_factory)[0], FailoverVisionClient)
    settings.recognition_vision_fallback = True
    wrapped, _ = vision_clients_from_settings(settings, openai_factory)
    assert isinstance(wrapped, FailoverVisionClient) and isinstance(wrapped.fallback, AnthropicRecognitionVisionClient)
    settings.anthropic_api_key = None
    assert not isinstance(vision_clients_from_settings(settings, openai_factory)[0], FailoverVisionClient)


class Reader:
    def __init__(self, provider, error=None):
        self.provider, self.model, self.error, self.calls = provider, provider.lower(), error, 0

    def settings_snapshot(self):
        return {"provider": self.provider}

    async def observe_with_telemetry(self, image):
        self.calls += 1
        if self.error:
            raise self.error
        from app.recognition_vision import RecognitionObservation
        return RecognitionVisionResult(
            observation=RecognitionObservation.model_validate(observation_payload()),
            telemetry=RecognitionVisionTelemetry(1.0, "r", self.model, 1, 1, 2, 0, 0),
        )


def test_failover_answers_a_busy_provider_and_marks_the_run():
    busy = RecognitionVisionError("rate", status_code=429, retryable=True)
    busy.limit_kind = "RATE_LIMITED"
    main, spare = Reader("Anthropic", busy), Reader("OpenAI")
    result = asyncio.run(observe_with_first_pass(PHOTO, primary=FailoverVisionClient(main, spare)))
    assert (main.calls, spare.calls) == (1, 1)
    data = result.telemetry.to_dict()
    assert data["provider"] == "OpenAI"
    assert data["failover"] == {"from": "Anthropic", "from_model": "anthropic", "http_status": 429,
                                "limit_kind": "RATE_LIMITED", "to": "OpenAI"}
    assert data["settings"]["fallback"] == {"provider": "OpenAI"}


def test_failover_does_not_hide_a_rejected_photo():
    main, spare = Reader("Anthropic", RecognitionVisionError("rejected", status_code=400)), Reader("OpenAI")
    with pytest.raises(RecognitionVisionError):
        asyncio.run(FailoverVisionClient(main, spare).observe_with_telemetry(PHOTO))
    assert spare.calls == 0


# --- Settings -------------------------------------------------------------------------

PROVIDER_ENV = ("TCG_RECOGNITION_VISION_PROVIDER", "TCG_ANTHROPIC_API_KEY", "TCG_RECOGNITION_ANTHROPIC_MODEL",
                "TCG_RECOGNITION_ANTHROPIC_MAX_TOKENS", "TCG_RECOGNITION_ANTHROPIC_EFFORT",
                "TCG_RECOGNITION_ANTHROPIC_THINKING", "TCG_RECOGNITION_VISION_FALLBACK")


def base_env(monkeypatch):
    for name in PROVIDER_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://example")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.test/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")


def test_provider_settings_default_to_openai_with_no_fallback(monkeypatch):
    base_env(monkeypatch)
    settings = Settings.from_env()
    assert settings.recognition_vision_provider == "openai" and settings.recognition_vision_fallback is False
    assert settings.anthropic_api_key is None and settings.recognition_anthropic_thinking == "default"
    assert recognition._vision_settings_tag(settings) == ""


def test_provider_settings_read_their_variables_and_refuse_bad_values(monkeypatch):
    base_env(monkeypatch)
    for name, value in {"TCG_RECOGNITION_VISION_PROVIDER": "Anthropic", "TCG_ANTHROPIC_API_KEY": "fixture",
                        "TCG_RECOGNITION_ANTHROPIC_MODEL": "claude-haiku-5-5",
                        "TCG_RECOGNITION_ANTHROPIC_EFFORT": "low", "TCG_RECOGNITION_ANTHROPIC_THINKING": "off",
                        "TCG_RECOGNITION_VISION_FALLBACK": "true"}.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    assert (settings.recognition_vision_provider, settings.recognition_anthropic_model,
            settings.recognition_anthropic_effort, settings.recognition_vision_fallback) == (
        "anthropic", "claude-haiku-5-5", "low", True)
    # A Claude reading never replays an OpenAI reading of the same photo.
    assert recognition._vision_settings_tag(settings) == ":anthropic-6000-low-off"
    monkeypatch.setenv("TCG_RECOGNITION_VISION_PROVIDER", "gemini")
    with pytest.raises(RuntimeError):
        Settings.from_env()
