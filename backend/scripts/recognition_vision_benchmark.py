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
import csv
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from app.recognition_vision import (
    DEFAULT_IMAGE_DETAIL,
    DEFAULT_MAX_OUTPUT_TOKENS,
    REASONING_EFFORTS,
    IMAGE_DETAILS,
)
# The profiles, scoring, summary and measuring loop are shared with the
# founder-only route (app/recognition_benchmark.py); they live in the app.
from app.recognition_vision_benchmark import (  # noqa: F401 - re-exported for callers and tests
    PROFILES,
    BenchmarkRefused,
    Expected,
    _compact,
    _number_matches,
    measure,
    photo_data_url_from_bytes,
    profile_settings,
    score,
    summarize,
)

PROVIDER_URL = "https://api.openai.com/v1/responses"
CI_VARIABLES = ("CI", "GITHUB_ACTIONS", "RAILWAY_ENVIRONMENT")
PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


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
    return photo_data_url_from_bytes(path.read_bytes())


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
    overrides: dict[str, Any] = {}
    if args.detail:
        overrides["image_detail"] = args.detail
    if args.max_output_tokens:
        overrides["max_output_tokens"] = args.max_output_tokens
    if args.reasoning_effort:
        overrides["reasoning_effort"] = args.reasoning_effort
    profile = profile_settings(args.profile, model=args.model, fast_model=args.fast_model or None)
    # CLI flags were never range-checked; keep them as given.
    profile.update({key: (None if value == "unset" else value) for key, value in overrides.items()})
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


async def run_benchmark(
    args: argparse.Namespace,
    *,
    http_client: Any,
    api_key: str,
) -> dict[str, Any]:
    profile = resolve_profile(args)
    expected = load_expected(Path(args.expected))
    photos = Path(args.photos)

    async def load(item: Expected) -> str | None:
        path = photos / item.file
        if not path.is_file() or path.suffix.casefold() not in PHOTO_SUFFIXES:
            return None
        return photo_data_url(path)

    result = await measure(expected, load, profile, http_client=http_client, api_key=api_key,
                           concurrency=args.concurrency, fast_model_timeout=args.fast_model_timeout)
    return {
        "profile": args.profile,
        "settings": {key: value for key, value in profile.items()},
        "concurrency": args.concurrency,
        "mode": "replay" if args.replay else "provider",
        "summary": result["summary"],
        "photos": result["photos"],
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
