"""Kept scan photos (owner decision 2 Dec 2026): private storage, retention, never public.

Fake object store and fake database only. The migration's database rules are
checked as text here and against PostgreSQL in tests/recognition_scan_photos_postgres.py.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks
from fastapi.dependencies.utils import get_dependant

from app import recognition
from app import recognition_scan_photos as photos
from app.object_storage import ObjectStorageConfig, ObjectStorageError, S3ObjectStorage

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATION = ROOT / "database" / "migrations" / "20261202233000_recognition_scan_photos.sql"
JPEG = b"\xff\xd8\xff\xe0" + b"scan-photo-bytes" * 100
SHA = hashlib.sha256(JPEG).hexdigest()
OWNER, RUN, USER, ACTOR = uuid4(), uuid4(), uuid4(), uuid4()


class _S3:
    def __init__(self):
        self.objects, self.puts, self.deletes = {}, [], []
        self.fail_put = self.fail_delete = False

    def _missing(self):
        error = Exception("missing")
        error.response = {"Error": {"Code": "NoSuchKey"}}
        return error

    def get_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise self._missing()
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **extra):  # noqa: N803
        if self.fail_put:
            raise ConnectionError("storage down")
        self.objects[Key] = Body.read()
        self.puts.append({"Key": Key, **extra})

    def delete_object(self, Bucket, Key):  # noqa: N803
        if self.fail_delete:
            raise ConnectionError("storage down")
        self.deletes.append(Key)
        self.objects.pop(Key, None)
        return {}

    def generate_presigned_url(self, *args, **kwargs):  # pragma: no cover - must never be reached
        raise AssertionError("a scan photo must never be signed")


def _storage():
    client = _S3()
    return S3ObjectStorage(ObjectStorageConfig("https://example.storage.supabase.co/storage/v1/s3", "bucket",
                                               "eu-west-2", "k", "s"), client=client), client


@pytest.fixture(autouse=True)
def switches_default(monkeypatch):
    # conftest strips TCG_* variables; set exactly what each test needs.
    monkeypatch.delenv(photos.KEEP_SWITCH, raising=False)
    monkeypatch.delenv(photos.CLEANUP_SWITCH, raising=False)


# --- private storage -------------------------------------------------------

def test_scan_photo_is_stored_privately_by_owner_and_scan_and_read_back_verified():
    storage, client = _storage()
    stored = storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=RUN, content_type="image/jpeg")
    assert stored["key"] == f"drop-rate/scan-photos/{OWNER}/{RUN}.jpg"
    assert stored["sha256"] == SHA and stored["size_bytes"] == len(JPEG)
    assert client.puts == [{"Key": stored["key"], "ContentType": "image/jpeg", "CacheControl": "no-store",
                            "Metadata": {"sha256": SHA}}]
    # retrying the same scan is idempotent: one object
    assert storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=RUN, content_type="image/jpeg") == stored
    assert len(client.puts) == 1
    assert storage.read_scan_photo(stored["key"], expected_sha256=SHA, expected_size=len(JPEG)) == JPEG
    # different bytes at the key are never overwritten or accepted
    client.objects[stored["key"]] = JPEG + b"x"
    with pytest.raises(ObjectStorageError):
        storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=RUN, content_type="image/jpeg")
    with pytest.raises(ObjectStorageError):
        storage.read_scan_photo(stored["key"], expected_sha256=SHA, expected_size=len(JPEG))


def test_scan_photo_storage_refuses_bad_identities_types_and_sizes():
    storage, _client = _storage()
    for kwargs in ({"owner_id": "../x", "run_id": RUN, "content_type": "image/jpeg"},
                   {"owner_id": OWNER, "run_id": "1", "content_type": "image/jpeg"},
                   {"owner_id": OWNER, "run_id": RUN, "content_type": "image/gif"}):
        with pytest.raises(ObjectStorageError):
            storage.put_scan_photo(JPEG, **kwargs)
    for data in (b"", b"x" * 12_000_001):
        with pytest.raises(ObjectStorageError):
            storage.put_scan_photo(data, owner_id=OWNER, run_id=RUN, content_type="image/jpeg")
    for key in (f"drop-rate/private-media/{SHA}.webp", f"drop-rate/scan-photos/{OWNER}/../{RUN}.jpg",
                f"other/scan-photos/{OWNER}/{RUN}.jpg", f"drop-rate/scan-photos/{OWNER}/{RUN}.gif"):
        with pytest.raises(ObjectStorageError):
            storage.read_scan_photo(key, expected_sha256=SHA, expected_size=len(JPEG))
        with pytest.raises(ObjectStorageError):
            storage.delete_scan_photo(key)


def test_delete_is_limited_to_scan_photos_and_idempotent():
    storage, client = _storage()
    stored = storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=RUN, content_type="image/jpeg")
    storage.delete_scan_photo(stored["key"])
    storage.delete_scan_photo(stored["key"])  # already gone: still fine
    assert client.deletes == [stored["key"], stored["key"]] and stored["key"] not in client.objects
    client.fail_delete = True
    with pytest.raises(ObjectStorageError):
        storage.delete_scan_photo(stored["key"])


# --- never public (owner rule: listings use stock images only) --------------

def test_a_kept_scan_photo_can_never_be_signed_or_made_public():
    storage, _client = _storage()
    stored = storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=RUN, content_type="image/jpeg")
    with pytest.raises(ObjectStorageError):
        storage.signed_media_url(stored["key"])
    # not under the public-facing media mirror either
    assert "/private-media/" not in stored["key"]
    with pytest.raises(ObjectStorageError):
        storage.read_verified_media(stored["key"], expected_sha256=SHA, expected_size=len(JPEG))


def test_no_listing_shopify_ebay_or_public_code_can_reach_a_kept_scan_photo():
    markers = re.compile(r"recognition_scan_photos|scan-photos/|read_scan_photo|put_scan_photo|scan_photo_key"
                         r"|kept_object_key")
    allowed = {"object_storage.py", "recognition_scan_photos.py", "recognition.py", "recognition_benchmark_api.py",
               "main.py",
               # Founder-only test-set freeze: asks whether a scan's photo record exists and is not deleted.
               "recognition_scoreboard.py",
               # Founder-only, read-only free-path benchmark: reads kept photo bytes server-side, never a link.
               "recognition_free_path_benchmark.py",
               # Keeps a kept scan's pre-read frames with its photo and only asks whether to keep (8 Dec 2026).
               "recognition_scan_frames.py",
               # Founder scan bench (8 Dec 2026): streams a kept photo's bytes server-side to founders
               # (no-store), never a link; reads only the row's key, hash and size.
               "scan_bench.py"}
    users = {path.name for path in APP.rglob("*.py") if markers.search(path.read_text(encoding="utf-8"))}
    assert users <= allowed, users - allowed
    # ...and that module can only ask that question: it never names where a photo is, reads one or signs one.
    scoreboard = (APP / "recognition_scoreboard.py").read_text(encoding="utf-8")
    for forbidden in ("object_key", "scan-photos/", "read_scan_photo", "put_scan_photo", "scan_photo_key",
                      "object_storage", "presign", "signed_url"):
        assert forbidden not in scoreboard, forbidden
    # recognition.py and main.py only schedule keeping and the cleanup; neither reads a kept photo back.
    for name in ("recognition.py", "main.py"):
        text = (APP / name).read_text(encoding="utf-8")
        assert "read_scan_photo" not in text and "kept_object_key" not in text and "scan-photos/" not in text
    # the benchmark answer and the static pages never carry the key, a link, or the table
    for path in (APP / "static").rglob("*"):
        if path.is_file() and path.suffix in {".js", ".html"}:
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert "scan-photos/" not in text and "recognition_scan_photos" not in text, path.name
    bench = (APP / "recognition_benchmark_api.py").read_text(encoding="utf-8")
    candidate = bench[bench.index("def _candidate("):bench.index("async def _load_candidates(")]
    assert "kept" not in candidate and "shopify_cdn_url" not in candidate


def test_stock_listing_image_module_is_unchanged_in_kind():
    # The listing picture comes only from stock images; it does not import storage reads of scans.
    text = (APP / "stock_listing_image.py").read_text(encoding="utf-8")
    assert "recognition_scan_photos" not in text and "read_scan_photo" not in text


# --- keeping a photo after the answer ----------------------------------------

class _Recorder:
    def __init__(self, *, fail=False):
        self.statements, self.fail = [], fail

    async def execute(self, sql, *args):
        if self.fail:
            raise RuntimeError("database refused")
        self.statements.append((sql, args))
        return "INSERT 0 1"


def _patch_db(monkeypatch, recorder, calls=None):
    @asynccontextmanager
    async def connection(pool, user_id, request_id, **kwargs):
        if calls is not None:
            calls.append((user_id, request_id))
        yield recorder

    monkeypatch.setattr(photos, "user_connection", connection)


async def _keep(storage, **overrides):
    kwargs = dict(owner_id=OWNER, run_id=RUN, data=JPEG, content_type="image/jpeg", sha256=SHA, storage=storage)
    kwargs.update(overrides)
    return await photos.keep_scan_photo(object(), USER, "req-1", **kwargs)


@pytest.mark.asyncio
async def test_keep_uploads_then_records_key_size_and_hash_as_the_seller(monkeypatch):
    storage, client = _storage()
    recorder, calls = _Recorder(), []
    _patch_db(monkeypatch, recorder, calls)
    assert await _keep(storage) == "KEPT"
    assert calls == [(USER, "req-1")]
    sql, args = recorder.statements[0]
    assert "insert into tcg.recognition_scan_photos" in sql and "on conflict (run_id) do nothing" in sql
    assert args == (RUN, OWNER, f"drop-rate/scan-photos/{OWNER}/{RUN}.jpg", "image/jpeg", len(JPEG), SHA)
    assert list(client.objects) == [args[2]]


@pytest.mark.asyncio
async def test_keep_is_idempotent_on_retry(monkeypatch):
    storage, client = _storage()
    recorder = _Recorder()
    _patch_db(monkeypatch, recorder)
    assert await _keep(storage) == "KEPT" and await _keep(storage) == "KEPT"
    assert len(client.puts) == 1


@pytest.mark.asyncio
async def test_failed_upload_logs_a_code_only_and_never_raises(monkeypatch, caplog):
    storage, client = _storage()
    client.fail_put = True
    recorder = _Recorder()
    _patch_db(monkeypatch, recorder)
    with caplog.at_level(logging.WARNING):
        assert await _keep(storage) == "UPLOAD_FAILED"
    assert recorder.statements == []
    assert "SCAN_PHOTO_KEEP_FAILED code=UPLOAD_ConnectionError" in caplog.text
    assert "scan-photos" not in caplog.text and SHA not in caplog.text and "storage.supabase.co" not in caplog.text


@pytest.mark.asyncio
async def test_failed_record_removes_the_unrecorded_object(monkeypatch, caplog):
    storage, client = _storage()
    _patch_db(monkeypatch, _Recorder(fail=True))
    with caplog.at_level(logging.WARNING):
        assert await _keep(storage) == "RECORD_FAILED"
    assert client.objects == {} and len(client.deletes) == 1
    assert "code=RECORD_RuntimeError" in caplog.text and "scan-photos" not in caplog.text


@pytest.mark.asyncio
async def test_wrong_hash_is_not_recorded(monkeypatch):
    storage, client = _storage()
    recorder = _Recorder()
    _patch_db(monkeypatch, recorder)
    assert await _keep(storage, sha256="0" * 64) == "HASH_MISMATCH"
    assert recorder.statements == [] and client.objects == {}


@pytest.mark.asyncio
async def test_switch_off_storage_off_and_unknown_type_keep_nothing(monkeypatch):
    storage, client = _storage()
    recorder = _Recorder()
    _patch_db(monkeypatch, recorder)
    assert await _keep(storage, content_type="image/gif") == "TYPE_NOT_KEPT"
    monkeypatch.setattr(photos, "configured_object_storage", lambda: None)
    assert await _keep(None) == "STORAGE_OFF"

    def broken():
        raise ObjectStorageError("Missing object storage configuration")

    monkeypatch.setattr(photos, "configured_object_storage", broken)
    assert await _keep(None) == "STORAGE_OFF"
    monkeypatch.setenv(photos.KEEP_SWITCH, "false")
    assert await _keep(storage) == "KEEP_OFF"
    assert client.puts == [] and recorder.statements == []


def _request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                           state=SimpleNamespace(request_id="req-9"))


def _kept():
    return {"owner_id": OWNER, "run_id": RUN,
            "image": SimpleNamespace(data=JPEG, mime_type="image/jpeg", sha256=SHA)}


@pytest.mark.parametrize("result,queued", [
    ({"run": {"status": "EXACT_CANDIDATE"}}, True),
    ({"run": {"status": "NEEDS_REVIEW"}}, True),
    ({"run": {"status": "NO_MATCH"}}, True),
    ({"run": {"status": "FAILED"}}, False),
    ({"run": {"status": "NEEDS_REVIEW"}, "book_result": {"x": 1}}, False),
    (None, False),
])
def test_only_answered_card_scans_are_queued(result, queued):
    tasks = BackgroundTasks()
    photos.schedule_keep(tasks, _request(), SimpleNamespace(user_id=USER), _kept(), result)
    assert len(tasks.tasks) == (1 if queued else 0)
    if queued:
        task = tasks.tasks[0]
        assert task.func is photos.keep_scan_photo
        assert task.kwargs == {"owner_id": OWNER, "run_id": RUN, "data": JPEG, "content_type": "image/jpeg",
                               "sha256": SHA}


def test_scheduling_never_raises_and_skips_replays():
    tasks = BackgroundTasks()
    photos.schedule_keep(tasks, _request(), SimpleNamespace(user_id=USER), {}, {"run": {"status": "NO_MATCH"}})
    photos.schedule_keep(None, _request(), SimpleNamespace(user_id=USER), _kept(), {"run": {"status": "NO_MATCH"}})
    photos.schedule_keep(tasks, None, None, {"owner_id": 1}, {"run": {"status": "NO_MATCH"}})  # broken input
    assert tasks.tasks == []


def test_scan_route_receives_background_tasks_from_fastapi():
    dependant = get_dependant(path="/resolve", call=recognition.recognize_card)
    assert dependant.background_tasks_param_name == "background_tasks"


@pytest.mark.asyncio
async def test_scan_answer_comes_first_and_queues_the_photo_after(monkeypatch):
    answer = {"run": {"id": str(RUN), "status": "NEEDS_REVIEW"}}

    async def fake_scan(payload, request, user, downloads, capacity, stack, *, kept):
        kept.update(_kept())
        return answer

    monkeypatch.setattr(recognition, "_recognize_card", fake_scan)
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(recognition, "scan_capacity", lambda settings: {"per_user_max_in_flight": 2})
    tasks = BackgroundTasks()
    payload = recognition.RecognitionRequest(image_data_url="data:image/jpeg;base64," + "A" * 120)
    result = await recognition.recognize_card(payload, _request(), SimpleNamespace(user_id=USER), tasks)
    assert result is answer and len(tasks.tasks) == 1   # queued, not yet run: the seller is not waiting on it

    # Even if storage is down when the task runs, nothing is raised.
    storage, client = _storage()
    client.fail_put = True
    monkeypatch.setattr(photos, "configured_object_storage", lambda: storage)
    _patch_db(monkeypatch, _Recorder())
    await tasks()


# --- retention cleanup -----------------------------------------------------------

class _CleanupDb:
    def __init__(self, due, states):
        self.due, self.states, self.calls = due, states, []

    async def fetch(self, sql, *args):
        self.calls.append(("fetch", sql, args))
        assert "tcg.recognition_scan_photos_due($1" in sql
        return self.due

    async def fetchval(self, sql, *args):
        self.calls.append(("fetchval", sql, args))
        if "retire_recognition_scan_photo" in sql:
            return self.states[args[0]]
        assert "recognition_scan_photo_object_removed" in sql
        return True


def _patch_cleanup(monkeypatch, db):
    @asynccontextmanager
    async def connection(pool, user_id, request_id, **kwargs):
        assert user_id == ACTOR
        yield db

    async def admin(connection):
        return None

    monkeypatch.setattr(photos, "user_connection", connection)
    monkeypatch.setattr(photos, "require_platform_admin", admin)


@pytest.mark.asyncio
async def test_cleanup_deletes_due_photos_and_keeps_ones_confirmed_meanwhile(monkeypatch):
    storage, client = _storage()
    runs = {name: uuid4() for name in ("rejected", "old", "closed", "confirmed_now", "retry")}
    for run in runs.values():
        storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=run, content_type="image/jpeg")
    key = lambda run: f"drop-rate/scan-photos/{OWNER}/{run}.jpg"  # noqa: E731
    due = [{"run_id": runs["rejected"], "object_key": key(runs["rejected"]), "reason": "REJECTED"},
           {"run_id": runs["old"], "object_key": key(runs["old"]), "reason": "NOT_CONFIRMED_30_DAYS"},
           {"run_id": runs["closed"], "object_key": key(runs["closed"]), "reason": "ACCOUNT_CLOSED"},
           {"run_id": runs["confirmed_now"], "object_key": key(runs["confirmed_now"]), "reason": "NOT_CONFIRMED_30_DAYS"},
           {"run_id": runs["retry"], "object_key": key(runs["retry"]), "reason": "REJECTED"}]
    states = {runs["rejected"]: "MARKED", runs["old"]: "MARKED", runs["closed"]: "MARKED",
              runs["confirmed_now"]: "NO_LONGER_DUE", runs["retry"]: "ALREADY_MARKED"}
    db = _CleanupDb(due, states)
    _patch_cleanup(monkeypatch, db)
    counts = await photos.cleanup_scan_photos(object(), ACTOR, storage=storage)
    assert counts == {"due": 5, "deleted": 4, "kept_after_recheck": 1, "failed": 0}
    assert list(client.objects) == [key(runs["confirmed_now"])]
    removed = [args[0] for kind, sql, args in db.calls if "object_removed" in sql]
    assert removed == [runs["rejected"], runs["old"], runs["closed"], runs["retry"]]
    # The run again is harmless (idempotent): nothing due, nothing deleted.
    db.due = []
    assert (await photos.cleanup_scan_photos(object(), ACTOR, storage=storage))["deleted"] == 0


@pytest.mark.asyncio
async def test_cleanup_storage_failure_is_retried_later_not_recorded_as_removed(monkeypatch, caplog):
    storage, client = _storage()
    run = uuid4()
    stored = storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=run, content_type="image/jpeg")
    db = _CleanupDb([{"run_id": run, "object_key": stored["key"], "reason": "REJECTED"}], {run: "MARKED"})
    _patch_cleanup(monkeypatch, db)
    client.fail_delete = True
    with caplog.at_level(logging.ERROR):
        counts = await photos.cleanup_scan_photos(object(), ACTOR, storage=storage)
    assert counts["failed"] == 1 and counts["deleted"] == 0
    assert not [call for call in db.calls if "object_removed" in call[1]]
    assert "SCAN_PHOTO_CLEANUP_FAILED" in caplog.text and "scan-photos" not in caplog.text


@pytest.mark.asyncio
async def test_cleanup_switch_and_missing_storage(monkeypatch):
    db = _CleanupDb([], {})
    _patch_cleanup(monkeypatch, db)
    monkeypatch.setenv(photos.CLEANUP_SWITCH, "false")
    assert (await photos.cleanup_scan_photos(object(), ACTOR))["skipped"] == "CLEANUP_OFF"
    monkeypatch.setenv(photos.CLEANUP_SWITCH, "true")
    monkeypatch.setattr(photos, "configured_object_storage", lambda: None)
    assert (await photos.cleanup_scan_photos(object(), ACTOR))["skipped"] == "STORAGE_OFF"
    assert db.calls == []


def test_switches_default_on():
    assert photos.keep_enabled() and photos.cleanup_enabled() and photos.exempt_enabled()


# --- founder / test-account exemption (8 Dec 2026, migration 20261208130000) ------

class _ListedSettings:
    live_pre_read_owner_ids = ("11111111-1111-4111-8111-111111111111", "not-a-uuid")
    capture_gate_owner_ids = ("22222222-2222-4222-8222-222222222222", "11111111-1111-4111-8111-111111111111")


def test_exempt_owners_are_the_existing_pre_read_and_capture_gate_lists():
    assert [str(owner) for owner in photos.exempt_owner_ids(_ListedSettings())] == [
        "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]

    class Broken:
        @property
        def live_pre_read_owner_ids(self):
            raise RuntimeError("boom")
    assert photos.exempt_owner_ids(Broken()) == []


@pytest.mark.asyncio
async def test_cleanup_passes_the_exempt_owners_to_both_database_steps(monkeypatch):
    storage, _ = _storage()
    run = uuid4()
    stored = storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=run, content_type="image/jpeg")
    db = _CleanupDb([{"run_id": run, "object_key": stored["key"], "reason": "REJECTED"}], {run: "MARKED"})
    _patch_cleanup(monkeypatch, db)
    monkeypatch.setattr(photos, "exempt_owner_ids", lambda settings=None: [UUID(int=7)])
    counts = await photos.cleanup_scan_photos(object(), ACTOR, storage=storage)
    assert counts["deleted"] == 1
    fetch = [call for call in db.calls if call[0] == "fetch"]
    retire = [call for call in db.calls if "retire_recognition_scan_photo" in call[1]]
    assert fetch == [("fetch", photos.DUE_EXEMPT_SQL, (photos.CLEANUP_BATCH, [UUID(int=7)]))]
    assert retire == [("fetchval", photos.RETIRE_EXEMPT_SQL, (run, [UUID(int=7)]))]


@pytest.mark.asyncio
async def test_exemption_switched_off_cleans_every_account_as_before(monkeypatch):
    storage, _ = _storage()
    run = uuid4()
    stored = storage.put_scan_photo(JPEG, owner_id=OWNER, run_id=run, content_type="image/jpeg")
    db = _CleanupDb([{"run_id": run, "object_key": stored["key"], "reason": "NOT_CONFIRMED_30_DAYS"}],
                    {run: "MARKED"})
    _patch_cleanup(monkeypatch, db)
    monkeypatch.setenv(photos.EXEMPT_SWITCH, "false")
    assert (await photos.cleanup_scan_photos(object(), ACTOR, storage=storage))["deleted"] == 1
    assert [call[1] for call in db.calls if call[0] == "fetch"] == [photos.DUE_SQL]
    assert [call[1] for call in db.calls if "retire" in call[1]] == [photos.RETIRE_SQL]


def test_exempt_migration_is_additive_and_keeps_closed_accounts_and_normal_sellers():
    sql = (MIGRATION.parent / "20261208130000_exempt_recognition_scan_photos.sql").read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert not re.search(r"\b(drop|alter|truncate)\b", body)
    assert "create or replace" not in body  # the original functions are untouched
    assert "when d.reason in ('rejected', 'not_confirmed_30_days')" in body  # never account_closed
    assert "o.owner_type = 'founder'" in body
    assert body.count("if not tcg.is_platform_admin() then") == 2
    assert "from public, anon, authenticated, tcg_api" in body  # the reason helper stays private


def test_cleanup_loop_is_started_with_the_other_hourly_jobs():
    main = (APP / "main.py").read_text(encoding="utf-8")
    assert "run_scan_photo_cleanup_loop" in main and "scan_photo_cleanup_enabled()" in main


# --- migration rules (text; PostgreSQL behaviour in recognition_scan_photos_postgres.py) ----

def test_migration_is_additive_private_and_cleanup_goes_through_admin_functions():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert not re.search(r"\bdrop\s+(table|function|column|policy|trigger|constraint)\b", body)
    assert not re.search(r"\btruncate\s+(table\s+)?tcg\.", body)
    assert "grant select, insert on tcg.recognition_scan_photos to tcg_api" in body
    assert "revoke update, delete, truncate on tcg.recognition_scan_photos from tcg_api" in body
    assert "enable row level security" in body
    assert "owner_id in (select id from tcg.owners)" in body
    for function in ("recognition_scan_photos_due", "retire_recognition_scan_photo",
                     "recognition_scan_photo_object_removed"):
        block = body[body.index(f"create function tcg.{function}("):]
        block = block[:block.index("create function", 10)] if "create function" in block[10:] else block
        assert "security definer" in block and "set search_path = ''" in block
        assert "if not tcg.is_platform_admin() then" in block
    # retention: confirmations keep, rejection and 30 days and closed accounts delete
    assert "'confirmed_top','corrected_to_candidate','corrected_by_search') then null" in body
    assert "'rejected_all' then 'rejected'" in body and "interval '30 days'" in body
    assert "not o.active then 'account_closed'" in body
    assert "for update" in body  # re-checked under a row lock inside the definer function
    assert "insert into tcg.audit_events" in body  # audited by trigger, as order labels are
    assert "private-media" not in body and "shopify" not in body
