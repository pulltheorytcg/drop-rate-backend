"""Founder Claude replay: caps, label rule, comparisons, cost from usage. No network, no database."""
from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import recognition_provider_replay as replay
from app.recognition_vision import RecognitionObservation, RecognitionVisionError, RecognitionVisionResult
from app.recognition_vision import RecognitionVisionTelemetry
from test_recognition_vision_transport import observation_payload


def openai_reading(**changes):
    return {**observation_payload(), **changes}


def row(run_id=None, *, label=True, reading=None, **changes):
    data = {
        "run_id": run_id or uuid4(), "object_key": "k", "sha256": "0" * 64, "size_bytes": 10,
        "source_width": 1200, "source_height": 1600, "status": "COMPLETED", "ai_model": "gpt-6.1-sol",
        "ai_observation": json.dumps(reading if reading is not None else openai_reading()),
        "vision_telemetry": json.dumps({"request_ms": 16000.0, "input_tokens": 3383, "cached_input_tokens": 0,
                                        "output_tokens": 940, "reasoning_tokens": 225}),
        "label_outcome": "CONFIRMED_TOP" if label else None,
        "label_catalogue_id": uuid4() if label else None,
        "label_name": "Nami" if label else None, "label_card_number": "OP01-016" if label else None,
        "label_language": "English" if label else None, "label_set_name": "Example Set" if label else None,
        "label_system_code": "ONE_PIECE_CARD_GAME" if label else None,
    }
    data.update(changes)
    return data


# --- Request caps and confirm word -------------------------------------------------

def test_run_needs_the_confirm_word_and_hard_caps():
    good = {"confirm": "RUN_CLAUDE_REPLAY", "max_spend_usd": 2.0}
    assert replay.ReplayRun(**good).models == list(replay.MODELS)
    for bad in ({"confirm": "yes", "max_spend_usd": 2.0},
                {"confirm": "RUN_CLAUDE_REPLAY"},
                {**good, "max_spend_usd": replay.HARD_MAX_SPEND_USD + 0.01},
                {**good, "max_photos": replay.HARD_MAX_PHOTOS + 1},
                {**good, "concurrency": replay.MAX_CONCURRENCY + 1},
                {**good, "models": ["claude-opus-5-5"]},
                {**good, "models": []},
                {**good, "surprise": True}):
        with pytest.raises(ValidationError):
            replay.ReplayRun(**bad)


def test_the_two_models_are_the_fast_and_the_mid_claude_models():
    assert replay.MODELS == ("claude-haiku-5-5", "claude-sonnet-5-5")
    assert set(replay.PRICES_USD_PER_MTOK) == set(replay.MODELS)


# --- Label rule ----------------------------------------------------------------------

def test_scored_mode_uses_only_policy_allowed_labels():
    sql = replay.photos_sql(True)
    assert "label_provenance" in sql and "{label_filter}" not in sql
    # The policy filter guards both the label id and the catalogue join.
    assert sql.count("lab.label_provenance is null") == 2
    assert "k.deleted_at is null" in sql
    assert "insert " not in sql.casefold() and "update " not in sql.casefold()
    rows = [row(), row(label=False), row(label_card_number=None)]
    assert [replay.has_label(item) for item in rows] == [True, False, False]
    assert len(replay._choose(rows, "scored", 10, None)) == 1
    assert len(replay._choose(rows, "agreement", 10, None)) == 3
    assert len(replay._choose(rows, "agreement", 2, None)) == 2


# --- Cost --------------------------------------------------------------------------------

def test_cost_comes_from_the_usage_split():
    telemetry = SimpleNamespace(input_tokens=3700, cached_input_tokens=2100, cache_creation_input_tokens=0,
                                output_tokens=900)
    # Sonnet: 1600 uncached x $2 + 2100 cached x $0.10 + 900 output x $10, per million.
    assert replay.usage_cost_usd("claude-sonnet-5-5", telemetry) == pytest.approx(
        (1600 * 2 + 2100 * 0.10 + 900 * 10) / 1e6)
    assert replay.usage_cost_usd("claude-haiku-5-5", telemetry) == pytest.approx(
        (1600 * 0.10 + 2100 * 0.01 + 900 * 0.50) / 1e6)
    assert replay.usage_cost_usd("unknown", telemetry) is None


def test_dry_run_estimate_is_positive_and_haiku_is_cheaper():
    rows = [row() for _ in range(3)]
    estimate = replay._estimate(list(replay.MODELS), rows)
    haiku, sonnet = (estimate["per_model"][m]["estimated_usd"] for m in replay.MODELS)
    assert 0 < haiku < sonnet
    assert replay.image_tokens_estimate(3000, 4000) == replay.image_tokens_estimate(1125, 1500)
    assert replay.image_tokens_estimate(None, None) == replay._MAX_IMAGE_TOKENS


# --- Comparisons ---------------------------------------------------------------------------

def test_agreement_compares_the_two_readings_field_by_field():
    same = replay.agreement(openai_reading(), openai_reading())
    assert all(value is True for key, value in same.items() if key != "set")
    differs = replay.agreement(openai_reading(card_number="OP01-016", language="Japanese"),
                               openai_reading(card_number="OP-01-016"))
    assert differs["card_number"] is True and differs["language"] is False
    assert replay.agreement(openai_reading(), None) == {field: None for field in replay.FIELDS}


def test_label_checks_score_a_reading_against_the_label():
    checks = replay.label_checks(openai_reading(), row())
    assert checks["game"] and checks["card_number"] and checks["name"] and checks["language"] and checks["set"]
    wrong = replay.label_checks(openai_reading(card_number="OP01-017"), row())
    assert wrong["card_number"] is False


def test_failures_are_counted_by_kind():
    busy = RecognitionVisionError("rate", status_code=429, retryable=True)
    busy.limit_kind = "RATE_LIMITED"
    assert replay._error_kind(busy) == "RATE_LIMITED"
    assert replay._error_kind(RecognitionVisionError("x", status_code=529, retryable=True)) == "PROVIDER_UNAVAILABLE"
    assert replay._error_kind(RecognitionVisionError("Recognition vision provider declined this photo")) == "REFUSED"
    assert replay._error_kind(RecognitionVisionError("Recognition vision response failed schema validation")) == "BAD_REPLY"


# --- A whole run, with fakes -------------------------------------------------------------------

class FakeReader:
    def __init__(self, model, fail_first=False):
        self.model, self.fail_first, self.calls = model, fail_first, 0

    async def observe_with_telemetry(self, image):
        self.calls += 1
        if self.fail_first and self.calls == 1:
            error = RecognitionVisionError("rate", status_code=429, retryable=True)
            error.limit_kind = "RATE_LIMITED"
            raise error
        return RecognitionVisionResult(
            observation=RecognitionObservation.model_validate(observation_payload()),
            telemetry=RecognitionVisionTelemetry(
                request_ms=5000.0, response_id="m", response_model=self.model, input_tokens=3700,
                output_tokens=900, total_tokens=4600, cached_input_tokens=2100, reasoning_tokens=300,
                cache_creation_input_tokens=0, first_token_ms=900.0, identity_fields_ms=2500.0),
        )


@pytest.fixture
def fake_run(monkeypatch):
    rows = [row(), row(label=False)]
    audits = []
    readers = {}

    async def load(request, user):
        return rows

    async def audit(request, user, action, replay_id, values):
        audits.append((action, values))

    async def kept(key, sha, size):
        return b"photo"

    async def rank(connection, observation, label_id, settings):
        return 1

    @contextlib.asynccontextmanager
    async def connection(*args, **kwargs):
        yield object()

    def reader(model, settings, effort, thinking):
        readers[model] = FakeReader(model, fail_first=model == "claude-haiku-5-5")
        return readers[model]

    monkeypatch.setattr(replay, "_load_photos", load)
    monkeypatch.setattr(replay, "_audit", audit)
    monkeypatch.setattr(replay, "read_kept_photo_bytes", kept)
    monkeypatch.setattr(replay, "photo_data_url_from_bytes", lambda data: "data:image/jpeg;base64,AAAA")
    monkeypatch.setattr(replay, "text_match_rank", rank)
    monkeypatch.setattr(replay, "user_connection", connection)
    monkeypatch.setattr(replay, "reader_for", reader)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id=uuid4()))
    return SimpleNamespace(rows=rows, audits=audits, readers=readers, request=request,
                           user=SimpleNamespace(user_id=uuid4()))


def test_a_run_reports_both_models_side_by_side_with_openai(fake_run):
    payload = replay.ReplayRun(confirm="RUN_CLAUDE_REPLAY", max_spend_usd=1.0)
    report = asyncio.run(replay._run(fake_run.request, fake_run.user, payload, SimpleNamespace()))
    assert [action for action, _ in fake_run.audits] == [replay.AUDIT_STARTED, replay.AUDIT_FINISHED]
    haiku, sonnet = report["summary"]["claude-haiku-5-5"], report["summary"]["claude-sonnet-5-5"]
    assert (haiku["read"], haiku["failures"]) == (1, {"RATE_LIMITED": 1})
    assert (sonnet["read"], sonnet["failures"]) == (2, {})
    assert sonnet["agreement_with_openai"]["card_number"] == 1.0
    assert sonnet["first_suggestion_right"] == 1.0 and sonnet["top_three_right"] == 1.0
    assert sonnet["first_token_ms"]["p50"] == 900.0 and sonnet["identity_fields_ms"]["p50"] == 2500.0
    assert sonnet["tokens"]["thinking"]["mean"] == 300 and sonnet["tokens"]["cached_input"]["total"] == 4200
    assert sonnet["cost_usd"]["per_scan"] == pytest.approx((1600 * 2 + 2100 * 0.10 + 900 * 10) / 1e6, abs=1e-5)
    assert report["openai_stored"]["request_ms"]["p50"] == 16000.0
    assert report["openai_label_accuracy"]["card_number"] == 1.0
    assert report["spent_usd"] > 0 and report["skipped_run_ids"] == []
    # Each photo is fetched once, however many models read it.
    assert fake_run.readers["claude-sonnet-5-5"].calls == 2


def test_the_spend_cap_stops_before_the_next_paid_call(fake_run):
    payload = replay.ReplayRun(confirm="RUN_CLAUDE_REPLAY", max_spend_usd=0.0001, concurrency=1)
    report = asyncio.run(replay._run(fake_run.request, fake_run.user, payload, SimpleNamespace()))
    assert sum(r.calls for r in fake_run.readers.values()) == 0
    assert len(report["skipped_run_ids"]) == 2 and "spend cap" in report["notes"][0]


def test_scored_mode_without_labels_is_refused(fake_run):
    fake_run.rows[:] = [row(label=False)]
    payload = replay.ReplayRun(confirm="RUN_CLAUDE_REPLAY", max_spend_usd=1.0, mode="scored")
    with pytest.raises(Exception) as caught:
        asyncio.run(replay._run(fake_run.request, fake_run.user, payload, SimpleNamespace()))
    assert getattr(caught.value, "status_code", None) == 409
    assert fake_run.audits == []


def test_the_route_is_registered_last_and_founder_only():
    from pathlib import Path
    main = (Path(__file__).resolve().parents[1] / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert main.rstrip().endswith("app.include_router(recognition_provider_replay_router)\n    return app")
    source = (Path(replay.__file__)).read_text(encoding="utf-8")
    assert source.count("dependencies=[Depends(require_platform_admin_request)]") == 2
