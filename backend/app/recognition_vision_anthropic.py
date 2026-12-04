"""Claude (Anthropic) card reader behind the same seam as the OpenAI reader.

Selected only when ``TCG_RECOGNITION_VISION_PROVIDER=anthropic``; the default
stays OpenAI. It reads the same photo with the same instructions and returns
the same ``RecognitionObservation`` (or ``BookObservation`` for the book
subclass), so every rule after the reading is unchanged.

Request shape (Messages API, official ``anthropic`` SDK):

* The fixed instructions are the system prompt, marked cacheable, and come
  first. The photo comes after them in the user turn, so repeat scans pay the
  cached price for the instructions and full price only for the photo.
* Structured output (``output_config.format``) holds the reply to the same
  JSON schema the OpenAI reader uses, minus the length and range keywords the
  Claude API does not accept. The existing repair step still clips lengths
  and ranges after parsing, exactly as for OpenAI.
* The reply is streamed. Nothing is shown early yet: streaming only lets the
  telemetry record when the first token arrived and when the identity fields
  (name, number, set, language) were complete, for the benchmark.

Failures raise ``RecognitionVisionError`` with the same status codes the
OpenAI reader uses: a provider rate limit or spend limit is 429 (scan busy,
never "No match found"), a provider outage 5xx, a timeout retryable.
The API key is read from settings only; it is never logged or recorded.
"""

from __future__ import annotations

import copy
import json
import logging
import time
from dataclasses import replace
from typing import Any, Mapping

from .book_observation import BOOK_VISION_INSTRUCTIONS, BookObservation
from .recognition_vision import (
    OBSERVATION_SCHEMA,
    VISION_INSTRUCTIONS,
    RecognitionObservation,
    RecognitionVisionError,
    RecognitionVisionResult,
    RecognitionVisionTelemetry,
    _repair_observation_payload,
)


logger = logging.getLogger(__name__)

PROVIDER = "Anthropic"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
ANTHROPIC_EFFORTS = ("low", "medium", "high")
# "default" leaves thinking as the model's own default. "off" turns it off in
# the way each model accepts: Haiku takes {"type": "disabled"} at effort high
# or below; Sonnet 5.5 refuses "disabled" and takes "between_tools" instead.
# Opus 5.5 cannot turn thinking off, so "off" is refused for it at start-up.
ANTHROPIC_THINKING = ("default", "off")
DEFAULT_MAX_TOKENS = 3000

# JSON Schema keywords the Claude structured-output grammar does not accept.
# The parsed reply is still clipped by _repair_observation_payload (cards) or
# validated by BookObservation (books), so dropping them loses no checks.
_UNSUPPORTED_SCHEMA_KEYWORDS = frozenset({
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern", "maxItems", "uniqueItems",
})
# The identity fields, in schema order. When the last of them has streamed,
# the screen could already show name, number, set and language.
_IDENTITY_FIELDS_DONE_MARKER = '"card_number_confidence"'
_USER_TEXT = "Read the collectible in this photo and return the structured object."


def claude_output_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """The same schema with the keywords Claude's structured output refuses removed."""

    def clean(node: Any) -> Any:
        if isinstance(node, Mapping):
            out: dict[str, Any] = {}
            for key, value in node.items():
                if key in _UNSUPPORTED_SCHEMA_KEYWORDS:
                    continue
                if key == "minItems" and isinstance(value, int) and value > 1:
                    continue
                if key in ("properties", "$defs", "definitions") and isinstance(value, Mapping):
                    out[key] = {name: clean(child) for name, child in value.items()}
                else:
                    out[key] = clean(value)
            return out
        if isinstance(node, list):
            return [clean(item) for item in node]
        return copy.deepcopy(node)

    return clean(schema)


def _image_block(data_url: str) -> dict[str, Any]:
    header, _, data = str(data_url).partition(",")
    if not header.startswith("data:") or ";base64" not in header or not data:
        raise RecognitionVisionError("Recognition vision photo is not a base64 data URL")
    media_type = header[5:].split(";", 1)[0].strip().casefold() or "image/jpeg"
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def _thinking_config(model: str, thinking: str) -> dict[str, Any] | None:
    if thinking != "off":
        return None
    name = model.casefold()
    if "opus" in name:
        raise ValueError("Thinking cannot be turned off on Claude Opus models")
    if "sonnet" in name:
        return {"type": "between_tools"}
    return {"type": "disabled"}


def _map_sdk_error(exc: Exception) -> RecognitionVisionError | None:
    """Translate an SDK error into the reader's error, or None if it is not one."""
    try:
        import anthropic
    except ImportError:  # pragma: no cover - the dependency is in requirements.txt
        return None
    spend_limits = tuple(
        cls for cls in (
            getattr(anthropic, "EnforcedSpendLimitReachedError", None),
            getattr(anthropic, "ContractSpendLimitReachedError", None),
            getattr(anthropic, "PaymentRequiredError", None),
        ) if isinstance(cls, type)
    )
    if spend_limits and isinstance(exc, spend_limits):
        error = RecognitionVisionError("Recognition vision quota reached", status_code=429, retryable=False)
        error.limit_kind = "QUOTA_EXHAUSTED"
        return error
    if isinstance(exc, anthropic.RateLimitError):
        error = RecognitionVisionError("Recognition vision rate limit reached", status_code=429, retryable=True)
        error.limit_kind = "RATE_LIMITED"
        return error
    if isinstance(exc, anthropic.APITimeoutError):
        return RecognitionVisionError("Recognition vision request timed out", retryable=True)
    if isinstance(exc, anthropic.APIConnectionError):
        return RecognitionVisionError("Recognition vision request failed", retryable=True)
    if isinstance(exc, anthropic.APIStatusError):
        status = int(getattr(exc, "status_code", 0) or 0)
        if status >= 500:
            return RecognitionVisionError(
                "Recognition vision provider is unavailable", status_code=status, retryable=True,
            )
        return RecognitionVisionError("Recognition vision request was rejected", status_code=status or None)
    return None


class AnthropicRecognitionVisionClient:
    """Same interface as ``OpenAIRecognitionVisionClient``: observe, observe_with_telemetry."""

    provider = PROVIDER
    instructions = VISION_INSTRUCTIONS
    observation_schema = OBSERVATION_SCHEMA
    max_output_tokens = DEFAULT_MAX_TOKENS
    # Cards only: the moment the identity fields finished streaming.
    identity_marker: str | None = _IDENTITY_FIELDS_DONE_MARKER

    def parse_observation(self, parsed: Mapping[str, Any]) -> Any:
        return RecognitionObservation.model_validate(_repair_observation_payload(parsed))

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        timeout_seconds: float = 45.0,
        max_output_tokens: int | None = None,
        effort: str | None = None,
        thinking: str = "default",
        sdk_client: Any | None = None,
        **_ignored: Any,
    ) -> None:
        # ``_ignored`` takes the OpenAI-only settings (image_detail,
        # reasoning_effort, http_client) that the shared builder passes, so the
        # two readers can be swapped without changing any caller.
        if not str(api_key or "").strip():
            raise ValueError("Anthropic API key is required")
        if not str(model or "").strip():
            raise ValueError("Recognition model is required")
        effort_value = str(effort or "").strip().casefold() or None
        if effort_value is not None and effort_value not in ANTHROPIC_EFFORTS:
            raise ValueError(f"effort must be one of {ANTHROPIC_EFFORTS}")
        thinking_value = str(thinking or "default").strip().casefold()
        if thinking_value not in ANTHROPIC_THINKING:
            raise ValueError(f"thinking must be one of {ANTHROPIC_THINKING}")
        tokens = self.max_output_tokens if max_output_tokens is None else int(max_output_tokens)
        if tokens < 1:
            raise ValueError("max_output_tokens must be positive")
        self._model = str(model).strip()
        self._effort = effort_value
        self._thinking_mode = thinking_value
        self._thinking = _thinking_config(self._model, thinking_value)
        self._max_tokens = tokens
        self._timeout_seconds = float(timeout_seconds)
        self._schema = claude_output_schema(self.observation_schema)
        self._sdk_client = sdk_client
        self._api_key = str(api_key).strip()

    @property
    def model(self) -> str:
        return self._model

    def settings_snapshot(self) -> dict[str, Any]:
        """The request settings, recorded with each reading (no secrets)."""
        return {
            "provider": PROVIDER,
            "model": self._model,
            "max_output_tokens": self._max_tokens,
            "effort": self._effort,
            "thinking": self._thinking_mode,
            "timeout_seconds": self._timeout_seconds,
            "instructions_cached": True,
        }

    def _client(self) -> Any:
        if self._sdk_client is None:
            import anthropic

            # No SDK retries: a failed read is reported at once (or handed to
            # the fallback reader), as with the OpenAI reader, instead of the
            # seller waiting through hidden retries.
            self._sdk_client = anthropic.AsyncAnthropic(
                api_key=self._api_key, timeout=self._timeout_seconds, max_retries=0,
            )
        return self._sdk_client

    def request_params(self, image_data_url: Any) -> dict[str, Any]:
        urls = image_data_url if isinstance(image_data_url, list) else [image_data_url]
        output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": self._schema}}
        if self._effort:
            output_config["effort"] = self._effort
        params: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            # Fixed, byte-identical prefix first, marked for caching.
            "system": [{"type": "text", "text": self.instructions, "cache_control": {"type": "ephemeral"}}],
            # The photo after the cached prefix.
            "messages": [{
                "role": "user",
                "content": [*[_image_block(url) for url in urls], {"type": "text", "text": _USER_TEXT}],
            }],
            "output_config": output_config,
        }
        if self._thinking is not None:
            params["thinking"] = self._thinking
        return params

    async def observe(self, image_data_url: Any) -> Any:
        result = await self.observe_with_telemetry(image_data_url)
        return result.observation

    async def observe_with_telemetry(self, image_data_url: Any) -> RecognitionVisionResult:
        params = self.request_params(image_data_url)
        started = time.perf_counter()
        first_token_ms: float | None = None
        identity_ms: float | None = None
        streamed = ""
        try:
            async with self._client().messages.stream(**params) as stream:
                async for event in stream:
                    if getattr(event, "type", None) != "content_block_delta":
                        continue
                    if first_token_ms is None:
                        first_token_ms = (time.perf_counter() - started) * 1000
                    delta = getattr(event, "delta", None)
                    if getattr(delta, "type", None) == "text_delta" and identity_ms is None and self.identity_marker:
                        streamed += getattr(delta, "text", "") or ""
                        if self.identity_marker in streamed:
                            identity_ms = (time.perf_counter() - started) * 1000
                message = await stream.get_final_message()
        except RecognitionVisionError:
            raise
        except Exception as exc:  # SDK errors are mapped; anything else is a bug and re-raised
            mapped = _map_sdk_error(exc)
            if mapped is None:
                raise
            logger.warning(
                "RECOGNITION_VISION_PROVIDER_ERROR provider=%s model=%s status=%s kind=%s",
                PROVIDER, self._model, mapped.status_code, getattr(mapped, "limit_kind", None),
            )
            raise mapped from exc
        request_ms = (time.perf_counter() - started) * 1000
        telemetry = self._telemetry(message, request_ms, first_token_ms, identity_ms)
        logger.info(
            "Recognition vision provider=%s request_ms=%s first_token_ms=%s model=%s input_tokens=%s "
            "cached_input_tokens=%s cache_write_tokens=%s output_tokens=%s thinking_tokens=%s",
            PROVIDER, telemetry.request_ms, telemetry.first_token_ms, telemetry.response_model,
            telemetry.input_tokens, telemetry.cached_input_tokens, telemetry.cache_creation_input_tokens,
            telemetry.output_tokens, telemetry.reasoning_tokens,
        )
        stop_reason = getattr(message, "stop_reason", None)
        if stop_reason == "refusal":
            raise RecognitionVisionError("Recognition vision provider declined this photo")
        if stop_reason == "max_tokens":
            raise RecognitionVisionError("Recognition vision response failed schema validation")
        text = "".join(
            getattr(block, "text", "") or ""
            for block in (getattr(message, "content", None) or [])
            if getattr(block, "type", None) == "text"
        )
        if not text.strip():
            raise RecognitionVisionError("Recognition vision returned no structured observation")
        try:
            parsed = json.loads(text)
            if not isinstance(parsed, Mapping):
                raise ValueError("structured observation must be an object")
            observation = self.parse_observation(parsed)
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning(
                "Recognition vision schema validation failed provider=%s response_id=%s error_type=%s",
                PROVIDER, telemetry.response_id, exc.__class__.__name__,
            )
            raise RecognitionVisionError("Recognition vision response failed schema validation") from exc
        return RecognitionVisionResult(observation=observation, telemetry=telemetry)

    def _telemetry(
        self, message: Any, request_ms: float, first_token_ms: float | None, identity_ms: float | None,
    ) -> RecognitionVisionTelemetry:
        usage = getattr(message, "usage", None)

        def count(name: str, source: Any = usage) -> int | None:
            value = getattr(source, name, None) if source is not None else None
            try:
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        uncached = count("input_tokens")
        cache_read = count("cache_read_input_tokens")
        cache_write = count("cache_creation_input_tokens")
        output = count("output_tokens")
        thinking = count("thinking_tokens", getattr(usage, "output_tokens_details", None))
        # input_tokens follows the OpenAI meaning (every input token, cached
        # ones included) so the two providers' readings compare directly.
        total_input = None if uncached is None else uncached + (cache_read or 0) + (cache_write or 0)
        return RecognitionVisionTelemetry(
            request_ms=round(float(request_ms), 2),
            response_id=str(getattr(message, "id", "") or "") or None,
            response_model=str(getattr(message, "model", "") or "") or None,
            input_tokens=total_input,
            output_tokens=output,
            total_tokens=None if total_input is None or output is None else total_input + output,
            cached_input_tokens=cache_read,
            reasoning_tokens=thinking,
            settings=self.settings_snapshot(),
            provider=PROVIDER,
            cache_creation_input_tokens=cache_write,
            first_token_ms=None if first_token_ms is None else round(first_token_ms, 2),
            identity_fields_ms=None if identity_ms is None else round(identity_ms, 2),
        )


class AnthropicBookVisionClient(AnthropicRecognitionVisionClient):
    """Book evidence reader (the Claude twin of ``book_recognition.BookVisionClient``)."""

    observation_schema = BookObservation.model_json_schema()
    instructions = BOOK_VISION_INSTRUCTIONS
    identity_marker = None

    def parse_observation(self, parsed: Mapping[str, Any]) -> Any:
        return BookObservation.model_validate(parsed)


def with_settings(telemetry: Any, **settings: Any) -> Any:
    """Add keys to a telemetry record's settings (used to mark failover runs)."""
    current = dict(getattr(telemetry, "settings", None) or {})
    current.update(settings)
    try:
        return replace(telemetry, settings=current)
    except TypeError:
        return telemetry
