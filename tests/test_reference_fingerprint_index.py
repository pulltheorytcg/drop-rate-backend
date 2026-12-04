"""Plan 24-C step 3 parts 1-2: the stored picture index job, status and import hook.

An in-memory stand-in for the three tables the job touches answers the job's
own SQL by shape; the picture host is a fake. Nothing leaves the machine.
"""
from __future__ import annotations

import asyncio
import io
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from PIL import Image

from app import recognition_images
from app import reference_fingerprint_index as idx
from app.recognition_reference_index import FINGERPRINT_VERSION

ROOT = Path(__file__).resolve().parents[1]
ACTOR = UUID("11111111-1111-4111-8111-111111111111")
HASHES = (1, 2, 3)


def card(system, language, provider_id, url, *, provider="TCGdex", set_id="sv1", set_name="Scarlet & Violet", release="2023-03-31"):
    return {"provider": provider, "system_code": system, "language": language, "provider_id": provider_id,
            "image_url": url, "set_id": set_id, "set_name": set_name, "release_date": release}


class FakeDB:
    def __init__(self, cards, *, admin=True, table_bytes_per_row=900, base_bytes=0):
        self.cards = cards
        self.fingerprints: dict[tuple, dict] = {}
        self.runs: list[dict] = []
        self.admin = admin
        self.locked = False
        self.per_row, self.base = table_bytes_per_row, base_bytes
        self.writes = 0

    def key(self, row):
        return (row["system_code"], row["provider"], row["language"], row["provider_id"])


class FakeConnection:
    def __init__(self, db: FakeDB):
        self.db = db

    async def fetchval(self, sql, *args):
        if "pg_try_advisory_lock" in sql:
            if self.db.locked:
                return False
            self.db.locked = True
            return True
        if "is_platform_admin" in sql:
            return self.db.admin
        if "insert into tcg.reference_sync_runs" in sql:
            run = {"id": uuid4(), "source": args[0], "status": args[1], "report": json.loads(args[2]),
                   "started_at": len(self.db.runs), "finished_at": None, "cards_loaded": 0}
            self.db.runs.append(run)
            return run["id"]
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        if "pg_advisory_unlock" in sql:
            self.db.locked = False
            return "SELECT 1"
        if "update tcg.reference_sync_runs" in sql:
            run = next(r for r in self.db.runs if r["id"] == args[0])
            run.update(status=args[1], cards_loaded=args[2], report=json.loads(args[3]))
            return "UPDATE 1"
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        if sql == idx.TABLE_SIZE_SQL:
            rows = len(self.db.fingerprints)
            return {"bytes": self.db.base + rows * self.db.per_row, "rows": rows}
        if sql == idx.LATEST_RUN_SQL:
            runs = [r for r in self.db.runs if r["source"] == args[0]
                    and (args[1] is None or r["report"].get("trigger") == args[1])]
            return runs[-1] if runs else None
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if sql == idx.ELIGIBLE_SQL:
            version, system, language, c0, c1, c2, c3, limit, newest = args
            assert version == FINGERPRINT_VERSION
            rows = []
            for row in self.db.cards:
                if not (row["image_url"] or "").startswith("https://"):
                    continue
                from app.reference_applicability import is_digital_pocket
                if is_digital_pocket(row["provider"], row["system_code"], row["language"], row["set_id"], row["set_name"]):
                    continue
                if system and row["system_code"] != system or language and row["language"] != language:
                    continue
                current = self.db.fingerprints.get(self.db.key(row))
                if current and current["image_url"] == row["image_url"]:
                    continue
                if c0 is not None and self.db.key(row) <= (c0, c1, c2, c3):
                    continue
                rows.append(row)
            rows.sort(key=self.db.key)
            if newest:
                rows.sort(key=lambda r: r["release_date"] or "", reverse=True)
            return rows[:limit]
        raise AssertionError(sql)


class FakePool:
    def __init__(self, db):
        self.db = db

    @asynccontextmanager
    async def acquire(self):
        yield FakeConnection(self.db)


@pytest.fixture
def wire(monkeypatch):
    def install(db):
        @asynccontextmanager
        async def user_connection(pool, actor, request_id):
            yield FakeConnection(db)

        async def rebuild(connection, *, actor_user_id, prepared):
            indexed = 0
            for row, hashes in prepared:
                live = next((c for c in db.cards if db.key(c) == db.key(row)), None)
                if live is None or live["image_url"] != row["image_url"]:
                    continue
                current = db.fingerprints.get(db.key(row))
                if current and current["image_url"] == row["image_url"] and current["hashes"] == hashes:
                    continue
                db.fingerprints[db.key(row)] = {"image_url": row["image_url"], "hashes": hashes}
                db.writes += 1
                indexed += 1
            return {"eligible": len(prepared), "indexed": indexed, "skipped_unavailable": 0,
                    "fingerprint_version": FINGERPRINT_VERSION}

        monkeypatch.setattr(idx, "user_connection", user_connection)
        monkeypatch.setattr(idx, "rebuild_provider_reference_index", rebuild)
        return FakePool(db)
    return install


def fake_fetch(failures=None, calls=None):
    failures = failures or {}

    async def fetch(url):
        if calls is not None:
            calls.append(url)
        if url in failures:
            return None, failures[url]
        return HASHES, None
    return fetch


def pacer():
    return idx.HostPacer(gap=0)


def library(n=450, host="assets.tcgdex.net"):
    return [card("POKEMON_TCG", "English", f"sv1-{i:04d}", f"https://{host}/en/sv/sv1/{i}/high.webp") for i in range(n)]


@pytest.mark.asyncio
async def test_run_indexes_every_trusted_picture_and_a_second_run_is_idempotent(wire):
    cards = library(450) + [
        card("POKEMON_TCG", "Japanese", "jp-1", "https://www.pokemon-card.com/assets/images/card_images/large/x.jpg"),
        card("POKEMON_TCG", "English", "A1-001", "https://assets.tcgdex.net/en/tcgp/A1/001/high.webp",
             set_id="A1", set_name="Genetic Apex"),   # TCG Pocket: digital, never fetched
        card("POKEMON_TCG", "English", "no-pic", None),
    ]
    db = FakeDB(cards)
    pool = wire(db)
    calls: list[str] = []
    report = await idx.run_index(pool, ACTOR, max_rows=10_000, fetch=fake_fetch(calls=calls), pacer=pacer())
    assert report["status"] == "COMPLETE" and report["drained"] and report["indexed"] == 450
    assert report["batches"] == 3                                    # 200 + 200 + 51
    assert not any("tcgp/A1" in url for url in calls)              # Pocket excluded
    assert not any("pokemon-card.com" in url for url in calls)     # untrusted host never requested
    assert report["failures_by_key"] == {"POKEMON_TCG|Japanese|UNTRUSTED_HOST": 1}
    assert db.runs[-1]["status"] == "COMPLETE" and db.runs[-1]["report"]["trigger"] == "FOUNDER"
    calls.clear()
    writes = db.writes
    again = await idx.run_index(pool, ACTOR, resume=False, fetch=fake_fetch(calls=calls), pacer=pacer())
    assert again["indexed"] == 0 and db.writes == writes
    assert calls == []                                              # current rows are skipped, no download


@pytest.mark.asyncio
async def test_a_cut_run_resumes_from_its_cursor(wire):
    db = FakeDB(library(450))
    pool = wire(db)
    calls: list[str] = []
    seen = 0

    async def cut_on_the_second_batch(url):
        nonlocal seen
        calls.append(url)
        seen += 1
        if seen == 250:
            raise asyncio.CancelledError()
        return HASHES, None

    with pytest.raises(asyncio.CancelledError):
        await idx.run_index(pool, ACTOR, max_rows=10_000, fetch=cut_on_the_second_batch, pacer=pacer())
    cut = db.runs[-1]
    assert cut["status"] == "INCOMPLETE" and cut["report"]["stopped"] == "INTERRUPTED"
    assert cut["report"]["cursor"] == ["POKEMON_TCG", "TCGdex", "English", "sv1-0199"]
    assert len(db.fingerprints) == 200 and not db.locked
    calls.clear()
    resumed = await idx.run_index(pool, ACTOR, max_rows=10_000, fetch=fake_fetch(calls=calls), pacer=pacer())
    assert resumed["resumed_from"] == str(cut["id"]) and resumed["status"] == "COMPLETE"
    assert len(db.fingerprints) == 450 and resumed["indexed_total"] == 450
    assert all(int(url.split("/")[-2]) >= 200 for url in calls)   # nothing before the cursor again


@pytest.mark.asyncio
async def test_a_host_that_is_down_is_left_alone_and_the_run_continues(wire):
    down = library(30, host="www.dbs-cardgame.com")
    for row in down:
        row.update(system_code="DRAGON_BALL_SUPER_MASTERS", provider="Bandai")
    up = library(20)
    db = FakeDB(down + up)
    pool = wire(db)
    calls: list[str] = []
    failures = {row["image_url"]: idx.DOWNLOAD_FAILED for row in down}
    report = await idx.run_index(pool, ACTOR, fetch=fake_fetch(failures, calls), pacer=pacer())
    assert len(db.fingerprints) == 20
    assert "www.dbs-cardgame.com" in report["hosts_paused"]
    dbs_calls = [url for url in calls if "dbs-cardgame" in url]
    assert len(dbs_calls) <= idx.HOST_PAUSE_AFTER_FAILURES + idx.PER_HOST_CONCURRENCY
    counts = report["failures_by_key"]
    assert counts["DRAGON_BALL_SUPER_MASTERS|English|DOWNLOAD_FAILED"] == len(dbs_calls)
    assert counts["DRAGON_BALL_SUPER_MASTERS|English|HOST_PAUSED"] == 30 - len(dbs_calls)
    assert report["status"] == "INCOMPLETE"                          # paused rows stay for the next run
    assert all("dbs-cardgame" not in s["host"] or s["reason"] == "DOWNLOAD_FAILED" for s in report["failure_samples"])


@pytest.mark.asyncio
async def test_a_bad_picture_is_recorded_and_the_run_carries_on(wire):
    cards = library(5)
    db = FakeDB(cards)
    pool = wire(db)
    report = await idx.run_index(pool, ACTOR, pacer=pacer(),
                                 fetch=fake_fetch({cards[2]["image_url"]: idx.IMAGE_UNREADABLE}))
    assert len(db.fingerprints) == 4
    assert report["failures_by_key"] == {"POKEMON_TCG|English|IMAGE_UNREADABLE": 1}
    assert report["failure_samples"][0]["provider_id"] == "sv1-0002"

    async def explodes(url):
        raise RuntimeError("decoder crashed")
    db2 = FakeDB(library(3))
    report = await idx.run_index(wire(db2), ACTOR, fetch=explodes, pacer=pacer())
    assert report["status"] != "FAILED" and report["failures_by_key"] == {"POKEMON_TCG|English|DOWNLOAD_FAILED": 3}


@pytest.mark.asyncio
async def test_only_a_platform_admin_can_run_it_and_one_run_at_a_time(wire):
    db = FakeDB(library(3), admin=False)
    pool = wire(db)
    with pytest.raises(PermissionError):
        await idx.run_index(pool, ACTOR, fetch=fake_fetch(), pacer=pacer())
    assert db.fingerprints == {} and db.runs == [] and not db.locked
    db.admin, db.locked = True, True
    busy = await idx.run_index(pool, ACTOR, fetch=fake_fetch(), pacer=pacer())
    assert busy == {"executed": False, "reason": "ALREADY_RUNNING"} and db.fingerprints == {}


@pytest.mark.asyncio
async def test_size_guard_stops_before_a_batch_that_would_pass_100_mb(wire):
    db = FakeDB(library(300), base_bytes=idx.TABLE_SIZE_LIMIT_BYTES - 50 * 1024)
    pool = wire(db)
    calls: list[str] = []
    report = await idx.run_index(pool, ACTOR, fetch=fake_fetch(calls=calls), pacer=pacer())
    assert report["stopped"] == "SIZE_LIMIT" and report["status"] == "INCOMPLETE"
    assert calls == [] and db.fingerprints == {}
    assert report["size"]["projected_bytes"] > report["size"]["limit_bytes"]


@pytest.mark.asyncio
async def test_row_cap_and_time_budget_bound_a_run(wire):
    db = FakeDB(library(450))
    pool = wire(db)
    report = await idx.run_index(pool, ACTOR, max_rows=250, fetch=fake_fetch(), pacer=pacer())
    assert report["attempted"] == 250 and report["stopped"] == "ROW_CAP" and len(db.fingerprints) == 250
    ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0])
    report = await idx.run_index(pool, ACTOR, time_budget_seconds=50, fetch=fake_fetch(), pacer=pacer(),
                                 clock=lambda: next(ticks, 100.0))
    assert report["stopped"] == "TIME_BUDGET" and report["batches"] == 1


@pytest.mark.asyncio
async def test_import_hook_takes_one_small_batch_of_the_newest_sets_and_never_raises(wire):
    old = [card("ONE_PIECE_CARD_GAME", "English", f"OP01-{i:03d}", f"https://en.onepiece-cardgame.com/images/OP01-{i:03d}.png",
                provider="Punk", set_id="OP01", set_name="Romance Dawn", release="2022-12-02") for i in range(150)]
    new = [card("ONE_PIECE_CARD_GAME", "English", f"OP13-{i:03d}", f"https://en.onepiece-cardgame.com/images/OP13-{i:03d}.png",
                provider="Punk", set_id="OP13", set_name="Newest", release="2026-11-07") for i in range(30)]
    db = FakeDB(old + new)
    pool = wire(db)
    report = await idx.index_after_reference_sync(pool, ACTOR, "ONE_PIECE_CARD_GAME", fetch=fake_fetch())
    assert report["indexed"] == idx.IMPORT_HOOK_MAX_ROWS and report["batches"] == 1
    assert all(key[3] in {c["provider_id"] for c in db.cards} for key in db.fingerprints)
    assert {k[3] for k in db.fingerprints} >= {c["provider_id"] for c in new}   # newest set first
    assert db.runs[-1]["report"]["trigger"] == "IMPORT"

    class Broken:
        @asynccontextmanager
        async def acquire(self):
            raise OSError("database unreachable")
            yield
    assert (await idx.index_after_reference_sync(Broken(), ACTOR, "POKEMON_TCG"))["executed"] is False


def test_the_job_fingerprint_is_exactly_the_scans_fingerprint(monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (600, 838), (40, 90, 160)).save(buffer, "PNG")
    payload = recognition_images.ReferenceImagePayload(content_type="image/png", data=buffer.getvalue())

    async def fetch(url, **_kwargs):
        return payload
    monkeypatch.setattr(recognition_images, "_fetch_reference_image_uncached", fetch)
    monkeypatch.setattr(idx, "_fetch_reference_image_uncached", fetch)
    url = "https://assets.tcgdex.net/en/sv/sv1/1/high.png"
    recognition_images._REFERENCE_HASH_CACHE.pop(url, None)
    scan = asyncio.run(recognition_images.reference_image_hashes(url))
    job, reason = asyncio.run(idx.fingerprint_picture(url))
    assert reason is None and job == scan and len(job) >= 1
    assert asyncio.run(idx.fingerprint_picture("https://example.com/x.png")) == (None, idx.UNTRUSTED_HOST)


def test_the_job_reuses_the_scans_version_writer_and_pocket_rule():
    source = (ROOT / "backend/app/reference_fingerprint_index.py").read_text(encoding="utf-8")
    assert "from .recognition_reference_index import FINGERPRINT_VERSION" in source
    assert "rebuild_provider_reference_index" in source and "digital_reference_sql(\"c\", \"s\")" in source
    assert "not {POCKET_SQL}" in idx.ELIGIBLE_SQL.replace(idx.POCKET_SQL, "{POCKET_SQL}")
    assert "(c.system_code,c.provider,c.language,c.provider_id)>($4,$5,$6,$7)" in idx.ELIGIBLE_SQL
    assert "rf.image_url is distinct from c.image_url" in idx.ELIGIBLE_SQL
    assert idx.BATCH_SIZE == 200 and idx.TABLE_SIZE_LIMIT_BYTES == 100 * 1024 * 1024


def test_routes_are_platform_admin_only_and_need_the_confirm_word():
    from pydantic import ValidationError
    from app.access_control import require_platform_admin_request
    from app.reference_fingerprint_index_api import IndexRunRequest, router

    assert any(getattr(dep.dependency, "__name__", "") == require_platform_admin_request.__name__
               for dep in router.dependencies)
    with pytest.raises(ValidationError):
        IndexRunRequest(confirm="yes")
    with pytest.raises(ValidationError):
        IndexRunRequest(confirm=idx.CONFIRMATION, max_rows=idx.MAX_ROWS_LIMIT + 1)
    assert IndexRunRequest(confirm=idx.CONFIRMATION).resume is True
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(reference_fingerprint_index_router, dependencies=[Depends(require_platform_admin_request)])" in main


def test_the_import_hook_runs_from_the_existing_source_sync_only():
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    body = source.split("async def sync_source(", 1)[1].split("\nasync def ", 1)[0]
    assert "index_after_reference_sync(pool,actor,system)" in body
    assert "status=='COMPLETE' and source!='cardtrader_sealed'" in body
    # No new loop or scheduler anywhere.
    for path in (ROOT / "backend/app").glob("reference_fingerprint_index*.py"):
        text = path.read_text(encoding="utf-8")
        assert "while True" not in text or path.name == "reference_fingerprint_index.py"
        assert "create_task" not in text or path.name.endswith("_api.py")


def test_the_scan_path_is_untouched():
    # The scan still downloads and compares as before: no scan module imports the job.
    for name in ("recognition.py", "recognition_engine.py", "recognition_images.py",
                 "recognition_provider_reference_index.py", "reference_library.py"):
        text = (ROOT / "backend/app" / name).read_text(encoding="utf-8")
        assert "reference_fingerprint_index" not in text, name
    engine = (ROOT / "backend/app/recognition_engine.py").read_text(encoding="utf-8")
    assert re.search(r"\b8\b", engine)                       # the 8-candidate comparison is unchanged
