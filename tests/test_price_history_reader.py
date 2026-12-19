"""Price history read back from our own archives, and the engine's trend input (19 Dec 2026).

Archive files are made with the writers' own code: reference_history_archive.export_snapshot (gzip
NDJSON + manifest, uploaded with put_verified_file) and cardmarket_guide_archive.compact (uploaded
with put_price_archive), into an in-memory S3 client behind the real S3ObjectStorage.
"""
from __future__ import annotations

import asyncio
import copy
import gzip
import hashlib
import io
import json
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app import cardmarket_guide_archive as cga
from app import drop_rate_estimates as dre
from app import price_history_reader as phr
from app import reference_history_archive as rha
from app.object_storage import ObjectStorageConfig, S3ObjectStorage

import drop_rate_estimates_golden_rows as golden

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
ACTOR = uuid4()
MIGRATION = (ROOT / "database/migrations/20261219210000_price_history_points.sql").read_text()


def run(coro):
    return asyncio.run(coro)


# --- in-memory private storage ----------------------------------------------------------------------

class Missing(Exception):
    response = {"Error": {"Code": "404"}}


class FakeS3:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, dict]] = {}
        self.calls: list[str] = []
        self.down = False

    def _check(self, name):
        self.calls.append(name)
        if self.down:
            raise ConnectionError("storage unreachable")

    def head_object(self, Bucket, Key):
        self._check("head")
        if Key not in self.objects:
            raise Missing()
        data, meta = self.objects[Key]
        return {"ContentLength": len(data), "Metadata": dict(meta)}

    def get_object(self, Bucket, Key):
        self._check("get")
        if Key not in self.objects:
            raise Missing()
        return {"Body": io.BytesIO(self.objects[Key][0])}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self._check("put")
        data = Body.read() if hasattr(Body, "read") else Body
        self.objects[Key] = (data, kwargs.get("Metadata") or {})

    def list_objects_v2(self, Bucket, Prefix, MaxKeys, ContinuationToken=None):
        self._check("list")
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start:start + 2]          # tiny pages: pagination is exercised
        more = start + 2 < len(keys)
        return {"Contents": [{"Key": k} for k in page], "IsTruncated": more,
                "NextContinuationToken": str(start + 2) if more else None}


def storage(client=None):
    config = ObjectStorageConfig("https://projectref.storage.supabase.co/storage/v1/s3", "private", "auto", "k", "s")
    return S3ObjectStorage(config, client=client or FakeS3())


# --- archive files made by the writers ----------------------------------------------------------------

def history_row(n, *, pid="sv1-1", value=120, at="2026-11-02T10:00:00+00:00", quotes=None, **over):
    row = {"id": str(UUID(int=n)), "reference_kind": "CARD", "provider": "TCGdex", "system_code": "POKEMON_TCG",
           "language": "English", "provider_id": pid,
           "quotes": quotes if quotes is not None else [
               {"source": "TCGDEX_CARDMARKET", "finish": "Normal", "source_field": "trend",
                "original_minor": value + 20, "original_currency": "EUR", "price_gbp_minor": value,
                "observed_at": at},
               {"source": "TCGDEX_TCGPLAYER", "finish": "Reverse Holofoil", "source_field": "marketPrice",
                "original_minor": 300, "original_currency": "USD", "observed_at": at},
               {"source": "TCGDEX_TCGPLAYER", "finish": "Holofoil", "source_field": "marketPrice",
                "original_minor": None, "original_currency": "USD"}],
           "quote_digest": "0" * 32, "market_value_minor": value, "market_value_high_minor": None,
           "pricing_updated_at": at, "recorded_at": at}
    row.update(over)
    return row


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def __aiter__(self):
        async def gen():
            for row in self.rows:
                yield {"canonical_row": json.dumps(row, separators=(",", ":"))}
        return gen()


class _ExportConnection:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, *args):
        return None

    def transaction(self, **kwargs):
        @asynccontextmanager
        async def scope():
            yield
        return scope()

    def cursor(self, sql, prefetch):
        return _Cursor(self.rows)


class _ExportPool:
    def __init__(self, rows):
        self.rows = rows

    def acquire(self, timeout=None):
        @asynccontextmanager
        async def scope():
            yield _ExportConnection(self.rows)
        return scope()


async def _no_admin(connection):
    return None


def write_history_archive(store, tmp_path, rows, *, archived_at, tamper_manifest=None):
    """One archive exactly as reference_history_archive.archive_reference_history writes it."""
    rows = sorted(rows, key=lambda r: r["id"])
    folder = tmp_path / f"hist-{uuid4()}"
    folder.mkdir()
    archive_path = folder / "reference-history.ndjson.gz"
    original = rha.require_platform_admin
    rha.require_platform_admin = _no_admin
    try:
        manifest = run(rha.export_snapshot(_ExportPool(rows), ACTOR, archive_path, max_rows=100_000,
                                           max_raw_bytes=128_000_000))
    finally:
        rha.require_platform_admin = original
    receipt = store.put_verified_file(archive_path, category="reference-history", content_type="application/gzip")
    manifest.update(archive_object=receipt, restoration_verified=True, storage_endpoint=store.config.origin,
                    storage_bucket=store.config.bucket, restoration_method="POSTGRES_TEMP_TABLE_EVERY_FIELD_V1")
    if tamper_manifest:
        manifest.update(tamper_manifest)
    manifest_path = folder / "reference-history.manifest.json"
    manifest_path.write_bytes((json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode())
    manifest_receipt = store.put_verified_file(manifest_path, category="reference-history",
                                               content_type="application/json")
    return {"archive_id": "r2-reference-history-" + manifest["content_root_sha256"],
            "archive_object_key": receipt["key"], "archive_file_sha256": receipt["sha256"],
            "manifest_object_key": manifest_receipt["key"], "manifest_file_sha256": manifest_receipt["sha256"],
            "row_count": manifest["row_count"], "content_root_sha256": manifest["content_root_sha256"],
            "earliest_recorded_at": archived_at, "latest_recorded_at": archived_at, "archived_at": archived_at}


def guide_body(products=150, created="2026-12-19T02:44:36+0100", trend=1.25, extra=None):
    rows = [{"idProduct": 1000 + i, "idCategory": 52, "avg": 1.5, "low": 0.02, "trend": trend + i / 100,
             "avg7": 1.1, "avg30": 1.0, "trend-foil": 3.0 if i % 2 else None} for i in range(products)]
    rows += extra or []
    return json.dumps({"version": 1, "createdAt": created, "priceGuides": rows}).encode()


def keep_guide(store, game_id, body, now=NOW):
    day, payload, _ = cga.compact(body, game_id=game_id, now=now)
    store.put_price_archive(cga.SOURCE, game_id, day, payload)
    return day


# --- in-memory database with transactions ---------------------------------------------------------------

TABLES = ("files", "series", "points", "runs")


class Conn:
    def __init__(self, world, data):
        self.world, self.data = world, data

    async def fetchval(self, sql, *args):
        if sql is phr.TABLES_SQL or sql is dre.TABLE_SQL:
            return self.world["tables"]
        if sql is phr.FILE_START_SQL:
            kind, key, sha, version, actor = args
            files = self.data["files"]
            if key in files:
                files[key].update(status="DONE", reason=None, sha256=sha, attempts=files[key]["attempts"] + 1)
            else:
                files[key] = {"id": len(files) + 1, "kind": kind, "status": "DONE", "reason": None,
                              "sha256": sha, "attempts": 1, "read_by": actor}
            return files[key]["id"]
        if sql is phr.RECEIPT_SQL:
            self.data["runs"].append({"job": args[0], "status": args[2], "report": json.loads(args[3]),
                                      "started_at": self.world["clock_now"]})
            return len(self.data["runs"])
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if sql is phr.RECEIPTS_SQL:
            return [dict(r) for r in self.world["receipts"]]
        if sql is phr.FILES_SQL:
            return [{"object_key": k, "status": v["status"], "attempts": v["attempts"]} for k, v in self.data["files"].items()]
        if sql is phr.SERIES_SQL_READ:
            line, source, field_name, currency, since = args
            out = []
            for (s_line, item, s_source, s_field, s_currency), sid in self.data["series"].items():
                if (s_line, s_source, s_field, s_currency) == (line, source, field_name, currency):
                    out += [{"item_key": item, "day": d, "value_minor": p["value_minor"]}
                            for (pid, d), p in self.data["points"].items() if pid == sid and d >= since]
            return sorted(out, key=lambda r: (r["item_key"], r["day"]))
        if sql is dre.SYSTEMS_SQL:
            return [{"system_code": s} for s in self.world["lines"]]
        if sql is dre.EVIDENCE_SQL:
            return self.world["lines"][args[0]]
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        runs = [r for r in self.data["runs"] if r.get("job") == phr.JOB]
        if sql is dre.LATEST_SQL:
            return None
        return runs[-1] if runs else None

    async def execute(self, sql, *args):
        if sql is phr.SERIES_SQL:
            for x in json.loads(args[0]):
                key = (x["line"], x["item_key"], x["source"], x["field"], x["currency"])
                self.data["series"].setdefault(key, len(self.data["series"]) + 1)
        elif sql is phr.POINTS_SQL:
            self.world["points_calls"] += 1
            self.world["batch_sizes"].append(len(json.loads(args[0])))
            if self.world["points_fail_on_call"] == self.world["points_calls"]:
                raise RuntimeError("connection lost")
            touched = set()
            for x in json.loads(args[0]):
                sid = self.data["series"][(x["line"], x["item_key"], x["source"], x["field"], x["currency"])]
                at = datetime.fromisoformat(x["observed_at"])
                day = at.astimezone(timezone.utc).date()
                assert (sid, day) not in touched, "ON CONFLICT DO UPDATE cannot affect row a second time"
                touched.add((sid, day))
                held = self.data["points"].get((sid, day))
                if held is None or (at, x["value_minor"]) > (held["observed_at"], held["value_minor"]):
                    self.data["points"][(sid, day)] = {"observed_at": at, "value_minor": x["value_minor"], "file_id": args[1]}
        elif sql is phr.FILE_DONE_SQL:
            for f in self.data["files"].values():
                if f["id"] == args[0]:
                    f.update(rows_read=args[1], points_read=args[2], invalid_points=args[3])
        elif sql is phr.FILE_REJECTED_SQL:
            kind, key, sha, reason, version, actor = args
            files = self.data["files"]
            if key in files:
                if files[key]["status"] != "DONE":
                    files[key].update(status="REJECTED", reason=reason, attempts=files[key]["attempts"] + 1)
            else:
                files[key] = {"id": len(files) + 1, "kind": kind, "status": "REJECTED", "reason": reason,
                              "sha256": sha, "attempts": 1}
        elif sql in (dre.UPSERT_SQL, dre.CLEAR_SQL, dre.RUN_SQL):
            self.world["estimate_writes"].append((sql, args))
        else:
            raise AssertionError(sql)

    def transaction(self):
        @asynccontextmanager
        async def scope():
            yield
        return scope()


class Lock:
    def __init__(self, world):
        self.world = world

    async def fetchval(self, sql, *args):
        return not self.world["locked"]

    async def execute(self, sql, *args):
        return None


@pytest.fixture
def world(monkeypatch):
    state = {"tables": True, "receipts": [], "files": {}, "series": {}, "points": {}, "runs": [],
             "locked": False, "points_calls": 0, "points_fail_on_call": None, "batch_sizes": [],
             "opened": 0, "clock_now": NOW, "lines": {}, "estimate_writes": []}

    @asynccontextmanager
    async def user_connection(pool, actor, request_id, readonly_snapshot=False):
        state["opened"] += 1
        data = copy.deepcopy({k: state[k] for k in TABLES})
        yield Conn(state, data)
        if not readonly_snapshot:            # commit only when the block finished without an error
            state.update(data)

    @asynccontextmanager
    async def lock_session(pool, timeout=None):
        yield Lock(state)

    monkeypatch.setattr("app.db.user_connection", user_connection)
    monkeypatch.setattr("app.access_control.require_platform_admin", _no_admin)
    monkeypatch.setattr("app.job_database.lock_session", lock_session)
    monkeypatch.delenv(phr.GUIDE_GAMES_SETTING, raising=False)
    phr._last_attempt.clear()
    return state


def points_of(world, source=phr.HISTORY_SOURCE, field="market_value"):
    ids = {sid: key for key, sid in world["series"].items() if key[2] == source and key[3] == field}
    return {(ids[sid][1], d): p["value_minor"] for (sid, d), p in world["points"].items() if sid in ids}


def three_archives(store, tmp_path):
    a = write_history_archive(store, tmp_path, [history_row(1, value=100, at="2026-10-30T10:00:00+00:00"),
                                                history_row(2, pid="sv1-2", value=50, at="2026-10-30T11:00:00+00:00")],
                              archived_at=NOW - timedelta(days=50))
    b = write_history_archive(store, tmp_path, [history_row(3, value=110, at="2026-11-06T10:00:00+00:00")],
                              archived_at=NOW - timedelta(days=43))
    c = write_history_archive(store, tmp_path, [history_row(4, value=130, at="2026-11-13T10:00:00+00:00")],
                              archived_at=NOW - timedelta(days=36))
    return [a, b, c]


# --- happy path ----------------------------------------------------------------------------------------

def test_history_archives_become_daily_points_with_a_receipt(world, tmp_path):
    store = storage()
    world["receipts"] = three_archives(store, tmp_path)
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "COMPLETE" and out["report"]["files_read"] == 3 and out["report"]["remaining"] == 0
    assert points_of(world) == {("CARD|TCGdex|English|sv1-1", date(2026, 10, 30)): 100,
                                ("CARD|TCGdex|English|sv1-2", date(2026, 10, 30)): 50,
                                ("CARD|TCGdex|English|sv1-1", date(2026, 11, 6)): 110,
                                ("CARD|TCGdex|English|sv1-1", date(2026, 11, 13)): 130}
    series = set(world["series"])
    assert ("POKEMON_TCG", "CARD|TCGdex|English|sv1-1", "TCGDEX_CARDMARKET", "trend|Normal", "EUR") in series
    assert ("POKEMON_TCG", "CARD|TCGdex|English|sv1-1", "TCGDEX_TCGPLAYER", "marketPrice|Reverse Holofoil", "USD") in series
    assert not any(k[3] == "marketPrice|Holofoil" for k in series)      # an unpriced quote is not a point
    assert all(f["status"] == "DONE" for f in world["files"].values()) and len(world["files"]) == 3
    receipt = world["runs"][-1]
    assert receipt["job"] == "PRICE_HISTORY_BACKFILL" and receipt["status"] == "COMPLETE"
    assert receipt["report"]["rows_read"] == 4 and receipt["report"]["invalid_points"] == 0


def test_guides_are_read_only_for_the_games_switched_on(world, tmp_path, monkeypatch):
    client = FakeS3()
    store = storage(client)
    days = [keep_guide(store, 6, guide_body(created=f"2026-12-{d}T02:44:36+0100"), now=datetime(2026, 12, int(d), 9, tzinfo=timezone.utc))
            for d in ("17", "18", "19")]
    keep_guide(store, 1, guide_body())
    run(phr.backfill(None, ACTOR, store, now=NOW))
    assert world["files"] == {} and "list" not in client.calls           # default: no guide is read
    monkeypatch.setenv(phr.GUIDE_GAMES_SETTING, "6, 99, x")
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "COMPLETE" and out["report"]["files_read"] == 3 and out["report"]["guide_games"] == [6]
    assert set(world["files"]) == {phr.guide_object_key(6, d) for d in days}
    trend = points_of(world, phr.GUIDE_SOURCE, "trend")
    assert trend[("1000", date(2026, 12, 19))] == 125 and trend[("1149", date(2026, 12, 19))] == 274
    foil = points_of(world, phr.GUIDE_SOURCE, "trend-foil")
    assert foil[("1001", date(2026, 12, 18))] == 300 and ("1000", date(2026, 12, 18)) not in foil
    assert all(k[0] == "cardmarket:6" and k[4] == "EUR" for k in world["series"])


# --- duplicate / retry ------------------------------------------------------------------------------------

def test_a_second_pass_reads_nothing_and_a_forced_reread_adds_nothing(world, tmp_path):
    store = storage()
    world["receipts"] = three_archives(store, tmp_path)
    run(phr.backfill(None, ACTOR, store, now=NOW))
    before = copy.deepcopy((world["series"], world["points"]))
    again = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert again["report"]["files_read"] == 0 and again["status"] == "COMPLETE"
    world["files"].clear()                     # as if the DONE records were lost: re-read everything
    run(phr.backfill(None, ACTOR, store, now=NOW))
    assert (world["series"], world["points"]) == before


def test_a_day_split_across_two_files_keeps_its_latest_observation_in_any_order(world, tmp_path):
    store = storage()
    early = write_history_archive(store, tmp_path, [history_row(1, value=100, at="2026-11-02T03:00:00+00:00")],
                                  archived_at=NOW - timedelta(days=2))
    late = write_history_archive(store, tmp_path, [history_row(2, value=140, at="2026-11-02T20:00:00+00:00")],
                                 archived_at=NOW - timedelta(days=1))
    for order in ([early, late], [late, early]):
        for key in TABLES:
            world[key] = [] if key == "runs" else {}
        world["receipts"] = order
        run(phr.backfill(None, ACTOR, store, now=NOW))
        assert points_of(world) == {("CARD|TCGdex|English|sv1-1", date(2026, 11, 2)): 140}


def test_duplicates_inside_one_batch_are_merged_before_the_write(world, tmp_path, monkeypatch):
    store = storage()
    rows = [history_row(i, value=100 + i, at=f"2026-11-02T0{i}:00:00+00:00") for i in range(1, 6)]
    world["receipts"] = [write_history_archive(store, tmp_path, rows, archived_at=NOW)]
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "COMPLETE" and points_of(world) == {("CARD|TCGdex|English|sv1-1", date(2026, 11, 2)): 105}


def test_a_busy_lock_reads_nothing(world, tmp_path):
    store = storage()
    world["receipts"] = three_archives(store, tmp_path)
    world["locked"] = True
    assert run(phr.backfill(None, ACTOR, store, now=NOW))["status"] == "BUSY" and world["points"] == {}


# --- stale version, damaged file, invalid rows ------------------------------------------------------------

def test_a_wrong_version_manifest_is_refused_and_nothing_from_it_is_used(world, tmp_path):
    store = storage()
    good = write_history_archive(store, tmp_path, [history_row(1)], archived_at=NOW - timedelta(days=2))
    old = write_history_archive(store, tmp_path, [history_row(2, pid="sv1-9")], archived_at=NOW - timedelta(days=1),
                                tamper_manifest={"schema": "drop-rate-reference-history-postgres-json-gzip-v1"})
    world["receipts"] = [good, old]
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "PARTIAL" and out["report"]["rejected"] == {"WRONG_VERSION": 1}
    assert world["files"][old["archive_object_key"]]["status"] == "REJECTED"
    assert not any("sv1-9" in key for key, _ in points_of(world))


def test_a_guide_of_another_format_is_refused(world, tmp_path, monkeypatch):
    client = FakeS3()
    store = storage(client)
    payload = gzip.compress(json.dumps({"source": "SOMETHING_ELSE", "game_id": 6, "currency": "EUR",
                                        "created_at": "2026-12-19T02:44:36+01:00", "columns": ["idProduct", "trend"],
                                        "rows": [[1, 1.0]]}, separators=(",", ":")).encode(), mtime=0)
    store.put_price_archive(cga.SOURCE, 6, "2026-12-19", payload)
    monkeypatch.setenv(phr.GUIDE_GAMES_SETTING, "6")
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["report"]["rejected"] == {"WRONG_VERSION": 1} and world["points"] == {}


@pytest.mark.parametrize("damage", ["flip_byte", "truncate"])
def test_a_damaged_history_file_fails_its_hash_and_is_skipped(world, tmp_path, damage):
    client = FakeS3()
    store = storage(client)
    bad = write_history_archive(store, tmp_path, [history_row(1)], archived_at=NOW - timedelta(days=2))
    good = write_history_archive(store, tmp_path, [history_row(2, pid="sv1-2")], archived_at=NOW - timedelta(days=1))
    data, meta = client.objects[bad["archive_object_key"]]
    client.objects[bad["archive_object_key"]] = (data[:-1] + bytes([data[-1] ^ 1]) if damage == "flip_byte"
                                                 else data[: len(data) // 2], meta)
    world["receipts"] = [bad, good]
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "PARTIAL" and out["report"]["rejected"] == {"HASH_MISMATCH": 1}
    assert list(points_of(world)) == [("CARD|TCGdex|English|sv1-2", date(2026, 11, 2))]


def test_a_receipt_that_disagrees_with_its_manifest_is_refused(world, tmp_path):
    store = storage()
    receipt = write_history_archive(store, tmp_path, [history_row(1)], archived_at=NOW)
    world["receipts"] = [dict(receipt, row_count=2)]
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["report"]["rejected"] == {"MANIFEST_DIFFERS_FROM_RECEIPT": 1} and world["points"] == {}


def test_a_truncated_guide_with_a_matching_hash_is_refused_whole(world, tmp_path, monkeypatch):
    store = storage()
    _, payload, _ = cga.compact(guide_body(products=400), game_id=6, now=NOW)
    raw = gzip.decompress(payload)
    store.put_price_archive(cga.SOURCE, 6, "2026-12-19", gzip.compress(raw[: len(raw) - 300], mtime=0))
    monkeypatch.setenv(phr.GUIDE_GAMES_SETTING, "6")
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["report"]["rejected"] == {"TRUNCATED": 1} and world["points"] == {} and world["series"] == {}
    assert world["files"][phr.guide_object_key(6, "2026-12-19")]["status"] == "REJECTED"


def test_a_guide_without_a_recorded_hash_is_refused(world, monkeypatch):
    client = FakeS3()
    store = storage(client)
    _, payload, _ = cga.compact(guide_body(), game_id=6, now=NOW)
    client.objects["drop-rate/price-archive/cardmarket-price-guide/6/2026-12-19.json.gz"] = (payload, {})
    monkeypatch.setenv(phr.GUIDE_GAMES_SETTING, "6")
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "FAILED" and world["points"] == {}


def test_invalid_rows_inside_a_valid_file_are_skipped_and_counted(world, tmp_path, monkeypatch):
    store = storage()
    quotes = [{"source": "TCGDEX_CARDMARKET", "finish": "Normal", "source_field": "trend", "original_minor": 120,
               "original_currency": "EUR"},
              {"source": "TCGDEX_CARDMARKET", "source_field": "trend", "original_minor": -5, "original_currency": "EUR"},
              {"source": "TCGDEX_CARDMARKET", "source_field": "trend", "original_minor": True, "original_currency": "EUR"},
              {"source": "x y", "source_field": "trend", "original_minor": 5, "original_currency": "EUR"},
              {"source": "TCGDEX_CARDMARKET", "source_field": "trend", "original_minor": 5, "original_currency": "XAU"},
              {"source": "TCGDEX_CARDMARKET", "source_field": "trend", "original_minor": 5, "original_currency": "EUR",
               "observed_at": "2031-01-01T00:00:00+00:00"}]
    rows = [history_row(1, quotes=quotes), history_row(2, pid="a|b", quotes=[]),
            history_row(3, pid="sv1-3", market_value_minor=-4, quotes=[])]
    world["receipts"] = [write_history_archive(store, tmp_path, rows, archived_at=NOW)]
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "COMPLETE" and out["report"]["invalid_points"] == 7
    assert points_of(world) == {("CARD|TCGdex|English|sv1-1", date(2026, 11, 2)): 120}
    assert points_of(world, "TCGDEX_CARDMARKET", "trend|Normal") == {("CARD|TCGdex|English|sv1-1", date(2026, 11, 2)): 120}
    # guides: a duplicated product and a non-numeric price are counted, the rest kept
    tally = phr.Tally()
    _, payload, _ = cga.compact(guide_body(products=120), game_id=6, now=NOW)
    meta = json.loads(gzip.decompress(payload))
    meta["rows"] += [meta["rows"][0], [99999, *(["x"] * (len(meta["columns"]) - 1))]]
    path = tmp_path / "g.json.gz"
    path.write_bytes(gzip.compress(json.dumps(meta, separators=(",", ":")).encode()))
    points = list(phr.guide_points(path, game_id=6, day="2026-12-19", tally=tally))
    assert tally.rows == 122 and tally.invalid_points == 1 + 2 and len([p for p in points if p.field == "trend"]) == 120


# --- partial failure, storage failure, migration, switch ----------------------------------------------

def test_a_write_failure_mid_pass_keeps_earlier_files_and_resumes(world, tmp_path):
    store = storage()
    receipts = three_archives(store, tmp_path)
    world["receipts"] = receipts
    world["points_fail_on_call"] = 2           # the second file's write fails
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "PARTIAL" and out["report"]["stopped"] == "WRITE_FAILED"
    assert out["report"]["files_read"] == 1 and out["report"]["remaining"] == 2
    assert set(world["files"]) == {receipts[0]["archive_object_key"]}            # only the first is done
    assert {d for _, d in points_of(world)} == {date(2026, 10, 30)}              # nothing of file two
    world["points_fail_on_call"] = None
    world["clock_now"] = NOW + timedelta(hours=2)
    assert run(phr.backfill(None, ACTOR, store, now=NOW))["report"]["files_read"] == 2
    assert len(points_of(world)) == 4 and all(f["status"] == "DONE" for f in world["files"].values())


def test_storage_failure_stops_the_pass_and_is_retried_later(world, tmp_path):
    client = FakeS3()
    store = storage(client)
    world["receipts"] = three_archives(store, tmp_path)
    client.down = True
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "FAILED" and out["report"]["stopped"] == "STORAGE_FAILED"
    assert out["report"]["storage_failed"] == 1 and world["points"] == {}
    first = world["receipts"][0]["archive_object_key"]
    assert world["files"][first]["status"] == "REJECTED" and world["files"][first]["reason"] == "STORAGE_FAILED"
    client.down = False
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["status"] == "COMPLETE" and out["report"]["files_read"] == 3
    assert world["files"][first]["status"] == "DONE"


def test_a_file_refused_three_times_is_not_tried_again(world, tmp_path):
    client = FakeS3()
    store = storage(client)
    receipt = write_history_archive(store, tmp_path, [history_row(1)], archived_at=NOW)
    data, meta = client.objects[receipt["archive_object_key"]]
    client.objects[receipt["archive_object_key"]] = (data + b"x", meta)
    world["receipts"] = [receipt]
    for _ in range(phr.MAX_ATTEMPTS):
        run(phr.backfill(None, ACTOR, store, now=NOW))
    gets = client.calls.count("get")
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert client.calls.count("get") == gets and out["report"]["remaining"] == 0
    assert world["files"][receipt["archive_object_key"]]["attempts"] == phr.MAX_ATTEMPTS


def test_migration_missing_reads_nothing(world, tmp_path):
    client = FakeS3()
    store = storage(client)
    world["receipts"] = three_archives(store, tmp_path)
    calls = list(client.calls)
    world["tables"] = False
    assert run(phr.backfill(None, ACTOR, store, now=NOW))["status"] == "MIGRATION_MISSING"
    assert client.calls == calls and world["runs"] == [] and world["points"] == {}


def test_no_storage_configured_is_a_failed_receipt_not_an_error(world):
    out = run(phr.backfill(None, ACTOR, None, now=NOW))
    assert out["status"] == "FAILED" and out["report"]["stopped"] == "STORAGE_NOT_CONFIGURED"


def test_scheduled_pass_off_by_default_hourly_daily_when_caught_up_and_never_raises(world, tmp_path, monkeypatch):
    store = storage()
    world["receipts"] = three_archives(store, tmp_path)
    monkeypatch.delenv(phr.SETTING, raising=False)
    assert not phr.enabled()
    assert run(phr.scheduled_pass(None, ACTOR, now=NOW, store=store)) is None and world["opened"] == 0
    monkeypatch.setenv(phr.SETTING, "true")
    monkeypatch.setattr(phr, "MAX_FILES_PER_PASS", 2)
    out = run(phr.scheduled_pass(None, ACTOR, now=NOW, store=store))
    assert out["report"]["files_read"] == 2 and out["report"]["remaining"] == 1
    assert run(phr.scheduled_pass(None, ACTOR, now=NOW + timedelta(minutes=20), store=store)) is None
    world["runs"][-1]["started_at"] = NOW
    out = run(phr.scheduled_pass(None, ACTOR, now=NOW + timedelta(hours=1, minutes=1), store=store))
    assert out["report"]["files_read"] == 1 and out["report"]["remaining"] == 0
    world["runs"][-1]["started_at"] = NOW + timedelta(hours=1)
    assert run(phr.scheduled_pass(None, ACTOR, now=NOW + timedelta(hours=3), store=store)) is None   # caught up today
    world["tables"] = False
    assert run(phr.scheduled_pass(None, ACTOR, now=NOW + timedelta(days=1), store=store)) == {"status": "MIGRATION_MISSING"}
    world["tables"] = True
    phr._last_attempt.clear()

    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("boom")
    world["runs"][-1]["started_at"] = NOW - timedelta(days=3)
    world["files"].clear()
    assert run(phr.scheduled_pass(None, ACTOR, now=NOW + timedelta(days=2), store=Broken()))["status"] == "FAILED"


def test_switch_names_default_off(monkeypatch):
    for name in (phr.SETTING, dre.TREND_SETTING, phr.GUIDE_GAMES_SETTING):
        monkeypatch.delenv(name, raising=False)
    assert not phr.enabled() and not dre.trend_enabled() and phr.guide_games() == ()


# --- time and memory bounds ---------------------------------------------------------------------------------

def test_the_pass_stops_at_its_time_and_file_limits(world, tmp_path):
    store = storage()
    world["receipts"] = three_archives(store, tmp_path)
    ticks = iter([0.0, 0.0, 50.0, 400.0, 400.0])
    out = run(phr.backfill(None, ACTOR, store, now=NOW, seconds=300, clock=lambda: next(ticks)))
    assert out["report"]["stopped"] == "TIME_LIMIT" and out["report"]["files_read"] == 2
    assert out["report"]["remaining"] == 1
    out = run(phr.backfill(None, ACTOR, store, now=NOW, max_files=0))
    assert out["report"]["stopped"] == "FILE_LIMIT" and out["report"]["files_read"] == 0


def test_points_are_streamed_and_written_in_bounded_batches(world, tmp_path, monkeypatch):
    store = storage()
    rows = [history_row(i, pid=f"p{i}", value=10 + i) for i in range(1, 41)]
    world["receipts"] = [write_history_archive(store, tmp_path, rows, archived_at=NOW)]
    monkeypatch.setattr(phr, "WRITE_BATCH", 7)
    run(phr.backfill(None, ACTOR, store, now=NOW))
    assert max(world["batch_sizes"]) <= 7 and sum(world["batch_sizes"]) == 120 and len(points_of(world)) == 40
    import types
    assert isinstance(phr.history_points(tmp_path / "none.gz", phr.Tally()), types.GeneratorType)


def test_a_file_over_the_point_limit_is_refused_whole(world, tmp_path, monkeypatch):
    store = storage()
    rows = [history_row(i, pid=f"p{i}") for i in range(1, 11)]
    world["receipts"] = [write_history_archive(store, tmp_path, rows, archived_at=NOW)]
    monkeypatch.setattr(phr, "MAX_POINTS_PER_FILE", 12)
    monkeypatch.setattr(phr, "WRITE_BATCH", 5)
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["report"]["rejected"] == {"OVER_LIMIT": 1} and world["points"] == {} and world["series"] == {}


# --- trend functions ------------------------------------------------------------------------------------------

D = date(2026, 12, 1)


def test_value_at_uses_the_last_point_within_tolerance():
    series = [(D, 100), (D + timedelta(days=5), 120)]
    assert phr.value_at(series, D - timedelta(days=1)) is None
    assert phr.value_at(series, D + timedelta(days=4)) == 100
    assert phr.value_at(series, D + timedelta(days=9)) == 120
    assert phr.value_at(series, D + timedelta(days=16)) is None


def test_movement_is_the_median_ratio_with_its_sample_and_none_when_too_few():
    start, end = D, D + timedelta(days=10)
    group = {f"i{n}": [(start, 100), (end, 100 + 10 * n)] for n in range(5)}
    group["outlier"] = [(start, 100), (end, 5000)]
    group["no_start"] = [(end, 100)]
    move = phr.movement(group, start, end)
    assert move["ratio"] == 1.25 and move["sample"] == 6 and move["start"] == start.isoformat()
    assert phr.movement(group, start, end, exclude="outlier")["ratio"] == 1.2
    few = {k: group[k] for k in ("i0", "i1", "i2", "i3")}
    assert phr.movement(few, start, end) is None
    assert phr.movement(group, end, start) is None and phr.movement({}, start, end) is None


def test_series_from_rows_skips_bad_values():
    rows = [{"item_key": "a", "day": D + timedelta(days=1), "value_minor": 5}, {"item_key": "a", "day": D, "value_minor": 4},
            {"item_key": "a", "day": D, "value_minor": True}, {"item_key": None, "day": D, "value_minor": 3}]
    assert phr.series_from_rows(rows) == {"a": [(D, 4), (D + timedelta(days=1), 5)]}


# --- the engine ---------------------------------------------------------------------------------------------

def test_engine_output_is_byte_identical_to_v1_with_the_trend_switch_off(monkeypatch):
    monkeypatch.delenv(dre.TREND_SETTING, raising=False)
    expected = json.loads((ROOT / "tests/fixtures/drop_rate_estimates_v1_golden.json").read_text())
    rows = golden.rows()
    assert golden.dump(dre.estimate_line(rows, now=golden.NOW)) == golden.dump(expected["estimate_line"])
    assert golden.dump(dre.backtest_line(rows, now=golden.NOW)) == golden.dump(expected["backtest_line"])


def lib(pid, **over):
    row = {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English", "provider_id": pid,
           "set_id": "sv1", "rarity": "Common", "m_value": None, "m_at": None, "m_source": None, "m_role": None,
           "m_eligible": False, "b_value": None, "b_at": None, "b_source": None, "b_basis": None, "ebay": False}
    row.update(over)
    return row


def stale(pid="target", value=400, age=14):
    return lib(pid, m_value=value, m_at=NOW - timedelta(days=age), m_source="TCGDEX_CARDMARKET",
               m_role="UK_REFERENCE", m_eligible=True)


def moving_series(ratio, n=6, start=None):
    start = start or (NOW - timedelta(days=14)).date()
    return {f"CARD|TCGdex|English|peer-{i}": [(start, 100), (NOW.date(), int(round(100 * ratio)))] for i in range(n)}


def trend_rows(n=6):
    return [lib(f"peer-{i}") for i in range(n)] + [stale()]


def test_stale_evidence_follows_its_group_and_the_band_only_widens():
    rows = trend_rows()
    plain = dre.estimate_line(rows, now=NOW)["estimates"][0]
    moved = dre.estimate_line(rows, now=NOW, trend=dre.line_trend(rows, moving_series(1.25)))["estimates"][0]
    assert plain["evidence_class"] == moved["evidence_class"] == "STALE_OBSERVED"
    assert moved["estimate_minor"] == 500 and moved["method"] == "OWN_GUIDE" and moved["confidence"] == "LOW"
    assert moved["low_minor"] <= plain["low_minor"] and moved["high_minor"] >= plain["high_minor"]
    assert moved["low_minor"] <= moved["estimate_minor"] <= moved["high_minor"]
    assert moved["inputs"]["trend"] == {"used": True, "ratio": 1.25, "sample": 6,
                                        "from": (NOW - timedelta(days=14)).date().isoformat(),
                                        "to": NOW.date().isoformat(), "unadjusted_minor": 400}
    assert moved["evidence_at"] == plain["evidence_at"] and len(json.dumps(moved["inputs"])) < 4096


def test_falling_group_lowers_the_estimate_and_keeps_the_old_band():
    rows = trend_rows()
    plain = dre.estimate_line(rows, now=NOW)["estimates"][0]
    moved = dre.estimate_line(rows, now=NOW, trend=dre.line_trend(rows, moving_series(0.8)))["estimates"][0]
    assert moved["estimate_minor"] == 320 and moved["high_minor"] == plain["high_minor"]
    assert moved["low_minor"] <= plain["low_minor"]


def test_too_few_group_items_leaves_the_estimate_unchanged():
    rows = trend_rows(4)
    plain = dre.estimate_line(rows, now=NOW)
    moved = dre.estimate_line(rows, now=NOW, trend=dre.line_trend(rows, moving_series(1.5, n=4)))
    assert golden.dump(moved) == golden.dump(plain)


def test_caps_still_apply_after_the_trend():
    rows = [lib(f"peer-{i}") for i in range(6)] + [stale(value=4000)]
    out = dre.estimate_line(rows, now=NOW, trend=dre.line_trend(rows, moving_series(1.5)))
    assert out["estimates"] == [] and out["reasons"]["HIGH_VALUE_LEFT_BLANK"] == 1
    wild = dre.estimate_line(trend_rows(), now=NOW, trend=dre.line_trend(trend_rows(), moving_series(3.0)))
    made = wild["estimates"][0]
    assert made["estimate_minor"] == 400 and made["inputs"]["trend"]["used"] is False


def test_only_stale_evidence_moves():
    rows = [lib(f"peer-{i}") for i in range(6)] + [lib("guide", b_value=300, b_at=NOW - timedelta(days=12),
                                                       b_source="CARDMARKET_CATALOGUE", b_basis=dre.EXACT_ID_BASIS)]
    plain = dre.estimate_line(rows, now=NOW)
    moved = dre.estimate_line(rows, now=NOW, trend=dre.line_trend(rows, moving_series(1.5)))
    assert golden.dump(plain) == golden.dump(moved)


def test_trend_estimates_still_pass_the_estimates_table_checks():
    for ratio in (0.5, 0.8, 1.0, 1.25, 2.0):
        for value in (1, 7, 99, 999, 2400, 4999):
            rows = [lib(f"peer-{i}") for i in range(6)] + [stale(value=value)]
            for e in dre.estimate_line(rows, now=NOW, trend=dre.line_trend(rows, moving_series(ratio)))["estimates"]:
                assert 0 < e["estimate_minor"] < 5000 and 0 < e["low_minor"] <= e["estimate_minor"] <= e["high_minor"]
                assert e["method"] == "OWN_GUIDE" and e["confidence"] in ("MEDIUM", "LOW")
                assert dre.payload(dict(e, computed_at=NOW, model_version=dre.MODEL_VERSION)) is not None


def test_recompute_reads_no_history_with_the_switch_off_and_uses_it_with_it_on(world, monkeypatch):
    world["lines"] = {"POKEMON_TCG": trend_rows()}
    for (item, series) in moving_series(1.25).items():
        sid = len(world["series"]) + 1
        world["series"][("POKEMON_TCG", item, phr.HISTORY_SOURCE, "market_value", "GBP")] = sid
        for day, value in series:
            world["points"][(sid, day)] = {"observed_at": datetime.combine(day, datetime.min.time(), timezone.utc),
                                           "value_minor": value, "file_id": 1}
    monkeypatch.delenv(dre.TREND_SETTING, raising=False)
    off = run(dre.recompute(None, ACTOR, now=NOW, apply=False))
    assert "trend" not in off["report"]["lines"]["POKEMON_TCG"]
    monkeypatch.setenv(dre.TREND_SETTING, "true")
    on = run(dre.recompute(None, ACTOR, now=NOW, apply=False))
    assert on["report"]["lines"]["POKEMON_TCG"]["trend"] == {"unavailable": None, "adjusted": 1}

    async def missing(*args, **kwargs):
        return None, "PRICE_HISTORY_MIGRATION_MISSING"
    monkeypatch.setattr(dre, "_load_trend", missing)
    gone = run(dre.recompute(None, ACTOR, now=NOW, apply=False))
    assert gone["report"]["lines"]["POKEMON_TCG"]["trend"] == {"unavailable": "PRICE_HISTORY_MIGRATION_MISSING", "adjusted": 0}
    assert gone["report"]["lines"]["POKEMON_TCG"]["estimated"] == off["report"]["lines"]["POKEMON_TCG"]["estimated"]


# --- structure ----------------------------------------------------------------------------------------------

def test_the_reader_writes_only_its_own_tables_and_its_receipt():
    source = (ROOT / "backend/app/price_history_reader.py").read_text()
    writes = set(re.findall(r"(?:insert into|update|delete from)\s+(tcg\.\w+)", source, flags=re.I))
    assert writes == {"tcg.price_history_files", "tcg.price_history_series", "tcg.price_history_points",
                      "tcg.catalogue_job_runs"}
    assert not re.search(r"\bdelete\s+from\b|\btruncate\b", source, flags=re.I)
    for forbidden in ("put_object", "put_verified_file", "put_price_archive", "store_price", "settlement", "httpx"):
        assert forbidden not in source, forbidden
    for sql in (phr.TABLES_SQL, phr.RECEIPTS_SQL, phr.FILES_SQL, phr.SERIES_SQL_READ, phr.LATEST_SQL):
        assert not re.search(r"\b(insert|update|delete)\b", sql, flags=re.I)


def test_no_screen_reads_price_history():
    for path in (ROOT / "backend/app").glob("*.py"):
        if path.name in ("price_history_reader.py", "drop_rate_estimates.py"):
            continue
        assert "price_history_points" not in path.read_text(encoding="utf-8"), path.name


def test_migration_is_private_append_only_and_reversible():
    sql = MIGRATION.lower()
    for name in ("price_history_files", "price_history_series", "price_history_points"):
        assert f"alter table tcg.{name} force row level security" in sql
    assert "primary key(series_id,day)" in sql and "unique(line,item_key,source,field,currency)" in sql
    assert "object_key text not null unique" in sql
    assert "from public,anon,authenticated,service_role,tcg_api" in sql
    assert not re.search(r"grant[^;]*delete[^;]*price_history", sql)
    assert "for delete" not in sql
    assert "-- rollback" in sql and "drop table if exists tcg.price_history_points" in sql
    assert sql.index("begin;") < sql.index("create table") and sql.rstrip().endswith("commit;")
    assert "'price_history_backfill'" in sql and "security definer" in sql and "is_platform_admin()" in sql


def test_the_hook_is_wired_and_cannot_raise_into_the_pass():
    maintenance = (ROOT / "backend/app/catalogue_maintenance.py").read_text()
    assert "await price_history_pass(pool,actor,now=now)" in maintenance
    assert "PRICE_HISTORY_BACKFILL_PASS_FAILED" in maintenance


def test_a_file_whose_lines_do_not_match_its_recorded_root_is_refused(world, tmp_path):
    store = storage()
    receipt = write_history_archive(store, tmp_path, [history_row(1)], archived_at=NOW,
                                    tamper_manifest={"content_root_sha256": "0" * 64})
    assert receipt["content_root_sha256"] == "0" * 64          # receipt and manifest agree; the lines do not
    world["receipts"] = [receipt]
    out = run(phr.backfill(None, ACTOR, store, now=NOW))
    assert out["report"]["rejected"] == {"CONTENT_MISMATCH": 1} and world["points"] == {}
