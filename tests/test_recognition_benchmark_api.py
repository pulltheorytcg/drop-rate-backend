"""Task 17d: the founder-only scan-vision benchmark routes, with fakes only.

The database is a fake connection that records every statement, the stored
photos come from a fake fetcher, and the AI provider is an httpx MockTransport.
Nothing here can reach a real service: the route's provider client and photo
fetcher are replaced in every test, and CI variables are cleared so the routes
behave the same on a laptop, in GitHub's checks and in Railway's pre-deploy.
"""
from __future__ import annotations

import asyncio
import io
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from app import access_control
from app import recognition_benchmark_api as bench_api
from app.auth import require_user

from test_recognition_vision_transport import observation_payload

BASE = "/api/v1/recognition/benchmark"
CONFIRM = {"confirm": "RUN_VISION_BENCHMARK"}
FOUNDER_OWNER = uuid4()
ADMIN_USER = uuid4()


def jpeg_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (600, 840), (20, 90, 160)).save(buffer, format="JPEG")
    return buffer.getvalue()


def candidate_row(index: int, *, system="POKEMON_TCG", number=None, name="Pikachu", language="EN"):
    return {
        "run_id": uuid4(), "scanned_at": datetime(2026, 12, 1, tzinfo=timezone.utc) - timedelta(minutes=index),
        "outcome": "CONFIRMED_TOP", "confirmed_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "catalogue_id": uuid4(), "name": name, "card_number": number or f"{index + 1}/198",
        "language": language, "system_code": system, "photo_asset_id": uuid4(),
        "shopify_cdn_url": f"https://cdn.shopify.com/s/files/1/scan-{index}.jpg",
    }


class FakeConnection:
    def __init__(self, world):
        self.world = world

    async def fetch(self, sql, *args):
        self.world.statements.append(("fetch", sql, args))
        if "from tcg.owner_memberships" in sql:  # ownership.current_owner for the audit row
            return [{"id": FOUNDER_OWNER, "display_name": "Founder", "owner_type": "FOUNDER", "founder_slot": 1,
                     "commission_bps": 0, "role": "PLATFORM_ADMIN"}]
        assert "tcg.recognition_feedback" in sql
        return self.world.rows[: args[2]]

    async def execute(self, sql, *args):
        self.world.statements.append(("execute", sql, args))
        # tcg_api may not write tcg.audit_events; the app's own audit table.
        assert "tcg.audit_events" not in sql.replace("marketplace_audit_events", "")
        if "insert into tcg.marketplace_audit_events(" in sql:
            if self.world.fail_audit:
                raise RuntimeError("audit table unavailable")
            self.world.audits.append({"owner_id": args[0], "actor_user_id": args[1], "action": args[2],
                                      "entity_type": args[3], "entity_id": args[4],
                                      "values": json.loads(args[5]), "notes": args[6]})
        return "INSERT 0 1"


class World:
    def __init__(self, monkeypatch, *, role="PLATFORM_ADMIN", rows=None):
        self.role = role
        self.rows = rows if rows is not None else [candidate_row(i) for i in range(3)]
        self.statements: list = []
        self.audits: list = []
        self.connections: list = []
        self.provider_calls: list = []
        self.photo_fetches: list = []
        self.fail_audit = False
        self.answer = lambda body: {"game": "Pokemon", "card_number": "1/198", "name_guess": "Pikachu",
                                    "language": "English"}
        self.gate: asyncio.Event | None = None
        self.clock = 1000.0
        self.seconds_per_call = 0.0

        @asynccontextmanager
        async def connection(pool, actor, request_id, **kwargs):
            self.connections.append(kwargs)
            yield FakeConnection(self)

        async def context(connection):
            return {"access_role": self.role}

        async def fetch_photo(url):
            self.photo_fetches.append(url)
            return jpeg_bytes()

        async def provider(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.provider_calls.append(body)
            if self.gate is not None:
                await self.gate.wait()
            self.clock += self.seconds_per_call
            observation = {**observation_payload(), "object_type": "CARD", "object_type_confidence": 0.99,
                           **self.answer(body)}
            return httpx.Response(200, json={
                "id": f"resp-{len(self.provider_calls)}", "model": body["model"],
                "usage": {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200,
                          "output_tokens_details": {"reasoning_tokens": 50}},
                "output_text": json.dumps(observation)})

        monkeypatch.setattr(access_control, "user_connection", connection)
        monkeypatch.setattr(access_control, "current_access_context", context)
        monkeypatch.setattr(bench_api, "user_connection", connection)
        monkeypatch.setattr(bench_api, "fetch_photo_bytes", fetch_photo)
        monkeypatch.setattr(bench_api, "provider_http_client",
                            lambda: httpx.AsyncClient(transport=httpx.MockTransport(provider)))
        monkeypatch.setattr(bench_api, "get_settings", lambda: SimpleNamespace(
            openai_api_key="sk-test-not-real", recognition_model="gpt-5.6-sol", recognition_image_detail="high",
            recognition_max_output_tokens=3000, recognition_reasoning_effort=None, recognition_fast_model=None))
        monkeypatch.setattr(bench_api, "_now", lambda: self.clock)

    def app(self) -> FastAPI:
        app = FastAPI()
        app.state.db_pool = object()
        app.dependency_overrides[require_user] = lambda: SimpleNamespace(user_id=ADMIN_USER)

        @app.middleware("http")
        async def request_id(request, call_next):
            request.state.request_id = "bench-test"
            return await call_next(request)

        app.include_router(bench_api.router)
        return app

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app()), base_url="http://test",
                                 timeout=30)


@pytest.fixture(autouse=True)
def not_in_ci(monkeypatch):
    for name in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_every_route_before_any_data_or_paid_call(monkeypatch):
    world = World(monkeypatch, role="OWNER")
    async with world.client() as client:
        responses = [await client.get(f"{BASE}/profiles"), await client.get(f"{BASE}/candidates"),
                     await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2})]
    assert [response.status_code for response in responses] == [403, 403, 403]
    assert world.statements == [] and world.provider_calls == [] and world.photo_fetches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"confirm": "yes"}, {"confirm": "run_vision_benchmark"}])
async def test_wrong_or_missing_confirm_word_is_refused(monkeypatch, body):
    world = World(monkeypatch)
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**body, "limit": 2})
    assert response.status_code == 422
    assert world.provider_calls == [] and world.audits == [] and world.statements == []


@pytest.mark.asyncio
async def test_unknown_profile_and_bad_overrides_are_refused(monkeypatch):
    world = World(monkeypatch)
    async with world.client() as client:
        unknown = await client.post(f"{BASE}/run", json={**CONFIRM, "profile": "turbo"})
        bad_detail = await client.post(f"{BASE}/run", json={**CONFIRM, "overrides": {"image_detail": "huge"}})
        extra = await client.post(f"{BASE}/run", json={**CONFIRM, "overrides": {"temperature": 2}})
    assert [unknown.status_code, bad_detail.status_code, extra.status_code] == [422, 422, 422]
    assert world.provider_calls == []


@pytest.mark.asyncio
async def test_limit_is_capped_at_twenty_photos(monkeypatch):
    world = World(monkeypatch, rows=[candidate_row(i) for i in range(30)])
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 50})
    assert response.status_code == 200
    report = response.json()
    assert report["photos_requested"] == 50 and report["photos_planned"] == 20 and report["photos_read"] == 20
    assert len(world.provider_calls) == 20
    assert any("at most 20" in note for note in report["notes"])
    candidate_query = [args for kind, sql, args in world.statements if kind == "fetch"]
    assert candidate_query[0][2] == 20


@pytest.mark.asyncio
async def test_run_scores_with_harness_and_reports_settings_tokens_and_timing(monkeypatch):
    rows = [candidate_row(0, number="1/198"), candidate_row(1, number="2/198")]
    world = World(monkeypatch, rows=rows)
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "profile": "low-effort", "limit": 2,
                                                          "overrides": {"max_output_tokens": 1500}})
    assert response.status_code == 200
    report = response.json()
    assert report["settings"] == {"image_detail": "high", "max_output_tokens": 1500, "reasoning_effort": "low",
                                  "model": "gpt-5.6-sol", "fast_model": None}
    assert report["models_used"] == ["gpt-5.6-sol"] and report["matches_live_settings"] is False
    by_run = {row["run_id"]: row for row in report["photos"]}
    first, second = by_run[str(rows[0]["run_id"])], by_run[str(rows[1]["run_id"])]
    assert first["checks"] == {"game": True, "card_number": True, "name": True, "language": True}
    assert second["checks"]["card_number"] is False and second["all_correct"] is False
    assert report["summary"]["all_correct_rate"] == 0.5
    assert report["summary"]["field_accuracy"]["card_number"] == 0.5
    assert report["summary"]["request_ms"]["mean"] is not None
    assert report["tokens"] == {"input_tokens": 2000, "output_tokens": 400, "reasoning_tokens": 100,
                                "total_tokens": 2400}
    sent = world.provider_calls[0]
    assert sent["max_output_tokens"] == 1500 and sent["input"][0]["content"][1]["detail"] == "high"
    assert "sk-test" not in response.text and "cdn.shopify.com" not in response.text


@pytest.mark.asyncio
async def test_run_never_writes_to_recognition_tables_and_reads_in_a_read_only_snapshot(monkeypatch):
    world = World(monkeypatch)
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 3})
    assert response.status_code == 200
    writes = [sql for kind, sql, _ in world.statements if kind == "execute"]
    assert writes and all("insert into tcg.marketplace_audit_events(" in sql for sql in writes)
    for _, sql, _ in world.statements:
        lowered = " ".join(sql.lower().split())
        assert not any(verb in lowered for verb in ("insert into tcg.recognition", "update tcg.", "delete from"))
    candidate_reads = [kwargs for kwargs in world.connections if kwargs.get("readonly_snapshot")]
    assert candidate_reads, "the candidate query must use a read-only snapshot"


@pytest.mark.asyncio
async def test_audit_rows_bracket_the_run_and_the_started_row_comes_before_any_paid_call(monkeypatch):
    world = World(monkeypatch)
    order = []
    original_provider = bench_api.provider_http_client

    def provider_client():
        order.append(("provider_client", len(world.audits)))
        return original_provider()

    monkeypatch.setattr(bench_api, "provider_http_client", provider_client)
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "profile": "auto-detail", "limit": 3})
    assert response.status_code == 200 and response.json()["audit_recorded"] is True
    assert order == [("provider_client", 1)]
    started, finished = world.audits
    assert started["action"] == "RECOGNITION_VISION_BENCHMARK_STARTED"
    assert finished["action"] == "RECOGNITION_VISION_BENCHMARK_FINISHED"
    assert started["entity_id"] == finished["entity_id"]
    for row in (started, finished):
        assert row["owner_id"] == FOUNDER_OWNER and row["entity_type"] == "RECOGNITION_BENCHMARK"
        assert row["actor_user_id"] == ADMIN_USER and row["notes"]
        assert row["values"]["request_id"]
    assert finished["values"]["profile"] == "auto-detail" and finished["values"]["photos_read"] == 3
    assert finished["values"]["summary"]["all_correct_rate"] is not None
    assert finished["values"]["tokens"]["total_tokens"] == 3600


@pytest.mark.asyncio
async def test_no_paid_call_when_the_started_audit_row_cannot_be_written(monkeypatch):
    world = World(monkeypatch)
    world.fail_audit = True
    async with world.client() as client:
        with pytest.raises(RuntimeError):
            await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2})
    assert world.provider_calls == [] and world.photo_fetches == []
    assert not bench_api._RUN_LOCK.locked()


@pytest.mark.asyncio
async def test_a_second_run_is_refused_while_one_is_running(monkeypatch):
    world = World(monkeypatch)
    world.gate = asyncio.Event()
    async with world.client() as client:
        first = asyncio.create_task(client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2}))
        for _ in range(200):
            if world.provider_calls:
                break
            await asyncio.sleep(0.01)
        assert world.provider_calls, "the first run should be waiting on the provider"
        second = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2})
        assert second.status_code == 409 and "already running" in second.json()["detail"]
        world.gate.set()
        assert (await first).status_code == 200
        third = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 1})
    assert third.status_code == 200


@pytest.mark.asyncio
async def test_time_budget_reads_fewer_photos_and_says_so(monkeypatch):
    world = World(monkeypatch, rows=[candidate_row(i) for i in range(10)])
    world.seconds_per_call = 30.0
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 10, "concurrency": 1})
    report = response.json()
    assert response.status_code == 200
    assert 0 < report["photos_read"] < 10
    assert len(report["skipped_for_time"]) == 10 - report["photos_read"]
    assert len(world.provider_calls) == report["photos_read"]
    assert any("budget" in note for note in report["notes"])


@pytest.mark.asyncio
async def test_pinned_run_ids_reuse_the_same_photos_and_name_unusable_ones(monkeypatch):
    rows = [candidate_row(i) for i in range(5)]
    world = World(monkeypatch, rows=rows)
    pinned = [str(rows[3]["run_id"]), str(rows[1]["run_id"])]
    stranger = str(uuid4())
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "run_ids": [*pinned, stranger]})
    report = response.json()
    assert report["run_ids"] == pinned and report["not_usable_run_ids"] == [stranger]
    assert world.photo_fetches == [rows[3]["shopify_cdn_url"], rows[1]["shopify_cdn_url"]]


@pytest.mark.asyncio
async def test_refused_in_ci_and_without_a_provider_key(monkeypatch):
    world = World(monkeypatch)
    monkeypatch.setenv("CI", "true")
    async with world.client() as client:
        in_ci = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 1})
    monkeypatch.delenv("CI")
    monkeypatch.setattr(bench_api, "get_settings", lambda: SimpleNamespace(openai_api_key="", recognition_model="m"))
    async with world.client() as client:
        no_key = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 1})
    assert in_ci.status_code == 409 and "CI" in in_ci.json()["detail"]
    assert no_key.status_code == 409
    assert world.provider_calls == [] and world.audits == []


@pytest.mark.asyncio
async def test_photo_that_cannot_be_loaded_is_an_error_row_not_a_paid_call(monkeypatch):
    world = World(monkeypatch, rows=[candidate_row(0)])

    async def gone(url):
        raise bench_api.PhotoUnavailable("PHOTO_HTTP_404")

    monkeypatch.setattr(bench_api, "fetch_photo_bytes", gone)
    async with world.client() as client:
        report = (await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 1})).json()
    assert report["photos"][0]["error"] == "PHOTO_HTTP_404" and world.provider_calls == []
    assert report["summary"]["errors"] == 1


@pytest.mark.asyncio
async def test_candidates_list_ids_and_identity_only_with_counts_per_game(monkeypatch):
    rows = [candidate_row(0), candidate_row(1, system="ONE_PIECE_CARD_GAME", number="OP01-016", name="Nami",
                                            language="Japanese"),
            candidate_row(2, language="Klingon")]
    world = World(monkeypatch, rows=rows)
    async with world.client() as client:
        response = await client.get(f"{BASE}/candidates", params={"limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 3 and body["per_game"] == {"Pokemon": 2, "One Piece": 1}
    first = body["candidates"][0]
    assert set(first) == {"run_id", "catalogue_id", "outcome", "scanned_at", "game", "card_number", "name",
                          "language"}
    assert first["language"] == "English" and body["candidates"][1]["language"] == "Japanese"
    assert body["candidates"][2]["language"] == ""  # not a scan language: not checked
    assert "cdn.shopify.com" not in response.text
    kind, sql, args = world.statements[0]
    assert set(args[0]) == {"CONFIRMED_TOP", "CORRECTED_TO_CANDIDATE", "CORRECTED_BY_SEARCH"}
    assert "REJECTED_ALL" not in args[0] and args[2] == 5


def test_candidate_query_requires_a_confirmation_a_stored_photo_and_a_known_identity():
    sql = " ".join(bench_api.CANDIDATES_SQL.split())
    # latest label per scan wins (a later rejection supersedes an earlier confirmation)
    assert "distinct on (f.run_id)" in sql and "order by f.run_id,f.created_at desc" in sql
    assert "l.outcome=any($1::text[])" in sql
    # the photo must still be stored: the seller's saved photo with exactly the scanned bytes
    assert "join lateral" in sql and "m.content_sha256=r.source_image_sha256" in sql
    for condition in ("m.source_status='ACTIVE'", "m.approval_status<>'REJECTED'",
                      "m.shopify_file_status='READY'", "m.shopify_cdn_url is not null",
                      "m.owner_id=r.owner_id", "m.scope='INVENTORY_ITEM'"):
        assert condition in sql
    # identity known: a CARD with a printed number in a game the scanner knows
    assert "cp.product_type='CARD'" in sql and "pr.system_code=any($2::text[])" in sql
    assert "nullif(btrim(coalesce(cp.card_number,'')),'') is not null" in sql
    assert "order by scanned_at desc" in sql
    assert " for update" not in sql and "for share" not in sql


@pytest.mark.asyncio
async def test_profiles_list_every_harness_profile_with_what_it_changes(monkeypatch):
    world = World(monkeypatch)
    async with world.client() as client:
        response = await client.get(f"{BASE}/profiles")
    body = response.json()
    names = [profile["name"] for profile in body["profiles"]]
    assert names == list(bench_api.PROFILES)
    assert all(profile["changes"] for profile in body["profiles"])
    assert body["live_settings"]["model"] == "gpt-5.6-sol" and "sk-" not in response.text
    assert body["max_photos"] == 20


# --- kept scan photos (owner decision 2 Dec 2026, recognition_scan_photos.py) ---

def kept_row(index: int, *, saved_photo: bool = False):
    row = candidate_row(index)
    data = jpeg_bytes()
    import hashlib
    row.update(kept_object_key=f"drop-rate/scan-photos/{uuid4()}/{row['run_id']}.jpg",
               kept_sha256=hashlib.sha256(data).hexdigest(), kept_size_bytes=len(data))
    if not saved_photo:
        row.update(photo_asset_id=None, shopify_cdn_url=None)
    return row


class FakeScanPhotoStore:
    def __init__(self, *, fail=False):
        self.reads: list = []
        self.fail = fail

    def read_scan_photo(self, key, *, expected_sha256, expected_size):
        self.reads.append((key, expected_sha256, expected_size))
        if self.fail:
            raise bench_api.ObjectStorageError("Stored scan photo unavailable")
        return jpeg_bytes()


@pytest.mark.asyncio
async def test_kept_scan_photo_is_read_server_side_from_private_storage(monkeypatch):
    rows = [kept_row(0), kept_row(1, saved_photo=True)]
    world = World(monkeypatch, rows=rows)
    store = FakeScanPhotoStore()
    monkeypatch.setattr(bench_api, "scan_photo_storage", lambda: store)
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2})
        listed = await client.get(f"{BASE}/candidates", params={"limit": 5})
    report = response.json()
    assert response.status_code == 200 and report["photos_read"] == 2
    assert [read[0] for read in store.reads] == [rows[0]["kept_object_key"], rows[1]["kept_object_key"]]
    assert world.photo_fetches == []  # the kept photo is preferred; no CDN request
    assert all(photo.get("error") is None for photo in report["photos"])
    # neither the answer nor the audit rows carry the private key, hash or any link
    for text in (response.text, listed.text, json.dumps(world.audits, default=str)):
        assert "scan-photos" not in text and rows[0]["kept_sha256"] not in text and "https://" not in text
    # every existing rule still holds: read-only snapshot for the candidate read, two audit rows
    assert {"readonly_snapshot": True} in world.connections
    assert [audit["action"] for audit in world.audits] == [bench_api.AUDIT_STARTED, bench_api.AUDIT_FINISHED]


@pytest.mark.asyncio
async def test_kept_photo_unavailable_falls_back_to_saved_photo_or_is_an_error_row(monkeypatch):
    rows = [kept_row(0, saved_photo=True), kept_row(1)]
    world = World(monkeypatch, rows=rows)
    monkeypatch.setattr(bench_api, "scan_photo_storage", lambda: FakeScanPhotoStore(fail=True))
    async with world.client() as client:
        report = (await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2})).json()
    by_id = {photo["run_id"]: photo for photo in report["photos"]}
    assert by_id[str(rows[0]["run_id"])].get("error") is None
    assert world.photo_fetches == [rows[0]["shopify_cdn_url"]]
    assert by_id[str(rows[1]["run_id"])]["error"] == "KEPT_PHOTO_UNAVAILABLE"
    assert len(world.provider_calls) == 1  # no paid call for a photo that could not be read


@pytest.mark.asyncio
async def test_kept_photo_with_storage_switched_off_is_an_error_row(monkeypatch):
    world = World(monkeypatch, rows=[kept_row(0)])
    monkeypatch.setattr(bench_api, "scan_photo_storage", lambda: None)
    async with world.client() as client:
        report = (await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 1})).json()
    assert report["photos"][0]["error"] == "KEPT_PHOTO_STORAGE_OFF" and world.provider_calls == []


def test_candidate_query_accepts_a_kept_photo_that_is_not_deleted():
    sql = " ".join(bench_api.CANDIDATES_SQL.split())
    assert "left join tcg.recognition_scan_photos kept on kept.run_id=r.id" in sql
    for condition in ("kept.owner_id=r.owner_id", "kept.sha256=r.source_image_sha256", "kept.deleted_at is null"):
        assert condition in sql
    assert "left join lateral" in sql
    assert "and (kept.run_id is not null or photo.id is not null)" in sql


# --- fixed test set v1 (package 24-B, recognition_scoreboard.py) ---

@pytest.fixture
def test_set_table(monkeypatch):
    """Whether migration 20261204103000 is applied, as the route sees it."""
    state = {"ready": True}

    async def ready(connection):
        return state["ready"]

    monkeypatch.setattr(bench_api, "pick_capture_ready", ready)
    return state


def candidate_fetches(world):
    return [(sql, args) for kind, sql, args in world.statements
            if kind == "fetch" and "tcg.recognition_feedback" in sql]


@pytest.mark.asyncio
async def test_fixed_test_set_reads_only_that_set_and_up_to_two_hundred_photos(monkeypatch, test_set_table):
    world = World(monkeypatch, rows=[candidate_row(i) for i in range(30)])
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 500, "test_set": "v1"})
    report = response.json()
    assert response.status_code == 200
    assert report["test_set"] == "v1" and report["photos_planned"] == 30 and report["photos_read"] == 30
    assert any("at most 200" in note for note in report["notes"])
    sql, args = candidate_fetches(world)[0]
    assert args[2] == 200 and args[3] == "v1"
    assert "from tcg.recognition_test_set_runs t where t.test_set=$4 and t.run_id=r.id" in " ".join(sql.split())
    assert world.audits[0]["action"] == bench_api.AUDIT_STARTED and world.audits[0]["values"]["test_set"] == "v1"


@pytest.mark.asyncio
async def test_without_the_test_set_the_cap_stays_twenty_and_the_set_table_is_not_read(monkeypatch, test_set_table):
    rows = [candidate_row(i) for i in range(30)]
    world = World(monkeypatch, rows=rows)
    async with world.client() as client:
        capped = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 200})
        too_many = await client.post(f"{BASE}/run", json={**CONFIRM,
                                                          "run_ids": [str(row["run_id"]) for row in rows[:21]]})
    assert capped.json()["photos_read"] == 20 and capped.json()["test_set"] is None
    sql, args = candidate_fetches(world)[0]
    assert len(args) == 3 and "recognition_test_set_runs" not in sql
    assert too_many.status_code == 422 and "At most 20" in too_many.json()["detail"]
    assert len(world.provider_calls) == 20, "the refused request made no paid call"


@pytest.mark.asyncio
async def test_more_than_twenty_named_scans_need_the_test_set_and_never_more_than_two_hundred(
        monkeypatch, test_set_table):
    rows = [candidate_row(i) for i in range(25)]
    world = World(monkeypatch, rows=rows)
    ids = [str(row["run_id"]) for row in rows]
    async with world.client() as client:
        named = await client.post(f"{BASE}/run", json={**CONFIRM, "run_ids": ids, "test_set": "v1"})
        over = await client.post(f"{BASE}/run", json={**CONFIRM, "test_set": "v1",
                                                      "run_ids": [str(uuid4()) for _ in range(201)]})
    assert named.status_code == 200 and named.json()["photos_read"] == 25 and named.json()["run_ids"] == ids
    assert over.status_code == 422
    assert len(world.provider_calls) == 25


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"test_set": "v1"}, {"confirm": "yes", "test_set": "v1"},
                                  {**CONFIRM, "test_set": "v2"}, {**CONFIRM, "test_set": "latest"},
                                  {**CONFIRM, "test_set": ""}])
async def test_test_set_still_needs_the_confirm_word_and_only_v1_exists(monkeypatch, test_set_table, body):
    world = World(monkeypatch)
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json=body)
    assert response.status_code == 422
    assert world.provider_calls == [] and world.audits == [] and world.statements == []


@pytest.mark.asyncio
async def test_test_set_before_the_migration_or_before_freezing_is_refused_without_a_paid_call(
        monkeypatch, test_set_table):
    test_set_table["ready"] = False
    world = World(monkeypatch)
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "test_set": "v1"})
    assert response.status_code == 409 and "20261204103000" in response.json()["detail"]
    assert world.provider_calls == [] and world.audits == [] and candidate_fetches(world) == []

    test_set_table["ready"] = True
    world = World(monkeypatch, rows=[])
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "test_set": "v1"})
    assert response.status_code == 409 and "freeze it first" in response.json()["detail"]
    assert world.provider_calls == [] and world.audits == []


@pytest.mark.asyncio
async def test_a_test_set_run_is_also_one_at_a_time_and_keeps_the_time_budget(monkeypatch, test_set_table):
    world = World(monkeypatch, rows=[candidate_row(i) for i in range(10)])
    world.gate = asyncio.Event()
    async with world.client() as client:
        first = asyncio.create_task(client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2, "test_set": "v1"}))
        while not world.provider_calls:
            await asyncio.sleep(0.01)
        second = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 2, "test_set": "v1"})
        world.gate.set()
        assert (await first).status_code == 200
    assert second.status_code == 409 and "already running" in second.json()["detail"]

    world = World(monkeypatch, rows=[candidate_row(i) for i in range(10)])
    world.seconds_per_call = 30.0
    async with world.client() as client:
        response = await client.post(f"{BASE}/run", json={**CONFIRM, "limit": 10, "concurrency": 1,
                                                          "test_set": "v1"})
    report = response.json()
    assert 0 < report["photos_read"] < 10 and len(report["skipped_for_time"]) == 10 - report["photos_read"]


@pytest.mark.asyncio
async def test_profiles_say_both_caps(monkeypatch):
    world = World(monkeypatch)
    async with world.client() as client:
        body = (await client.get(f"{BASE}/profiles")).json()
    assert (body["max_photos"], body["max_photos_fixed_test_set"]) == (20, 200)


def test_test_set_filter_is_added_to_the_same_guarded_query():
    plain, fixed = bench_api.candidates_sql(True), bench_api.candidates_sql(True, test_set=True)
    assert "{test" not in plain + fixed and "{label" not in plain + fixed
    assert fixed.replace(bench_api.TEST_SET_FILTER, "true") == plain, "nothing else about the query changes"
    assert "(l.label_provenance is null or" in fixed and "kept.deleted_at is null" in fixed
