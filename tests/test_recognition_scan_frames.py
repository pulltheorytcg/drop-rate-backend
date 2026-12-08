"""Kept live pre-read frames (scan bench, 8 Dec 2026): hold, pick the sharpest, keep privately, clean up.

Fake object store and fake database only. The table's rules run against
PostgreSQL in tests/recognition_scan_photos_postgres.py.
"""
from __future__ import annotations

import io
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image, ImageDraw, ImageFilter

from app import recognition_scan_frames as frames
from app.object_storage import SCAN_FRAMES_PER_SCAN, ObjectStorageError

from test_recognition_scan_photos import _storage

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATION = ROOT / "database" / "migrations" / "20261208140000_recognition_scan_frames.sql"
OWNER, RUN, USER, ACTOR = uuid4(), uuid4(), uuid4(), uuid4()


def strip(blur: float, label: str = "OP01-001") -> bytes:
    image = Image.new("RGB", (600, 120), "white")
    draw = ImageDraw.Draw(image)
    for x in range(10, 590, 24):
        draw.rectangle((x, 30, x + 10, 90), fill="black")
    draw.text((20, 5), label, fill="black")
    if blur:
        image = image.filter(ImageFilter.GaussianBlur(blur))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv(frames.KEEP_SWITCH, raising=False)
    frames._held.clear()
    yield
    frames._held.clear()


# --- hold and pick ---------------------------------------------------------------

def test_strips_are_held_per_user_for_a_short_while_and_taken_once():
    frames.remember(USER, b"a", {"number": "OP01-001", "confidence": 0.9}, now=100.0)
    frames.remember(USER, b"b", {"number": None}, now=130.0)
    frames.remember(uuid4(), b"other", {}, now=130.0)
    held = frames.take(USER, now=150.0)   # "a" is older than BUFFER_SECONDS (45 s)
    assert [(round(ago, 1), data, number) for ago, data, number, _ in held] == [(20.0, b"b", None)]
    assert frames.take(USER, now=150.0) == []   # taken once: the next scan never gets them


def test_hold_is_bounded_and_refuses_oversize_or_when_switched_off(monkeypatch):
    for index in range(frames.BUFFER_MAX + 10):
        frames.remember(USER, bytes([index % 250 + 1]), {}, now=100.0 + index * 0.1)
    assert len(frames.take(USER, now=106.0)) == frames.BUFFER_MAX
    frames.remember(USER, b"x" * 400_001, {}, now=1.0)
    frames.remember(USER, "not bytes", {}, now=1.0)  # type: ignore[arg-type]
    assert frames.take(USER, now=1.0) == []
    monkeypatch.setenv(frames.KEEP_SWITCH, "false")
    frames.remember(USER, b"y", {}, now=1.0)
    assert frames.take(USER, now=1.0) == []


def test_the_sharpest_five_are_picked_and_unreadable_strips_never():
    held = [(float(i), strip(blur), "OP01-001", 0.5) for i, blur in enumerate([0, 3, 0.5, 6, 1, 2, 4])]
    held.append((0.1, b"not an image", None, None))
    chosen = frames.pick(held)
    assert len(chosen) == SCAN_FRAMES_PER_SCAN == 5
    # the five least blurred (blur 0, 0.5, 1, 2, 3), never the two most blurred or the unreadable one
    assert {item["seconds_before_scan"] for item in chosen} == {0.0, 2.0, 4.0, 5.0, 1.0}
    sharp = [item["sharpness"] for item in chosen]
    assert sharp == sorted(sharp, reverse=True) and min(sharp) > 0
    assert frames.sharpness(b"not an image") == 0.0
    # a confidence outside 0..1 is dropped, never stored
    assert frames.pick([(0.0, strip(0), "x", 7.0)])[0]["confidence"] is None


# --- keep --------------------------------------------------------------------------

class _Db:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    async def execute(self, sql, *args):
        if self.fail:
            raise RuntimeError("db down")
        assert "insert into tcg.recognition_scan_frames" in sql
        self.rows.append(args)


def _patch_db(monkeypatch, db):
    @asynccontextmanager
    async def connection(pool, user_id, request_id, **kwargs):
        yield db
    monkeypatch.setattr(frames, "user_connection", connection)


@pytest.mark.asyncio
async def test_keep_stores_the_sharpest_frames_privately_and_records_them(monkeypatch):
    storage, client = _storage()
    db = _Db()
    _patch_db(monkeypatch, db)
    held = [(float(i), strip(blur), "OP01-001" if i == 0 else None, 0.8) for i, blur in enumerate([0, 5, 1, 3, 2, 4])]
    code = await frames.keep_frames(object(), USER, "r", owner_id=OWNER, run_id=RUN, held=held, storage=storage)
    assert code == "KEPT_5"
    keys = [put["Key"] for put in client.puts]
    assert keys == [f"drop-rate/scan-frames/{OWNER}/{RUN}/{i}.jpg" for i in range(5)]
    assert all(put["CacheControl"] == "no-store" and put["ContentType"] == "image/jpeg" for put in client.puts)
    assert [row[1] for row in db.rows] == [0, 1, 2, 3, 4]
    assert db.rows[0][8] == "OP01-001" and db.rows[0][7] == 0.0   # the sharpest is index 0
    for key in keys:
        with pytest.raises(ObjectStorageError):
            storage.signed_media_url(key)


@pytest.mark.asyncio
async def test_a_failed_record_removes_its_object_and_never_raises(monkeypatch, caplog):
    storage, client = _storage()
    _patch_db(monkeypatch, _Db(fail=True))
    with caplog.at_level(logging.WARNING):
        code = await frames.keep_frames(object(), USER, "r", owner_id=OWNER, run_id=RUN,
                                        held=[(1.0, strip(0), None, None)], storage=storage)
    assert code == "KEPT_0" and client.objects == {}
    assert "SCAN_FRAME_KEEP_FAILED code=RECORD_" in caplog.text and "scan-frames/" not in caplog.text


@pytest.mark.asyncio
async def test_nothing_held_or_storage_off_keeps_nothing(monkeypatch):
    storage, client = _storage()
    assert await frames.keep_frames(object(), USER, "r", owner_id=OWNER, run_id=RUN, held=[], storage=storage) \
        == "NO_FRAMES"
    monkeypatch.setattr(frames, "configured_object_storage", lambda: (_ for _ in ()).throw(ObjectStorageError("x")))
    assert await frames.keep_frames(object(), USER, "r", owner_id=OWNER, run_id=RUN,
                                    held=[(1.0, strip(0), None, None)]) == "STORAGE_OFF"
    assert client.puts == []


def test_frame_keys_are_bounded_to_five_per_scan():
    storage, _ = _storage()
    with pytest.raises(ObjectStorageError):
        storage.scan_frame_key(owner_id=OWNER, run_id=RUN, index=5)
    with pytest.raises(ObjectStorageError):
        storage.delete_scan_frame(f"drop-rate/scan-photos/{OWNER}/{RUN}.jpg")
    with pytest.raises(ObjectStorageError):
        storage.put_scan_frame(b"x" * 400_001, owner_id=OWNER, run_id=RUN, index=0)


# --- scheduling ----------------------------------------------------------------------

def _request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                           state=SimpleNamespace(request_id="req"))


KEPT_RESULT = {"run": {"status": "EXACT_CANDIDATE"}}


def test_schedule_takes_the_strips_now_and_only_for_kept_scans():
    from fastapi import BackgroundTasks
    user = SimpleNamespace(user_id=USER)
    frames.remember(USER, strip(0), {})
    tasks = BackgroundTasks()
    frames.schedule_keep(tasks, _request(), user, {"owner_id": OWNER, "run_id": RUN}, KEPT_RESULT)
    assert len(tasks.tasks) == 1 and tasks.tasks[0].kwargs["run_id"] == RUN
    assert frames.take(USER) == []
    # a scan whose photo is not kept (failed scan) drops the strips and keeps nothing
    frames.remember(USER, strip(0), {})
    tasks = BackgroundTasks()
    frames.schedule_keep(tasks, _request(), user, {"owner_id": OWNER, "run_id": RUN}, {"run": {"status": "FAILED"}})
    assert tasks.tasks == [] and frames.take(USER) == []
    # nothing held: nothing queued; broken input never raises
    frames.schedule_keep(tasks, _request(), user, {"owner_id": OWNER, "run_id": RUN}, KEPT_RESULT)
    frames.schedule_keep(None, None, None, None, None)
    assert tasks.tasks == []


def test_frames_are_scheduled_after_the_photo_and_strips_are_remembered_by_the_pre_read_route():
    text = (APP / "recognition.py").read_text(encoding="utf-8")
    assert text.index("schedule_scan_photo_keep(background_tasks") < text.index("schedule_scan_frames_keep(background_tasks")
    pre_read = (APP / "live_pre_read.py").read_text(encoding="utf-8")
    route = pre_read[pre_read.index("async def recognition_pre_read("):pre_read.index("async def judge_frame(")]
    # only after the founder/test-account check and a reader answer
    assert route.index("pre_read_allowed(") < route.index("remember(user.user_id, data, answer)")


# --- cleanup ---------------------------------------------------------------------------

class _CleanupDb:
    def __init__(self, due):
        self.due, self.removed = due, []

    async def fetch(self, sql, *args):
        assert sql == frames.DUE_SQL
        return self.due

    async def fetchval(self, sql, *args):
        assert sql == frames.REMOVED_SQL
        self.removed.append(args)
        return True


@pytest.mark.asyncio
async def test_cleanup_removes_frames_of_deleted_photos_and_retries_failures(monkeypatch, caplog):
    storage, client = _storage()
    stored = storage.put_scan_frame(strip(0), owner_id=OWNER, run_id=RUN, index=0)
    db = _CleanupDb([{"run_id": RUN, "frame_index": 0, "object_key": stored["key"]}])

    @asynccontextmanager
    async def connection(pool, user_id, request_id, **kwargs):
        assert user_id == ACTOR
        yield db

    async def admin(connection):
        return None
    monkeypatch.setattr(frames, "user_connection", connection)
    monkeypatch.setattr(frames, "require_platform_admin", admin)
    client.fail_delete = True
    with caplog.at_level(logging.ERROR):
        counts = await frames.cleanup_scan_frames(object(), ACTOR, storage=storage)
    assert counts == {"frames_due": 1, "frames_removed": 0, "frames_failed": 1} and db.removed == []
    assert "scan-frames/" not in caplog.text
    client.fail_delete = False
    counts = await frames.cleanup_scan_frames(object(), ACTOR, storage=storage)
    assert counts["frames_removed"] == 1 and db.removed == [(RUN, 0)] and client.objects == {}


def test_cleanup_loop_also_removes_frames():
    loop = (APP / "recognition_scan_photos.py").read_text(encoding="utf-8")
    assert "cleanup_scan_frames(pool, actor_user_id)" in loop


# --- migration and privacy -------------------------------------------------------------

def test_migration_is_additive_private_and_frames_go_with_their_photo():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert not re.search(r"\bdrop\s+(table|function|column|policy|trigger|constraint)\b", body)
    assert not re.search(r"\btruncate\s+(table\s+)?tcg\.", body)
    assert "grant select, insert on tcg.recognition_scan_frames to tcg_api" in body
    assert "revoke update, delete, truncate on tcg.recognition_scan_frames from tcg_api" in body
    assert "references tcg.recognition_scan_photos(run_id)" in body
    assert "frame_index between 0 and 4" in body and "size_bytes <= 400000" in body
    assert "p.deleted_at is not null" in body and body.count("if not tcg.is_platform_admin() then") == 2
    assert "insert into tcg.audit_events" in body


def test_no_listing_or_public_code_can_reach_a_kept_frame():
    markers = re.compile(r"recognition_scan_frames|scan-frames/|put_scan_frame|scan_frame_key")
    allowed = {"object_storage.py", "recognition_scan_frames.py", "recognition.py", "live_pre_read.py",
               "recognition_scan_photos.py"}
    users = {path.name for path in APP.rglob("*.py") if markers.search(path.read_text(encoding="utf-8"))}
    assert users <= allowed, users - allowed
    for path in (APP / "static").rglob("*"):
        if path.is_file() and path.suffix in {".js", ".html"}:
            assert "scan-frames/" not in path.read_text(encoding="utf-8", errors="ignore"), path.name
