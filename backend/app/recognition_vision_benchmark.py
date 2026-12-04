"""Scoring and reading core of the scan-vision benchmark (task 17c).

Shared by the command-line harness (``backend/scripts/recognition_vision_benchmark.py``)
and the founder-only route (``recognition_benchmark_api.py``) so both score a
photo the same way. Nothing here touches the database, inventory or storage;
it reads a photo through the scan's own vision adapter and compares the
reading with a known answer.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import io
import re
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageOps

from .recognition_reading import scan_reader_from_settings
from .recognition_vision import (
    OpenAIRecognitionVisionClient,
    RecognitionVisionError,
    observe_with_first_pass,
    vision_clients_from_settings,
)

PROVIDER_URL = "https://api.openai.com/v1/responses"

# Named settings sets. "today" is production on 2 Dec 2026.
PROFILES: dict[str, dict[str, Any]] = {
    "today": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": None},
    "auto-detail": {"image_detail": "auto", "max_output_tokens": 3000, "reasoning_effort": None},
    "low-detail": {"image_detail": "low", "max_output_tokens": 3000, "reasoning_effort": None},
    "low-effort": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": "low"},
    "minimal-effort": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": "minimal"},
    "auto-low-effort": {"image_detail": "auto", "max_output_tokens": 2000, "reasoning_effort": "low"},
    # Package 24-D: the short reading first; "today" and the others above are the long reading.
    "core-first": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": None,
                   "reading": "core_first"},
}

# What each profile changes compared with "today", in plain words.
PROFILE_DESCRIPTIONS: dict[str, str] = {
    "today": "Production settings: full-detail photo, up to 3000 answer tokens, model's own thinking level.",
    "auto-detail": "Lets the provider choose the photo detail (often smaller and faster). Everything else as today.",
    "low-detail": "Sends a small low-detail photo (fastest, cheapest; may misread small printed numbers).",
    "low-effort": "Asks the model to think less (reasoning effort low). Photo detail as today.",
    "minimal-effort": "Asks the model to think as little as possible (reasoning effort minimal). Photo detail as today.",
    "auto-low-effort": "Provider-chosen detail, less thinking and a 2000-token answer limit (the most aggressive mix).",
    "core-first": "Short reading first (name, number, set, language, rarity); the long details are read only "
                  "when a scan would need them. Photo detail as today.",
}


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


def load_expected(path: Path) -> list[Expected]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        raise BenchmarkRefused("The expected list is empty")
    result = []
    for row in rows:
        file, game, number = (row.get("file") or "").strip(), (row.get("game") or "").strip(), (row.get("card_number") or "").strip()
        if not file or not game or not number:
            raise BenchmarkRefused("Every expected row needs file, game and card_number")
        result.append(Expected(file, game, number, (row.get("name") or "").strip(), (row.get("language") or "").strip()))
    return result


def _scanner_jpeg(image: Image.Image) -> str:
    image = ImageOps.exif_transpose(image).convert("RGB")
    scale = min(1.0, 1500 / max(image.size))
    if scale < 1.0:
        image = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def photo_data_url(path: Path) -> str:
    """The photo as the scanner sends it: at most 1500 px, JPEG quality 88."""
    with Image.open(path) as source:
        return _scanner_jpeg(source)


def photo_data_url_from_bytes(data: bytes) -> str:
    """Same as :func:`photo_data_url` for photo bytes already in memory."""
    Image.MAX_IMAGE_PIXELS = 40_000_000
    with Image.open(io.BytesIO(data)) as source:
        source.load()
        return _scanner_jpeg(source)


def vision_settings(profile: dict[str, Any], *, api_key: str, fast_model_timeout: float) -> SimpleNamespace:
    """The settings object the scan's vision factory expects, for one profile."""
    return SimpleNamespace(
        openai_api_key=api_key, recognition_model=profile["model"],
        recognition_image_detail=profile["image_detail"],
        recognition_max_output_tokens=profile["max_output_tokens"],
        recognition_reasoning_effort=profile["reasoning_effort"],
        recognition_fast_model=profile.get("fast_model"),
        recognition_fast_model_timeout_seconds=fast_model_timeout,
        recognition_reading=profile.get("reading", "full"),
    )


async def read_photo(
    item: Expected,
    image: str,
    *,
    settings: Any,
    http_client: Any,
    slots: asyncio.Semaphore,
) -> dict[str, Any]:
    """Read one photo with the scan's vision adapter and score it against ``item``."""
    primary, first_pass = vision_clients_from_settings(settings, OpenAIRecognitionVisionClient,
                                                       http_client=http_client)
    async with slots:
        started = time.perf_counter()
        try:
            if getattr(settings, "recognition_reading", "full") == "core_first":
                reader = scan_reader_from_settings(settings, OpenAIRecognitionVisionClient, primary, first_pass,
                                                   http_client=http_client)
                result = await reader.first(image)
            else:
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
        "output_tokens": telemetry.output_tokens,
        "reasoning_tokens": telemetry.reasoning_tokens,
        "total_tokens": telemetry.total_tokens,
        "model": (telemetry.settings or {}).get("model"),
        "first_pass_used": bool(((telemetry.settings or {}).get("first_pass") or {}).get("used")),
    }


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
    }


def token_totals(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Summed provider token counts over the photos that were read."""
    totals = {}
    for field in ("input_tokens", "output_tokens", "reasoning_tokens", "total_tokens"):
        totals[field] = sum(int(row.get(field) or 0) for row in rows if row.get("error") is None)
    return totals
