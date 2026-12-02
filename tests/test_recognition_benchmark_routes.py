"""Founder-only vision benchmark routes (2 Dec 2026), with fakes only.

The provider is an httpx MockTransport, the stored photos come from a fake
Shopify/CDN, and the database is a fake connection that records every
statement. No test reaches the network or a database. The real FastAPI
routing and the real platform-admin dependency are used; only
``current_access_context`` is faked to say who is signed in.

The SQL's own filtering (unconfirmed, photo-less, unknown card) runs against
real PostgreSQL in ``tests/recognition_benchmark_postgres.py``.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from app import access_control, recognition_benchmark as rb
from app.auth import require_user
from app.recognition_vision_benchmark import photo_data_url_from_bytes

from test_recognition_vision_transport import observation_payload

ADMIN = UUID("00000000-0000-4000-8000-0000000000a1")
SELLER = UUID("00000000-0000-4000-8000-0000000000b2")
NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
CARDS = [  # game, number, name, language, what the fake provider reads
    ("Pokemon", "025/198", "Pikachu", "English", {"game": "Pokemon", "card_number": "25/198", "name_guess": "Pikachu"}),
    ("One Piece", "OP01-061", "Nami", None, {"game": "One Piece", "card_number": "OP01-016", "name_guess": "Nami"}),
    ("One Piece", "OP02-001", "Luffy", "Japanese", {"game": "One Piece", "card_number": "OP02-001",
                                                   "name_guess": "Luffy", "language": "Japanese"}),
]


def jpeg(index: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (900 + index, 1260), (30 * index % 255, 90, 160)).save(buffer, format="JPEG")
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    yield
    assert not rb._run_lock.locked()


class World:
    """Fake database, storage and provider for one test."""

    def __init__(self, monkeypatch, *, count=3, role="PLATFORM_ADMIN", audit_function=True):
        self.role = role
        self.audit_function = audit_function
        self.statements: list[tuple[str, bool]] = []
        self.audits: list[tuple[str, dict]] = []
        self.provider_calls: list[dict] = []
        self.downloads: list[str] = []
        self.shopify_lookups: list[str] = []
        self.provider_gate: asyncio.Event | None = None
        self.provider_started: asyncio.Event | None = None
        self.rows = []
        self.answers = {}
        for index in range(count):
            game, number, name, language, read = CARDS[index % len(CARDS)]
            data = jpeg(index)
            digest = hashlib.sha256(data).hexdigest()
            run_id = UUID(int=index + 1)
            stored_url = index % 2 == 0
            self.rows.append({
                "run_id": run_id, "source_image_sha256": digest,
                "outcome": "CONFIRMED_TOP" if index % 2 == 0 else "CORRECTED_BY_SEARCH",
                "confirmed_at": NOW - timedelta(minutes=index), "catalogue_id": UUID(int=1000 + index),
                "game": game, "card_number": number, "name": name, "language": language,
                "shopify_cdn_url": f"https://cdn.shopify.com/s/files/photo-{index}.jpg" if stored_url else None,
                "shopify_file_gid": f"gid://shopify/MediaImage/{index}",
                "_bytes": data,
            })
            image = photo_data_url_from_bytes(data)
            self.answers[hashlib.sha256(image.encode()).hexdigest()] = {
                **observation_payload(), "object_type": "CARD", "object_type_confidence": 0.99,
                "language": "English", **read}
        world = self

        @asynccontextmanager
        async def user_connection(pool, user_id, request_id, *, readonly_snapshot=False):
            yield FakeConnection(world, readonly_snapshot)

        async def current_access_context(connection):
            return {"access_role": world.role, "user_id": ADMIN, "owner_id": UUID(int=77)}

        async def shopify_file_url(gid):
            world.shopify_lookups.append(gid)
            index = int(gid.rsplit("/", 1)[1])
            return f"https://cdn.shopify.com/s/files/photo-{index}.jpg"

        async def download_photo(url):
            world.downloads.append(url)
            index = int(url.rsplit("-", 1)[1].split(".")[0])
            return world.rows[index]["_bytes"]

        def provider_client():
            return httpx.AsyncClient(transport=httpx.MockTransport(world.provider))

        monkeypatch.setattr(rb, "user_connection", user_connection)
        monkeypatch.setattr(access_control, "user_connection", user_connection)
        monkeypatch.setattr(access_control, "current_access_context", current_access_context)
        monkeypatch.setattr(rb, "_shopify_file_url", shopify_file_url)
        monkeypatch.setattr(rb, "_download_photo", download_photo)
        monkeypatch.setattr(rb, "_provider_http_client", provider_client)
        self.settings = SimpleNamespace(
            openai_api_key="sk-fake", recognition_model="gpt-5.6-sol", recognition_image_detail="high",
            recognition_max_output_tokens=3000, recognition_reasoning_effort=None, recognition_fast_model=None,
            recognition_fast_model_timeout_seconds=20)
        monkeypatch.setattr(rb, "get_settings", lambda: self.settings)

    async def provider(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.openai.com/v1/responses"
        body = json.loads(request.content)
        self.provider_calls.append(body)
        if self.provider_started is not None:
            self.provider_started.set()
        if self.provider_gate is not None:
            await self.provider_gate.wait()
        image = body["input"][0]["content"][1]["image_url"]
        observation = self.answers[hashlib.sha256(image.encode()).hexdigest()]
        return httpx.Response(200, json={
            "id": "resp-1", "model": body["model"], "output_text": json.dumps(observation),
            "usage": {"input_tokens": 1800, "output_tokens": 600, "total_tokens": 2400,
                      "input_tokens_details": {"cached_tokens": 100},
                      "output_tokens_details": {"reasoning_tokens": 250}}})

    def app(self, user=ADMIN):
        app = FastAPI()
        app.state.db_pool = object()

        @app.middleware("http")
        async def request_id(request, call_next):
            request.state.request_id = "benchmark-test"
            return await call_next(request)

        app.include_router(rb.router)
        app.dependency_overrides[require_user] = lambda: SimpleNamespace(user_id=user)
        return app

    def client(self, **kwargs):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app(**kwargs)), base_url="http://test")


class FakeConnection:
    def __init__(self, world: World, readonly: bool):
        self.world = world
        self.readonly = readonly

    async def fetch(self, sql, *args):
        self.world.statements.append((sql, self.readonly))
        assert sql == rb.CANDIDATES_SQL
        outcomes, games, limit, run_ids = args
        rows = [{k: v for k, v in row.items() if k != "_bytes"} for row in self.world.rows
                if row["outcome"] in outcomes and (run_ids is None or row["run_id"] in run_ids)]
        return rows[:limit]

    async def fetchval(self, sql, *args):
        self.world.statements.append((sql, self.readonly))
        assert sql.startswith("select tcg.record_recognition_benchmark_audit(")
        if not self.world.audit_function:
            raise asyncpg.UndefinedFunctionError("function tcg.record_recognition_benchmark_audit does not exist")
        self.world.audits.append((args[2], args[3]))
        return len(self.world.audits)

    async def execute(self, sql, *args):
        raise AssertionError(f"the benchmark must not execute statements: {sql}")


def run(coro):
    return asyncio.run(coro)


def body(**extra):
    return {"confirm": "RUN_VISION_BENCHMARK", "profile": "today", **extra}


async def post(world, payload, **kwargs):
    async with world.client(**kwargs) as client:
        return await client.post("/api/v1/recognition/benchmark/run", json=payload)


# --- access and refusals ------------------------------------------------------

@pytest.mark.parametrize("path,method", [("/candidates", "GET"), ("/profiles", "GET"), ("/run", "POST")])
def test_non_admin_is_refused_on_every_route(monkeypatch, path, method):
    world = World(monkeypatch, role="OWNER")

    async def go():
        async with world.client(user=SELLER) as client:
            return await client.request(method, "/api/v1/recognition/benchmark" + path, json=body())
    response = run(go())
    assert response.status_code == 403
    assert world.provider_calls == [] and world.downloads == [] and world.audits == []


@pytest.mark.parametrize("confirm", ["", "run_vision_benchmark", "YES", "RUN_VISION_BENCHMARK "])
def test_wrong_confirm_word_is_refused_before_anything_is_read(monkeypatch, confirm):
    world = World(monkeypatch)
    response = run(post(world, {**body(), "confirm": confirm}))
    assert response.status_code == 422
    assert world.statements == [] and world.provider_calls == []


def test_missing_confirm_is_refused(monkeypatch):
    world = World(monkeypatch)
    response = run(post(world, {"profile": "today"}))
    assert response.status_code == 422 and world.provider_calls == []


@pytest.mark.parametrize("variable", ["CI", "GITHUB_ACTIONS"])
def test_never_runs_in_ci(monkeypatch, variable):
    world = World(monkeypatch)
    monkeypatch.setenv(variable, "true")
    response = run(post(world, body()))
    assert response.status_code == 409 and "CI" in response.json()["detail"]
    assert world.provider_calls == [] and world.statements == []


def test_unknown_profile_and_bad_overrides_are_refused(monkeypatch):
    world = World(monkeypatch)
    for payload in (body(profile="fastest"), body(profile="custom", overrides={"image_detail": "huge"}),
                    body(profile="custom", overrides={"max_output_tokens": 10}),
                    body(profile="custom", overrides={"temperature": 0})):
        response = run(post(world, payload))
        assert response.status_code == 422, payload
    assert world.provider_calls == []


def test_refuses_before_paying_when_the_audit_migration_is_missing(monkeypatch):
    world = World(monkeypatch, audit_function=False)
    response = run(post(world, body()))
    assert response.status_code == 503 and "not applied" in response.json()["detail"]
    assert world.provider_calls == [] and world.downloads == []


def test_refuses_without_a_provider_key(monkeypatch):
    world = World(monkeypatch)
    world.settings.openai_api_key = ""
    response = run(post(world, body()))
    assert response.status_code == 409 and world.provider_calls == []


# --- the run ------------------------------------------------------------------

def test_run_measures_each_photo_and_reports_totals_tokens_and_settings(monkeypatch):
    world = World(monkeypatch)
    response = run(post(world, body()))
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["measured"] == 3 and report["not_run"] == [] and report["models_used"] == ["gpt-5.6-sol"]
    assert report["settings"] == {"image_detail": "high", "max_output_tokens": 3000, "reasoning_effort": None,
                                  "model": "gpt-5.6-sol", "fast_model": None}
    rows = {row["run_id"]: row for row in report["photos"]}
    pikachu, nami, luffy = (rows[str(UUID(int=i))] for i in (1, 2, 3))
    assert pikachu["checks"] == {"game": True, "card_number": True, "name": True, "language": True}
    assert nami["checks"]["card_number"] is False and nami["checks"]["language"] is None
    assert luffy["all_correct"] is True
    assert all(row["photo_matches_scan"] is True for row in report["photos"])
    summary = report["summary"]
    assert summary["photos"] == 3 and summary["all_correct_rate"] == round(2 / 3, 4)
    assert summary["field_accuracy"]["card_number"] == round(2 / 3, 4)
    assert summary["tokens"] == {"input_tokens": 5400, "cached_input_tokens": 300, "output_tokens": 1800,
                                 "reasoning_tokens": 750, "total_tokens": 7200}
    assert summary["request_ms"]["p50"] is not None and summary["wall_clock_ms"] is not None
    # The row without a stored URL was looked up in Shopify (read-only); the others were not.
    assert world.shopify_lookups == ["gid://shopify/MediaImage/1"]
    # No photo address, owner or photo hash in the response.
    text = response.text
    assert "cdn.shopify.com" not in text and "owner" not in text
    assert all(row["source_image_sha256"] not in text for row in world.rows)


def test_profile_and_overrides_reach_the_provider_request_and_change_no_setting(monkeypatch):
    world = World(monkeypatch)
    before = vars(world.settings).copy()
    response = run(post(world, body(profile="low-effort", overrides={"image_detail": "auto"})))
    assert response.status_code == 200
    assert {call["input"][0]["content"][1]["detail"] for call in world.provider_calls} == {"auto"}
    assert {json.dumps(call.get("reasoning")) for call in world.provider_calls} == {'{"effort": "low"}'}
    assert vars(world.settings) == before


def test_limit_is_capped_at_twenty(monkeypatch):
    world = World(monkeypatch, count=25)
    response = run(post(world, body(limit=500)))
    assert response.status_code == 200
    report = response.json()
    assert report["requested"] == 20 and report["limit_capped"] is True
    assert report["measured"] == 20 and len(world.provider_calls) == 20


def test_named_run_ids_measure_exactly_those_scans(monkeypatch):
    world = World(monkeypatch, count=6)
    chosen = [str(UUID(int=2)), str(UUID(int=5)), str(uuid4())]
    response = run(post(world, body(run_ids=chosen)))
    report = response.json()
    assert sorted(row["run_id"] for row in report["photos"]) == sorted(chosen[:2])
    assert report["run_ids_not_available"] == [chosen[2]]


def test_more_than_twenty_run_ids_are_refused(monkeypatch):
    world = World(monkeypatch)
    response = run(post(world, body(run_ids=[str(uuid4()) for _ in range(21)])))
    assert response.status_code == 422 and world.provider_calls == []


def test_no_writes_only_reads_in_read_only_transactions_and_one_audit_pair(monkeypatch):
    world = World(monkeypatch)
    assert run(post(world, body())).status_code == 200
    for sql, readonly in world.statements:
        lowered = sql.lower()
        if sql == rb.CANDIDATES_SQL:
            assert readonly is True
            assert not any(word in lowered for word in ("insert", "update ", "delete", "for update"))
        else:
            assert lowered.startswith("select tcg.record_recognition_benchmark_audit(")
    assert [action for action, _ in world.audits] == ["RECOGNITION_BENCHMARK_STARTED",
                                                     "RECOGNITION_BENCHMARK_FINISHED"]
    finished = world.audits[1][1]
    assert finished["profile"] == "today" and finished["photos_measured"] == 3
    assert finished["summary"]["photos"] == 3 and "photos" not in finished
    assert world.audits[0][1]["photos_requested"] == 3


def test_the_candidates_query_itself_cannot_write():
    sql = rb.CANDIDATES_SQL.lower()
    for word in ("insert ", "update ", "delete ", "truncate", "for update", "for share"):
        assert word not in sql


def test_only_one_benchmark_at_a_time(monkeypatch):
    world = World(monkeypatch, count=2)

    async def go():
        world.provider_gate = asyncio.Event()
        world.provider_started = asyncio.Event()
        first = asyncio.create_task(post(world, body()))
        await asyncio.wait_for(world.provider_started.wait(), 5)
        second = await post(world, body())
        calls_while_running = len(world.provider_calls)
        world.provider_gate.set()
        return await first, second, calls_while_running

    first, second, calls = run(go())
    assert second.status_code == 409 and "Another vision benchmark" in second.json()["detail"]
    assert first.status_code == 200 and first.json()["measured"] == 2
    assert calls <= 2 and len(world.provider_calls) == 2  # the refused run sent nothing
    assert [a for a, _ in world.audits].count("RECOGNITION_BENCHMARK_STARTED") == 1


def test_lock_is_released_after_a_failed_run(monkeypatch):
    world = World(monkeypatch)

    async def broken(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(rb, "measure", broken)
    response = run(post(world, body()))
    assert response.status_code == 502
    assert [a for a, _ in world.audits] == ["RECOGNITION_BENCHMARK_STARTED", "RECOGNITION_BENCHMARK_FINISHED"]
    assert world.audits[1][1]["status"] == "FAILED"
    assert not rb._run_lock.locked()


def test_time_budget_runs_fewer_photos_and_says_so(monkeypatch):
    world = World(monkeypatch, count=6)
    clock = {"now": 1000.0}
    monkeypatch.setattr(rb.time, "monotonic", lambda: clock["now"])
    original = world.provider

    async def slow(request):
        clock["now"] += 30.0  # each reading uses 30 s of the 90 s budget
        return await original(request)
    world.provider = slow
    response = run(post(world, body(concurrency=1)))
    report = response.json()
    assert response.status_code == 200
    assert 0 < report["measured"] < 6 and len(report["not_run"]) == 6 - report["measured"]
    assert len(world.provider_calls) == report["measured"]
    assert "budget" in report["message"] and report["summary"]["photos"] == report["measured"]


def test_a_missing_photo_is_reported_and_not_sent(monkeypatch):
    world = World(monkeypatch)

    async def gone(url):
        return None
    monkeypatch.setattr(rb, "_download_photo", gone)
    report = run(post(world, body())).json()
    assert world.provider_calls == []
    assert {row["error"] for row in report["photos"]} == {"PHOTO_NOT_FOUND"}


def test_photo_urls_outside_shopify_cdn_are_never_fetched(monkeypatch):
    world = World(monkeypatch, count=1)
    world.rows[0]["shopify_cdn_url"] = "https://evil.example/photo-0.jpg"

    async def no_lookup(gid):
        return "http://cdn.shopify.com/s/files/photo-0.jpg"  # not https
    monkeypatch.setattr(rb, "_shopify_file_url", no_lookup)
    report = run(post(world, body())).json()
    assert world.downloads == [] and report["photos"][0]["error"] == "PHOTO_NOT_FOUND"


def test_runs_with_production_like_environment_variables_present(monkeypatch):
    """Railway's pre-deploy has ~140 production variables. The route must use
    only what the test gives it and still reach no real service."""
    for name, value in {
        "RAILWAY_ENVIRONMENT": "production", "TCG_OPENAI_API_KEY": "sk-live-should-not-be-used",
        "TCG_RECOGNITION_MODEL": "some-other-model", "TCG_RECOGNITION_IMAGE_DETAIL": "low",
        "TCG_DATABASE_URL": "postgresql://prod.invalid/db", "DATABASE_URL": "postgresql://prod.invalid/db",
        "TCG_SHOPIFY_SHOP_DOMAIN": "prod.myshopify.com", "TCG_SHOPIFY_CLIENT_SECRET": "x",
    }.items():
        monkeypatch.setenv(name, value)
    world = World(monkeypatch)
    response = run(post(world, body()))
    assert response.status_code == 200, response.text
    assert {call["model"] for call in world.provider_calls} == {"gpt-5.6-sol"}
    assert {call["input"][0]["content"][1]["detail"] for call in world.provider_calls} == {"high"}


# --- candidates and profiles --------------------------------------------------

def test_candidates_are_read_only_and_carry_only_ids_and_card_identity(monkeypatch):
    world = World(monkeypatch, count=4)
    world.rows.append({**world.rows[0], "run_id": UUID(int=99)})  # same photo scanned twice

    async def go():
        async with world.client() as client:
            return await client.get("/api/v1/recognition/benchmark/candidates", params={"limit": 50})
    response = run(go())
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 4 and data["count_by_game"] == {"One Piece": 2, "Pokemon": 2}
    assert set(data["candidates"][0]) == {"run_id", "catalogue_id", "outcome", "confirmed_at", "game",
                                          "card_number", "name", "language"}
    assert [row["confirmed_at"] for row in data["candidates"]] == sorted(
        (row["confirmed_at"] for row in data["candidates"]), reverse=True)
    assert all(readonly for _, readonly in world.statements)
    assert world.provider_calls == [] and world.downloads == [] and world.audits == []


def test_candidates_limit_is_bounded(monkeypatch):
    world = World(monkeypatch)

    async def go():
        async with world.client() as client:
            return await client.get("/api/v1/recognition/benchmark/candidates", params={"limit": 5000})
    assert run(go()).status_code == 422


def test_profiles_lists_every_profile_with_what_it_changes(monkeypatch):
    world = World(monkeypatch)

    async def go():
        async with world.client() as client:
            return await client.get("/api/v1/recognition/benchmark/profiles")
    data = run(go()).json()
    names = [profile["name"] for profile in data["profiles"]]
    assert names == [*rb.PROFILES, "custom"]
    assert all(profile["changes"] for profile in data["profiles"])
    assert data["max_photos_per_run"] == 20 and data["confirm_word"] == "RUN_VISION_BENCHMARK"
    assert world.statements == [] and world.provider_calls == []
