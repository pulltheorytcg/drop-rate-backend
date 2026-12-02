"""Measure the scan's AI reading step with a named set of settings.

Task 17c. Given a folder of card photos and a list of the cards they show,
this reads every photo through the same vision adapter a scan uses
(``observe_with_first_pass``) and writes, per photo and in total, whether the
game, printed number, name and language were read correctly and how long
each reading took. Run it once per settings profile on the SAME photos and
compare the reports. It never touches the database, inventory or storage.

It calls the real AI provider, which costs money, so it refuses to run unless
``--call-provider`` is given, and it refuses in CI (``CI``, ``GITHUB_ACTIONS``
or ``RAILWAY_ENVIRONMENT`` set) whatever flags are given. ``--replay`` reads
recorded provider answers instead (no network); that is what the tests use.

Example (owner's session, real provider):

    PYTHONPATH=backend python backend/scripts/recognition_vision_benchmark.py \\
        --photos ./scan-test-set --expected ./scan-test-set/expected.csv \\
        --profile today --call-provider --out today.json --record today-answers.json

Expected list (CSV, header row): file,game,card_number,name,language
(``name`` and ``language`` may be empty; ``game`` uses the scan's game names,
e.g. Pokemon, One Piece, Magic: The Gathering).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import hashlib
import io
import json
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from PIL import Image, ImageOps

from app.recognition_vision import (
    DEFAULT_IMAGE_DETAIL,
    DEFAULT_MAX_OUTPUT_TOKENS,
    REASONING_EFFORTS,
    IMAGE_DETAILS,
    OpenAIRecognitionVisionClient,
    RecognitionVisionError,
    observe_with_first_pass,
    vision_clients_from_settings,
)

PROVIDER_URL = "https://api.openai.com/v1/responses"
CI_VARIABLES = ("CI", "GITHUB_ACTIONS", "RAILWAY_ENVIRONMENT")
PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}

# Named settings sets. "today" is production on 2 Dec 2026.
PROFILES: dict[str, dict[str, Any]] = {
    "today": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": None},
    "auto-detail": {"image_detail": "auto", "max_output_tokens": 3000, "reasoning_effort": None},
    "low-detail": {"image_detail": "low", "max_output_tokens": 3000, "reasoning_effort": None},
    "low-effort": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": "low"},
    "minimal-effort": {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": "minimal"},
    "auto-low-effort": {"image_detail": "auto", "max_output_tokens": 2000, "reasoning_effort": "low"},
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


def photo_data_url(path: Path) -> str:
    """The photo as the scanner sends it: at most 1500 px, JPEG quality 88."""
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
    scale = min(1.0, 1500 / max(image.size))
    if scale < 1.0:
        image = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _image_key(body: dict[str, Any]) -> str:
    image = body["input"][0]["content"][1]["image_url"]
    return hashlib.sha256(image.encode("ascii")).hexdigest()


class ReplayTransport(httpx.AsyncBaseTransport):
    """Answers from a recording, keyed by (model, photo). No network."""

    def __init__(self, recording: dict[str, Any]) -> None:
        self.recording = recording
        self.requests: list[dict[str, Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) != PROVIDER_URL:
            raise BenchmarkRefused("Replay only answers the vision endpoint")
        body = json.loads(request.content)
        self.requests.append(body)
        entry = self.recording.get(f"{body['model']}:{_image_key(body)}")
        if entry is None:
            return httpx.Response(404, json={"error": "no recorded answer for this photo and model"})
        return httpx.Response(entry.get("status", 200), json=entry["response"],
                              headers={"x-recorded-ms": str(entry.get("elapsed_ms", 0))})


class RecordingClient:
    """Passes requests to the provider and keeps the answers for --replay."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.recording: dict[str, Any] = {}

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        if url != PROVIDER_URL:
            raise BenchmarkRefused("Unexpected provider endpoint")
        started = time.perf_counter()
        response = await self.client.post(url, **kwargs)
        body = kwargs["json"]
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        self.recording[f"{body['model']}:{_image_key(body)}"] = {
            "status": response.status_code, "response": payload,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        return response


def resolve_profile(args: argparse.Namespace) -> dict[str, Any]:
    if args.profile not in PROFILES and args.profile != "custom":
        raise BenchmarkRefused(f"Unknown profile {args.profile!r}; choose from {', '.join([*PROFILES, 'custom'])}")
    profile = dict(PROFILES.get(args.profile, PROFILES["today"]))
    if args.detail:
        profile["image_detail"] = args.detail
    if args.max_output_tokens:
        profile["max_output_tokens"] = args.max_output_tokens
    if args.reasoning_effort:
        profile["reasoning_effort"] = None if args.reasoning_effort == "unset" else args.reasoning_effort
    profile["model"] = args.model
    profile["fast_model"] = args.fast_model or None
    return profile


def check_allowed(args: argparse.Namespace, environ: dict[str, str] | None = None) -> None:
    environ = os.environ if environ is None else environ
    if args.replay:
        return
    ci = [name for name in CI_VARIABLES if str(environ.get(name, "")).strip()]
    if ci:
        raise BenchmarkRefused(f"Refusing to call the AI provider in CI ({', '.join(ci)} is set). Use --replay.")
    if not args.call_provider:
        raise BenchmarkRefused("This calls the paid AI provider. Add --call-provider to run it, or use --replay.")
    if not str(environ.get("TCG_OPENAI_API_KEY", "")).strip():
        raise BenchmarkRefused("TCG_OPENAI_API_KEY is not set")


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


async def run_benchmark(
    args: argparse.Namespace,
    *,
    http_client: Any,
    api_key: str,
) -> dict[str, Any]:
    profile = resolve_profile(args)
    expected = load_expected(Path(args.expected))
    photos = Path(args.photos)
    settings = SimpleNamespace(
        openai_api_key=api_key, recognition_model=profile["model"],
        recognition_image_detail=profile["image_detail"],
        recognition_max_output_tokens=profile["max_output_tokens"],
        recognition_reasoning_effort=profile["reasoning_effort"],
        recognition_fast_model=profile["fast_model"],
        recognition_fast_model_timeout_seconds=args.fast_model_timeout,
    )
    slots = asyncio.Semaphore(max(1, args.concurrency))

    async def one(item: Expected) -> dict[str, Any]:
        path = photos / item.file
        if not path.is_file() or path.suffix.casefold() not in PHOTO_SUFFIXES:
            return {"file": item.file, "error": "PHOTO_NOT_FOUND", "all_correct": False, "checks": {}}
        image = photo_data_url(path)
        primary, first_pass = vision_clients_from_settings(settings, OpenAIRecognitionVisionClient,
                                                           http_client=http_client)
        started = time.perf_counter()
        async with slots:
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
            "output_tokens": telemetry.output_tokens,
            "reasoning_tokens": telemetry.reasoning_tokens,
            "model": (telemetry.settings or {}).get("model"),
            "first_pass_used": bool(((telemetry.settings or {}).get("first_pass") or {}).get("used")),
        }

    started = time.perf_counter()
    rows = await asyncio.gather(*(one(item) for item in expected))
    summary = summarize(list(rows))
    summary["wall_clock_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return {
        "profile": args.profile,
        "settings": {key: value for key, value in profile.items()},
        "concurrency": args.concurrency,
        "mode": "replay" if args.replay else "provider",
        "summary": summary,
        "photos": list(rows),
        "note": "Vision step only (the scan's AI reading). Database, matching and pictures are not included.",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--photos", required=True, help="Folder of card photos")
    parser.add_argument("--expected", required=True, help="CSV: file,game,card_number,name,language")
    parser.add_argument("--profile", default="today", help=f"One of {', '.join([*PROFILES, 'custom'])}")
    parser.add_argument("--model", default=os.getenv("TCG_RECOGNITION_MODEL", "gpt-5.6-sol").strip() or "gpt-5.6-sol")
    parser.add_argument("--fast-model", default="", help="Optional faster first-pass model")
    parser.add_argument("--fast-model-timeout", type=float, default=20.0)
    parser.add_argument("--detail", choices=IMAGE_DETAILS, help=f"Override (default {DEFAULT_IMAGE_DETAIL})")
    parser.add_argument("--max-output-tokens", type=int, help=f"Override (default {DEFAULT_MAX_OUTPUT_TOKENS})")
    parser.add_argument("--reasoning-effort", choices=[*REASONING_EFFORTS, "unset"])
    parser.add_argument("--concurrency", type=int, default=2, help="Photos read at once (the scanner's limit)")
    parser.add_argument("--out", help="Write the full report here (JSON)")
    parser.add_argument("--record", help="Also save the provider answers here, for --replay later")
    parser.add_argument("--replay", help="Use recorded answers from this file; no network")
    parser.add_argument("--call-provider", action="store_true",
                        help="Required to call the real (paid) AI provider")
    return parser


async def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_allowed(args)
        if args.replay:
            recording = json.loads(Path(args.replay).read_text(encoding="utf-8"))
            async with httpx.AsyncClient(transport=ReplayTransport(recording)) as client:
                report = await run_benchmark(args, http_client=client, api_key="replay-no-key")
        else:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
                recorder = RecordingClient(client)
                report = await run_benchmark(args, http_client=recorder,
                                             api_key=os.environ["TCG_OPENAI_API_KEY"].strip())
            if args.record:
                Path(args.record).write_text(json.dumps(recorder.recording, indent=1), encoding="utf-8")
    except BenchmarkRefused as exc:
        print(json.dumps({"recognition_vision_benchmark": "REFUSED", "reason": str(exc)}), flush=True)
        return 2
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print(json.dumps({"recognition_vision_benchmark": "DONE", "profile": report["profile"],
                      "settings": report["settings"], "summary": report["summary"]}, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
