"""Keep scan photos privately so scanning can be measured and tuned.

Owner decision 2 Dec 2026 ("Yes, keep them"). A card scan used to keep only
the photo's SHA-256, so the founder benchmark (recognition_benchmark_api.py)
had no real photos to read.

* **Keep:** after a scan has answered (a FastAPI background task, so the seller
  never waits for it), the photo goes to the private object store under
  ``<prefix>/scan-photos/<owner id>/<run id>.<ext>`` and one row is written to
  ``tcg.recognition_scan_photos`` (key, size, type, hash). Best effort: any
  failure logs ``SCAN_PHOTO_KEEP_FAILED code=...`` and nothing else happens;
  the scan already succeeded.
* **Retention:** an hourly cleanup (``run_scan_photo_cleanup_loop``) deletes a
  photo when the seller's latest feedback is a rejection, when there is no
  confirmation 30 days after the scan, or when the owner account is closed
  (inactive). Confirmed photos stay. Founder accounts and the listed test
  accounts (the live pre-read and capture-gate owner lists) are exempt from the
  rejection and 30-day rules, so the scan bench keeps their photos (8 Dec 2026,
  migration 20261208130000); a closed account is still cleaned up. The reason is decided and re-checked in the
  database (migration 20261202233000); the row is marked first, then the object
  is removed, then the removal is recorded. Every step is idempotent and a
  failed removal is retried on the next run. Rows are never deleted; the table's
  trigger copies every change to ``tcg.audit_events``.
* **Never public:** the photo is never signed, published or attached to a
  listing. Listings use stock images only (stock_listing_image.py); nothing in
  the listing, Shopify or eBay code reads this table or prefix
  (tests/test_recognition_scan_photos.py checks that).

Switches (all default on): ``TCG_SCAN_PHOTO_KEEP_ENABLED`` (store new photos),
``TCG_SCAN_PHOTO_CLEANUP_ENABLED`` (the retention cleanup) and
``TCG_SCAN_PHOTO_FOUNDER_EXEMPT_ENABLED`` (the founder/test-account exemption;
off = every account is cleaned up as before). Storage itself
needs ``TCG_OBJECT_STORE_ENABLED`` and the ``TCG_SUPABASE_STORAGE_*`` settings;
without them nothing is kept. Nothing here logs the photo, its key or a link.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .db import user_connection
from .object_storage import SCAN_PHOTO_TYPES, ObjectStorageError, configured_object_storage

log = logging.getLogger(__name__)

KEEP_SWITCH = "TCG_SCAN_PHOTO_KEEP_ENABLED"
CLEANUP_SWITCH = "TCG_SCAN_PHOTO_CLEANUP_ENABLED"
EXEMPT_SWITCH = "TCG_SCAN_PHOTO_FOUNDER_EXEMPT_ENABLED"
UPLOAD_TIMEOUT_SECONDS = 30.0
DELETE_TIMEOUT_SECONDS = 15.0
CLEANUP_BATCH = 200
CLEANUP_LOOP_SECONDS = 3600
CLEANUP_FIRST_DELAY_SECONDS = 900
# Scans that answered with one of these are worth keeping (a seller can
# confirm them). A FAILED scan has no reading to confirm.
KEEP_STATUSES = frozenset({"EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH"})

INSERT_SQL = """
insert into tcg.recognition_scan_photos(run_id,owner_id,object_key,content_type,size_bytes,sha256)
values ($1,$2,$3,$4,$5,$6)
on conflict (run_id) do nothing
"""
DUE_SQL = "select run_id,object_key,reason from tcg.recognition_scan_photos_due($1)"
RETIRE_SQL = "select tcg.retire_recognition_scan_photo($1)"
REMOVED_SQL = "select tcg.recognition_scan_photo_object_removed($1)"
# Founder and listed test accounts exempt from the rejection and 30-day rules.
DUE_EXEMPT_SQL = "select run_id,object_key,reason from tcg.recognition_scan_photos_due($1,$2::uuid[])"
RETIRE_EXEMPT_SQL = "select tcg.retire_recognition_scan_photo($1,$2::uuid[])"


def _switch(name: str) -> bool:
    return os.getenv(name, "true").strip().lower() not in {"false", "0", "no", "off"}


def keep_enabled() -> bool:
    return _switch(KEEP_SWITCH)


def cleanup_enabled() -> bool:
    return _switch(CLEANUP_SWITCH)


def exempt_enabled() -> bool:
    return _switch(EXEMPT_SWITCH)


def exempt_owner_ids(settings: Any = None) -> list[UUID]:
    """The existing founder/test allow-lists: live pre-read and capture-gate owners.

    Founder accounts themselves are recognised in the database (owner_type
    FOUNDER). No new list: these are the owners the free-first scanner and the
    capture gate already treat as test accounts. Never raises.
    """
    try:
        if settings is None:
            from .settings import get_settings  # noqa: PLC0415
            settings = get_settings()
        listed: set[UUID] = set()
        for name in ("live_pre_read_owner_ids", "capture_gate_owner_ids"):
            for value in getattr(settings, name, ()) or ():
                try:
                    listed.add(UUID(str(value)))
                except ValueError:
                    continue
        return sorted(listed, key=str)
    except Exception as exc:  # noqa: BLE001 - founders are still exempt in the database
        log.warning("SCAN_PHOTO_EXEMPT_LIST_FAILED type=%s", type(exc).__name__)
        return []


def _storage() -> Any | None:
    try:
        return configured_object_storage()
    except ObjectStorageError:
        return None


def keep_wanted(result: Any) -> bool:
    """Only card or sealed scans that answered; never a book scan or a failed one."""
    if not isinstance(result, dict) or result.get("book_result"):
        return False
    run = result.get("run")
    return isinstance(run, dict) and run.get("status") in KEEP_STATUSES


async def keep_scan_photo(pool: Any, user_id: Any, request_id: str, *, owner_id: Any, run_id: Any,
                          data: bytes, content_type: str, sha256: str, storage: Any = None) -> str:
    """Store one scan photo privately and record it. Never raises; returns a short code."""
    try:
        if not keep_enabled():
            return "KEEP_OFF"
        if content_type not in SCAN_PHOTO_TYPES:
            return "TYPE_NOT_KEPT"
        storage = storage if storage is not None else _storage()
        if storage is None:
            return "STORAGE_OFF"
        try:
            stored = await asyncio.wait_for(
                asyncio.to_thread(storage.put_scan_photo, data, owner_id=owner_id, run_id=run_id,
                                  content_type=content_type),
                UPLOAD_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - best effort, the scan already answered
            log.warning("SCAN_PHOTO_KEEP_FAILED code=UPLOAD_%s run_id=%s", type(exc).__name__, run_id)
            return "UPLOAD_FAILED"
        if stored.get("sha256") != sha256:
            log.warning("SCAN_PHOTO_KEEP_FAILED code=HASH_MISMATCH run_id=%s", run_id)
            await _remove_unrecorded(storage, stored.get("key"), run_id)
            return "HASH_MISMATCH"
        try:
            async with user_connection(pool, user_id, request_id) as connection:
                await connection.execute(INSERT_SQL, run_id, owner_id, stored["key"], content_type,
                                         int(stored["size_bytes"]), sha256)
        except Exception as exc:  # noqa: BLE001
            log.warning("SCAN_PHOTO_KEEP_FAILED code=RECORD_%s run_id=%s", type(exc).__name__, run_id)
            # An object with no row would never be cleaned up: remove it now.
            await _remove_unrecorded(storage, stored.get("key"), run_id)
            return "RECORD_FAILED"
        return "KEPT"
    except Exception as exc:  # noqa: BLE001 - never let keeping a photo break anything
        log.warning("SCAN_PHOTO_KEEP_FAILED code=UNEXPECTED_%s run_id=%s", type(exc).__name__, run_id)
        return "FAILED"


async def _remove_unrecorded(storage: Any, key: Any, run_id: Any) -> None:
    if not key:
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(storage.delete_scan_photo, key), DELETE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.warning("SCAN_PHOTO_ORPHAN_REMOVE_FAILED run_id=%s type=%s", run_id, type(exc).__name__)


def schedule_keep(background_tasks: Any, request: Any, user: Any, kept: dict[str, Any], result: Any) -> None:
    """Queue the photo to be kept after the answer is sent. Never raises."""
    try:
        if background_tasks is None or not kept or not keep_wanted(result) or not keep_enabled():
            return
        image = kept["image"]
        background_tasks.add_task(
            keep_scan_photo, request.app.state.db_pool, user.user_id, str(request.state.request_id),
            owner_id=kept["owner_id"], run_id=kept["run_id"], data=image.data,
            content_type=image.mime_type, sha256=image.sha256)
    except Exception as exc:  # noqa: BLE001
        log.warning("SCAN_PHOTO_KEEP_FAILED code=SCHEDULE_%s", type(exc).__name__)


async def cleanup_scan_photos(pool: Any, actor_user_id: Any, *, storage: Any = None,
                              limit: int = CLEANUP_BATCH) -> dict[str, int | str]:
    """Delete kept photos that are no longer useful. Runs as a platform admin."""
    counts: dict[str, int | str] = {"due": 0, "deleted": 0, "kept_after_recheck": 0, "failed": 0}
    if not cleanup_enabled():
        return {**counts, "skipped": "CLEANUP_OFF"}
    storage = storage if storage is not None else _storage()
    if storage is None:
        return {**counts, "skipped": "STORAGE_OFF"}
    actor = UUID(str(actor_user_id))
    request_id = f"scan-photo-cleanup:{uuid4()}"
    exempt = exempt_owner_ids() if exempt_enabled() else None
    async with user_connection(pool, actor, request_id) as connection:
        await require_platform_admin(connection)
        if exempt is None:
            due = list(await connection.fetch(DUE_SQL, limit))
        else:
            due = list(await connection.fetch(DUE_EXEMPT_SQL, limit, exempt))
    counts["due"] = len(due)
    for row in due:
        run_id = row["run_id"]
        try:
            async with user_connection(pool, actor, request_id) as connection:
                await require_platform_admin(connection)
                if exempt is None:
                    state = await connection.fetchval(RETIRE_SQL, run_id)
                else:
                    state = await connection.fetchval(RETIRE_EXEMPT_SQL, run_id, exempt)
            if state not in {"MARKED", "ALREADY_MARKED"}:
                counts["kept_after_recheck"] += 1
                continue
            await asyncio.wait_for(asyncio.to_thread(storage.delete_scan_photo, row["object_key"]),
                                   DELETE_TIMEOUT_SECONDS)
            async with user_connection(pool, actor, request_id) as connection:
                await require_platform_admin(connection)
                await connection.fetchval(REMOVED_SQL, run_id)
            counts["deleted"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the others; retried next run
            counts["failed"] += 1
            log.error("SCAN_PHOTO_CLEANUP_FAILED run_id=%s type=%s", run_id, type(exc).__name__)
    return counts


async def run_scan_photo_cleanup_loop(pool: Any, actor_user_id: str) -> None:
    """Hourly retention cleanup (same shape as the funds-release loop)."""
    await asyncio.sleep(CLEANUP_FIRST_DELAY_SECONDS)
    while True:
        try:
            counts = await cleanup_scan_photos(pool, actor_user_id)
            if cleanup_enabled():
                # A kept scan's pre-read frames go with its photo (recognition_scan_frames.py).
                from .recognition_scan_frames import cleanup_scan_frames  # noqa: PLC0415
                counts.update(await cleanup_scan_frames(pool, actor_user_id))
            if counts.get("due") or counts.get("failed") or counts.get("frames_due") or counts.get("frames_failed"):
                log.info("SCAN_PHOTO_CLEANUP %s", " ".join(f"{k}={v}" for k, v in counts.items()))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("SCAN_PHOTO_CLEANUP_LOOP_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(CLEANUP_LOOP_SECONDS)
