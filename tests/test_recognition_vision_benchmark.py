"""Task 17c: the vision measuring harness, on recorded answers only.

No test here may reach the AI provider: every run uses --replay (an httpx
transport that answers from a recording) or stops at the refusal checks
before any client is built. The suite also runs in Railway's pre-deploy
with production variables present, which is why CI refusal is tested.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image

import importlib.util
import sys

from test_recognition_vision_transport import observation_payload

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "backend" / "scripts" / "recognition_vision_benchmark.py"
ANSWERS = ROOT / "tests" / "fixtures" / "recognition_benchmark_answers_20261202.json"

spec = importlib.util.spec_from_file_location("recognition_vision_benchmark", SCRIPT)
bench = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bench
spec.loader.exec_module(bench)


@pytest.fixture(autouse=True)
def no_server_recognition_settings(monkeypatch):
    """Railway's pre-deploy runs this suite with production variables set, and
    the harness reads its defaults (model, detail, effort, fast model) from
    them. The recorded answers are keyed by the fixture's model, so clear every
    recognition and provider variable: these tests must behave the same on a
    laptop, in CI and on Railway (2 Dec 2026: TCG_RECOGNITION_MODEL broke 3)."""
    import os
    for name in list(os.environ):
        if name.startswith(("TCG_RECOGNITION_", "TCG_OPENAI_")):
            monkeypatch.delenv(name, raising=False)


def make_set(tmp_path: Path, *, wrong_number=False):
    photos = tmp_path / "photos"
    photos.mkdir()
    for index, name in enumerate(("pikachu.jpg", "nami.jpg")):
        Image.new("RGB", (2000 + index, 2800), (40 * index, 90, 160)).save(photos / name, format="JPEG")
    expected = tmp_path / "expected.csv"
    with expected.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["file", "game", "card_number", "name", "language"])
        writer.writerow(["pikachu.jpg", "Pokemon", "25/198", "Pikachu", "English"])
        writer.writerow(["nami.jpg", "One Piece", "OP01-016" if wrong_number else "OP01-061", "Nami", ""])
    answers = json.loads(ANSWERS.read_text(encoding="utf-8"))["answers"]
    recording = {}
    for file, answer in answers.items():
        image = bench.photo_data_url(photos / file)
        key = hashlib.sha256(image.encode("ascii")).hexdigest()
        observation = {**observation_payload(), "object_type": "CARD", "object_type_confidence": 0.99,
                       **answer["observation"]}
        recording[f"{answer['model']}:{key}"] = {"status": 200, "elapsed_ms": answer["elapsed_ms"], "response": {
            "id": "resp-" + file, "model": answer["model"], "usage": answer["usage"],
            "output_text": json.dumps(observation)}}
    replay = tmp_path / "answers.json"
    replay.write_text(json.dumps(recording), encoding="utf-8")
    return photos, expected, replay


def args(*extra):
    return bench.build_parser().parse_args(list(extra))


def test_it_refuses_to_call_the_provider_without_the_explicit_flag(tmp_path):
    photos, expected, _ = make_set(tmp_path)
    with pytest.raises(bench.BenchmarkRefused, match="--call-provider"):
        bench.check_allowed(args("--photos", str(photos), "--expected", str(expected)),
                            {"TCG_OPENAI_API_KEY": "sk-test"})


@pytest.mark.parametrize("variable", ["CI", "GITHUB_ACTIONS", "RAILWAY_ENVIRONMENT"])
def test_it_never_calls_the_provider_in_ci_even_with_the_flag(tmp_path, variable):
    photos, expected, _ = make_set(tmp_path)
    with pytest.raises(bench.BenchmarkRefused, match="CI"):
        bench.check_allowed(args("--photos", str(photos), "--expected", str(expected), "--call-provider"),
                            {"TCG_OPENAI_API_KEY": "sk-test", variable: "true"})


def test_main_refuses_before_opening_any_connection(tmp_path, monkeypatch, capsys):
    photos, expected, _ = make_set(tmp_path)

    class NoNetwork:
        def __init__(self, *a, **k):
            raise AssertionError("no HTTP client may be created when refusing")

    monkeypatch.setattr(bench.httpx, "AsyncClient", NoNetwork)
    monkeypatch.delenv("CI", raising=False)
    code = asyncio.run(bench.main(["--photos", str(photos), "--expected", str(expected)]))
    assert code == 2
    assert json.loads(capsys.readouterr().out)["recognition_vision_benchmark"] == "REFUSED"


def test_replay_writes_accuracy_and_timing_per_photo_and_in_total(tmp_path, monkeypatch):
    monkeypatch.setenv("CI", "true")  # replay is allowed even in CI: no provider is called
    photos, expected, replay = make_set(tmp_path, wrong_number=True)
    out = tmp_path / "report.json"
    code = asyncio.run(bench.main(["--photos", str(photos), "--expected", str(expected), "--replay", str(replay),
                                   "--profile", "today", "--out", str(out)]))
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["mode"] == "replay" and report["settings"]["image_detail"] == "high"
    by_file = {row["file"]: row for row in report["photos"]}
    assert by_file["pikachu.jpg"]["checks"] == {"game": True, "card_number": True, "name": True, "language": True}
    assert by_file["nami.jpg"]["checks"]["card_number"] is False and by_file["nami.jpg"]["checks"]["language"] is None
    summary = report["summary"]
    assert summary["photos"] == 2 and summary["errors"] == 0
    assert summary["all_correct_rate"] == 0.5
    assert summary["field_accuracy"] == {"game": 1.0, "card_number": 0.5, "name": 1.0, "language": 1.0}
    assert summary["output_tokens_mean"] == 670.0
    assert summary["request_ms"]["p50"] is not None and summary["wall_clock_ms"] is not None
    assert all(row["model"] == "gpt-5.6-sol" for row in report["photos"])


def test_profiles_change_the_request_and_unknown_photos_are_reported(tmp_path):
    photos, expected, replay = make_set(tmp_path)
    recording = json.loads(replay.read_text(encoding="utf-8"))
    transport = bench.ReplayTransport(recording)
    with expected.open("a", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerow(["missing.jpg", "Pokemon", "1/1", "", ""])

    async def run():
        async with httpx.AsyncClient(transport=transport) as client:
            return await bench.run_benchmark(
                args("--photos", str(photos), "--expected", str(expected), "--replay", str(replay),
                     "--profile", "low-effort", "--detail", "auto"),
                http_client=client, api_key="replay")
    report = asyncio.run(run())
    assert {body["input"][0]["content"][1]["detail"] for body in transport.requests} == {"auto"}
    assert {json.dumps(body.get("reasoning")) for body in transport.requests} == {'{"effort": "low"}'}
    assert report["summary"]["errors"] == 1
    assert next(row for row in report["photos"] if row["file"] == "missing.jpg")["error"] == "PHOTO_NOT_FOUND"


def test_a_fast_first_pass_profile_is_measured_with_its_fallbacks(tmp_path):
    photos, expected, replay = make_set(tmp_path)
    recording = json.loads(replay.read_text(encoding="utf-8"))
    # The fast model is sure about Pikachu and unsure about the Nami number.
    for key, entry in list(recording.items()):
        observation = json.loads(entry["response"]["output_text"])
        if observation["name_guess"] == "Nami":
            observation["card_number_confidence"] = 0.4
        else:
            # Sure about the printing too (set, rarity, art treatment, finish).
            observation.update(set_name_confidence=0.9, rarity_confidence=0.9,
                               art_treatment_confidence=0.9, finish_confidence=0.9)
        fast = json.loads(json.dumps(entry))
        fast["response"]["model"] = "fast-model"
        fast["response"]["output_text"] = json.dumps(observation)
        recording[key.replace("gpt-5.6-sol:", "fast-model:")] = fast
    transport = bench.ReplayTransport(recording)

    async def run():
        async with httpx.AsyncClient(transport=transport) as client:
            return await bench.run_benchmark(
                args("--photos", str(photos), "--expected", str(expected), "--replay", "x",
                     "--fast-model", "fast-model"), http_client=client, api_key="replay")
    report = asyncio.run(run())
    rows = {row["file"]: row for row in report["photos"]}
    assert rows["pikachu.jpg"]["first_pass_used"] is True and rows["pikachu.jpg"]["model"] == "fast-model"
    assert rows["nami.jpg"]["first_pass_used"] is False and rows["nami.jpg"]["model"] == "gpt-5.6-sol"
    assert report["summary"]["first_pass_used"] == 1
    assert [body["model"] for body in transport.requests].count("fast-model") == 2


def test_number_matching_ignores_punctuation_and_leading_zeros_only():
    assert bench._number_matches("025/198", "25/198")
    assert bench._number_matches("OP01-061", "op01 061")
    assert not bench._number_matches("OP01-061", "OP01-016")
    assert not bench._number_matches("", "")
