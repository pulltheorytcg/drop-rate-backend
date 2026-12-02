"""The vision benchmark's measuring core, shared by the CLI and the founder route.

Task 17c built ``backend/scripts/recognition_vision_benchmark.py`` to read a set
of card photos through the scan's own vision adapter (``observe_with_first_pass``)
with a named settings profile and score each reading against the known card.
The founder-only route in ``recognition_benchmark.py`` runs the same measurement
on confirmed past scans, so the profiles, the scoring, the summary, the photo
preparation and the measuring loop live here once; the script imports them.

Nothing here touches the database, storage or any setting. It only reads photos
it is given, calls the vision adapter and scores the answers.
"""
from __future__ import annotations

import asyncio
import base64
import io
import re
import statistics
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Sequence

from PIL import Image, ImageOps

from .recognition_vision import (
    IMAGE_DETAILS,
    REASONING_EFFORTS,
    OpenAIRecognitionVisionClient,
    RecognitionVisionError,
    observe_with_first_pass,
    vision_clients_from_settings,
)

# Named settings sets. "today" is production on 2 Dec 2026.
PROFILES: dict[str, dict[str, Any]] = {
    "today": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": None},
    "auto-detail": {"image_detail": "auto", "max_output_tokens": 3000, "reasoning_effort": None},
    "low-detail": {"image_detail": "low", "max_output_tokens": 3000, "reasoning_effort": None},
    "low-effort": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": "low"},
    "minimal-effort": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": "minimal"},
    "auto-low-effort": {"image_detail": "auto", "max_output_tokens": 2000, "reasoning_effort": "low"},
}

# What each profile changes from "today", in words (shown by the profiles route).
PROFILE_DESCRIPTIONS: dict[str, str] = {
    "today": "Production settings on 2 Dec 2026: high image detail, 3000 output tokens, no reasoning effort sent.",
    "auto-detail": "Image detail 'auto' instead of 'high' (the provider may send a smaller picture).",
    "low-detail": "Image detail 'low' (smallest picture; fastest, likeliest to misread small printed numbers).",
    "low-effort": "Reasoning effort 'low' (less thinking before answering); picture unchanged.",
    "minimal-effort": "Reasoning effort 'minimal' (least thinking); picture unchanged.",
    "auto-low-effort": "Image detail 'auto', reasoning effort 'low' and at most 2000 output tokens.",
    "custom": "Starts from 'today'; change any of image_detail, max_output_tokens, reasoning_effort, model, fast_model.",
}

PHOTO_MAX_SIDE = 1500
PHOTO_JPEG_QUALITY = 88
NOT_RUN_TIME_BUDGET = "NOT_RUN_TIME_BUDGET"


class BenchmarkRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class Expected:
    file: str
    game: str
    card_number: str
    name: str = ""
    language: str = ""


def _compact(value: Any) -> str:
    return re.sub(r"[^0-9a-z]", "", str(value or "").casefold())


def _number_matches(expected: str, observed: str) -> bool:
    """Printed numbers match ignoring punctuation and leading zeros per part."""
    def parts(value: str) -> list[str]:
        return [part.lstrip("0") or "0" for part in re.findall(r"[0-9]+|[a-z]+", str(value or "").casefold())]
    return bool(expected) and parts(expected) == parts(observed)


def score(expected: Expected, observation: Any) -> dict[str, Any]:
    checks: dict[str, bool | None] = {
        "game": observation.game == expected.game,
        "card_number": _number_matches(expected.card_number, observation.card_number),
        "name": (
            _compact(expected.name) in {_compact(observation.name_guess), _compact(observation.name_english_guess)}
            or (bool(_compact(expected.name)) and _compact(expected.name) in _compact(observation.name_guess))
        ) if expected.name else None,
        "language": (observation.language == expected.language) if expected.language else None,
    }
    checked = [value for value in checks.values() if value is not None]
    return {"checks": checks, "all_correct": all(checked)}


def photo_data_url_from_bytes(data: bytes) -> str:
    """The photo as the scanner sends it: at most 1500 px, JPEG quality 88."""
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
    scale = min(1.0, PHOTO_MAX_SIDE / max(image.size))
    if scale < 1.0:
        image = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=PHOTO_JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def profile_settings(
    name: str,
    *,
    model: str,
    overrides: dict[str, Any] | None = None,
    fast_model: str | None = None,
) -> dict[str, Any]:
    """A named profile with optional overrides, validated. Raises BenchmarkRefused."""
    if name not in PROFILES and name != "custom":
        raise BenchmarkRefused(f"Unknown profile {name!r}; choose from {', '.join([*PROFILES, 'custom'])}")
    profile = dict(PROFILES.get(name, PROFILES["today"]))
    profile["model"] = model
    profile["fast_model"] = fast_model or None
    for key, value in (overrides or {}).items():
        if key == "image_detail":
            if value not in IMAGE_DETAILS:
                raise BenchmarkRefused(f"image_detail must be one of {', '.join(IMAGE_DETAILS)}")
        elif key == "max_output_tokens":
            if type(value) is not int or not 256 <= value <= 8000:
                raise BenchmarkRefused("max_output_tokens must be a whole number from 256 to 8000")
        elif key == "reasoning_effort":
            if value == "unset":
                value = None
            if value is not None and value not in REASONING_EFFORTS:
                raise BenchmarkRefused(f"reasoning_effort must be one of {', '.join(REASONING_EFFORTS)} or unset")
        elif key in {"model", "fast_model"}:
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", value)):
                raise BenchmarkRefused(f"{key} must be a plain model name")
            value = value or (None if key == "fast_model" else model)
        else:
            raise BenchmarkRefused(f"Unknown setting {key!r}")
        profile[key] = value
    return profile


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    read = [row for row in rows if row.get("error") is None]
    times = sorted(row["request_ms"] for row in read)

    def rate(field: str) -> float | None:
        values = [row["checks"][field] for row in read if row["checks"].get(field) is not None]
        return round(sum(values) / len(values), 4) if values else None

    def pct(fraction: float) -> float | None:
        if not times:
            return None
        return round(times[min(len(times) - 1, int(round(fraction * (len(times) - 1))))], 1)

    def total(field: str) -> int | None:
        values = [row[field] for row in read if row.get(field) is not None]
        return sum(values) if values else None

    return {
        "photos": len(rows),
        "read": len(read),
        "errors": len(rows) - len(read),
        "all_correct_rate": round(sum(row["all_correct"] for row in read) / len(rows), 4) if rows else None,
        "field_accuracy": {field: rate(field) for field in ("game", "card_number", "name", "language")},
        "request_ms": {"mean": round(statistics.fmean(times), 1) if times else None,
                       "p50": pct(0.5), "p90": pct(0.9), "max": times[-1] if times else None},
        "wall_clock_ms": None,
        "first_pass_used": sum(1 for row in read if row.get("first_pass_used")),
        "output_tokens_mean": round(statistics.fmean([row["output_tokens"] for row in read if row.get("output_tokens") is not None]), 1)
        if any(row.get("output_tokens") is not None for row in read) else None,
        "tokens": {field: total(field) for field in
                   ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens")},
    }


# A photo source returns the scanner-style data URL, or None when the photo
# cannot be found (reported as PHOTO_NOT_FOUND).
PhotoSource = Callable[[Expected], Awaitable[str | None]]


async def measure(
    items: Sequence[Expected],
    load_photo: PhotoSource,
    profile: dict[str, Any],
    *,
    http_client: Any,
    api_key: str,
    concurrency: int,
    fast_model_timeout: float = 20.0,
    may_start: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Read every photo with ``profile`` and score it. Returns rows and a summary.

    ``may_start`` (optional) is asked just before a photo's provider call; when
    it says no the photo is not sent and is listed in ``not_run`` instead (the
    founder route's time budget). Photos not run are not in the summary.
    """
    settings = SimpleNamespace(
        openai_api_key=api_key, recognition_model=profile["model"],
        recognition_image_detail=profile["image_detail"],
        recognition_max_output_tokens=profile["max_output_tokens"],
        recognition_reasoning_effort=profile["reasoning_effort"],
        recognition_fast_model=profile.get("fast_model"),
        recognition_fast_model_timeout_seconds=fast_model_timeout,
    )
    slots = asyncio.Semaphore(max(1, concurrency))

    async def one(item: Expected) -> dict[str, Any]:
        image = await load_photo(item)
        if image is None:
            return {"file": item.file, "error": "PHOTO_NOT_FOUND", "all_correct": False, "checks": {}}
        primary, first_pass = vision_clients_from_settings(settings, OpenAIRecognitionVisionClient,
                                                           http_client=http_client)
        async with slots:
            if may_start is not None and not may_start():
                return {"file": item.file, "error": NOT_RUN_TIME_BUDGET, "all_correct": False, "checks": {}}
            started = time.perf_counter()
            try:
                result = await observe_with_first_pass(image, primary=primary, first_pass=first_pass)
            except RecognitionVisionError as exc:
                return {"file": item.file, "error": exc.detail, "http_status": exc.status_code,
                        "all_correct": False, "checks": {},
                        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
        telemetry = result.telemetry
        observed = result.observation
        return {
            "file": item.file,
            "error": None,
            **score(item, observed),
            "observed": {"game": observed.game, "card_number": observed.card_number,
                         "name": observed.name_guess, "language": observed.language,
                         "card_number_confidence": observed.card_number_confidence},
            "expected": {"game": item.game, "card_number": item.card_number,
                         "name": item.name, "language": item.language},
            "request_ms": telemetry.request_ms,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "input_tokens": telemetry.input_tokens,
            "cached_input_tokens": telemetry.cached_input_tokens,
            "output_tokens": telemetry.output_tokens,
            "reasoning_tokens": telemetry.reasoning_tokens,
            "total_tokens": telemetry.total_tokens,
            "model": (telemetry.settings or {}).get("model"),
            "first_pass_used": bool(((telemetry.settings or {}).get("first_pass") or {}).get("used")),
        }

    started = time.perf_counter()
    rows = list(await asyncio.gather(*(one(item) for item in items)))
    measured = [row for row in rows if row.get("error") != NOT_RUN_TIME_BUDGET]
    summary = summarize(measured)
    summary["wall_clock_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return {
        "summary": summary,
        "photos": measured,
        "not_run": [row["file"] for row in rows if row.get("error") == NOT_RUN_TIME_BUDGET],
    }
