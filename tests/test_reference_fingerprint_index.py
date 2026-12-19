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
        self.pages = 0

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
        if sql == idx.CLOSE_STALE_SQL:
            for run in self.db.runs:
                if run["source"] == args[0] and run["status"] == "RUNNING":
                    run.update(status="INCOMPLETE", report={**run["report"], "stopped": "INTERRUPTED"})
            return "UPDATE 1"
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

    def visible(self, system=None, language=None):
        from app.reference_applicability import is_digital_pocket
        for row in self.db.cards:
            if not (row["image_url"] or "").startswith("https://"):
                continue
            if is_digital_pocket(row["provider"], row["system_code"], row["language"], row["set_id"], row["set_name"]):
                continue
            if system and row["system_code"] != system or language and row["language"] != language:
                continue
            yield row

    async def fetch(self, sql, *args):
        pk = lambda r: (r["provider"], r["system_code"], r["language"], r["provider_id"])
        if sql == idx.CARD_PAGE_SQL:
            system, language, c0, c1, c2, c3, limit = args
            rows = sorted((r for r in self.visible(system, language)
                           if c0 is None or pk(r) > (c0, c1, c2, c3)), key=pk)
            self.db.pages += 1
            return rows[:limit]
        if sql == idx.NEWEST_PAGE_SQL:
            system, limit = args
            rows = sorted(self.visible(system), key=pk)
            rows.sort(key=lambda r: r["release_date"] or "", reverse=True)
            return rows[:limit]
        if sql == idx.FINGERPRINTS_FOR_KEYS_SQL:
            version, providers, systems, languages, ids = args
            assert version == FINGERPRINT_VERSION
            out = []
            for key in zip(providers, systems, languages, ids):
                row = {"provider": key[0], "system_code": key[1], "language": key[2], "provider_id": key[3]}
                current = self.db.fingerprints.get(self.db.key(row))
                if current:
                    out.append({**row, "image_url": current["image_url"]})
            return out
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


def pacer(**kwargs):
    return idx.HostPacer(gap=0, pause_base=0.001, **kwargs)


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
    assert cut["report"]["cursor"] == ["TCGdex", "POKEMON_TCG", "English", "sv1-0199"]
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
    # Paused and tried again after each pause, then left for the next run.
    assert len(dbs_calls) <= idx.HOST_PAUSE_AFTER_FAILURES * (idx.HOST_MAX_PAUSES + 1) + idx.PER_HOST_CONCURRENCY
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
async def test_import_hook_takes_one_small_batch_of_the_newest_sets_and_never_raises(wire, monkeypatch):
    # The hook builds its own pacer; the real 0.25 s gap between 100 downloads made
    # this one test take 25 s of the 300 s Railway allows the whole suite.
    real_pacer = idx.HostPacer
    monkeypatch.setattr(idx, "HostPacer", lambda **kwargs: real_pacer(gap=0, **kwargs))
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
    job, reason, _ = asyncio.run(idx.fingerprint_picture(url))
    assert reason is None and job == scan and len(job) >= 1
    assert asyncio.run(idx.fingerprint_picture("https://example.com/x.png")) == (None, idx.UNTRUSTED_HOST, None)


def test_the_job_reuses_the_scans_version_writer_and_pocket_rule():
    source = (ROOT / "backend/app/reference_fingerprint_index.py").read_text(encoding="utf-8")
    assert "from .recognition_reference_index import FINGERPRINT_VERSION" in source
    assert "rebuild_provider_reference_index" in source and "digital_reference_sql(\"c\", \"s\")" in source
    assert "not {POCKET_SQL}" in idx.CARD_PAGE_SQL.replace(idx.POCKET_SQL, "{POCKET_SQL}")
    # Keyset in the primary key's own order, and no join to the fingerprint table
    # in the page query (4 Dec: that join took the 15 s statement limit on Pokemon).
    assert "(c.provider,c.system_code,c.language,c.provider_id)>($3,$4,$5,$6)" in idx.CARD_PAGE_SQL
    assert "order by c.provider,c.system_code,c.language,c.provider_id" in idx.CARD_PAGE_SQL
    assert "recognition_provider_reference_fingerprints" not in idx.CARD_PAGE_SQL
    assert "unnest($2::text[],$3::text[],$4::text[],$5::text[])" in idx.FINGERPRINTS_FOR_KEYS_SQL
    assert "rf.fingerprint_version=$1" in idx.FINGERPRINTS_FOR_KEYS_SQL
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


# ---- 4 Dec 2026: the Pokemon run (host pauses, Retry-After, stale receipts) ----

@pytest.mark.asyncio
async def test_pictures_that_cannot_be_decoded_never_pause_their_host(wire):
    # The Pokemon run began with CardTrader's 180 px "preview_" thumbnails: five
    # undecodable in a row paused cardtrader.com and skipped 91 rows.
    cards = library(40, host="cardtrader.com")
    db = FakeDB(cards)
    pool = wire(db)
    unreadable = {row["image_url"]: idx.IMAGE_UNREADABLE for row in cards[:12]}
    calls: list[str] = []
    report = await idx.run_index(pool, ACTOR, fetch=fake_fetch(unreadable, calls), pacer=pacer())
    assert len(calls) == 40 and len(db.fingerprints) == 28
    assert report["hosts_paused"] == [] and report["status"] == "COMPLETE"
    assert report["failures_by_key"] == {"POKEMON_TCG|English|IMAGE_UNREADABLE": 12}


@pytest.mark.asyncio
async def test_a_429_with_retry_after_pauses_the_host_and_the_row_is_asked_again(wire):
    cards = library(6)
    db = FakeDB(cards)
    pool = wire(db)
    asked: dict[str, int] = {}
    slept: list[float] = []

    async def busy_once(url):
        asked[url] = asked.get(url, 0) + 1
        if url == cards[2]["image_url"] and asked[url] == 1:
            return None, idx.RATE_LIMITED, 7.0
        return HASHES, None

    async def fake_sleep(seconds):
        slept.append(seconds)

    clock = [0.0]

    def tick_clock():
        clock[0] += 0.01
        return clock[0]

    paced = idx.HostPacer(gap=0, sleep=fake_sleep, clock=tick_clock)
    report = await idx.run_index(pool, ACTOR, fetch=busy_once, pacer=paced, clock=tick_clock)
    assert len(db.fingerprints) == 6 and asked[cards[2]["image_url"]] == 2
    assert any(6.5 <= s <= 7.0 for s in slept)              # waited for the host's Retry-After
    assert report["status"] == "COMPLETE" and report["hosts_paused"] == []


@pytest.mark.asyncio
async def test_a_host_whose_pause_outlasts_the_run_is_left_but_the_other_hosts_finish(wire):
    stuck = library(10, host="cardtrader.com")
    for row in stuck:
        row.update(provider="CardTrader")
    fine = library(10)
    db = FakeDB(stuck + fine)
    pool = wire(db)

    async def fetch(url):
        if "cardtrader.com" in url:
            return None, idx.RATE_LIMITED, 600.0
        return HASHES, None

    report = await idx.run_index(pool, ACTOR, fetch=fetch, pacer=pacer(), time_budget_seconds=60)
    assert len(db.fingerprints) == 10                        # every TCGdex row
    assert report["hosts_paused"] == ["cardtrader.com"]
    assert report["status"] == "INCOMPLETE" and report["stopped"] is None


@pytest.mark.asyncio
async def test_a_receipt_left_running_by_a_deploy_is_closed_and_its_cursor_resumed(wire):
    db = FakeDB(library(450))
    pool = wire(db)
    await idx.run_index(pool, ACTOR, max_rows=200, fetch=fake_fetch(), pacer=pacer())
    db.runs[-1]["status"] = "RUNNING"                       # as if the deploy cut it
    resumed = await idx.run_index(pool, ACTOR, max_rows=10_000, fetch=fake_fetch(), pacer=pacer())
    assert db.runs[-2]["status"] == "INCOMPLETE" and db.runs[-2]["report"]["stopped"] == "INTERRUPTED"
    assert resumed["resumed_from"] == str(db.runs[-2]["id"]) and len(db.fingerprints) == 450


@pytest.mark.asyncio
async def test_a_cursor_in_the_old_column_order_is_not_resumed(wire):
    db = FakeDB(library(5))
    pool = wire(db)
    db.runs.append({"id": uuid4(), "source": idx.SOURCE, "status": "INCOMPLETE", "started_at": -1,
                    "finished_at": None, "cards_loaded": 0,
                    "report": {"trigger": "FOUNDER", "fingerprint_version": FINGERPRINT_VERSION,
                               "system_code": None, "language": None, "drained": False,
                               "cursor": ["POKEMON_TCG", "TCGdex", "English", "sv1-0003"]}})
    report = await idx.run_index(pool, ACTOR, fetch=fake_fetch(), pacer=pacer())
    assert report["resumed_from"] is None and len(db.fingerprints) == 5


@pytest.mark.asyncio
async def test_already_indexed_cards_are_skipped_page_by_page_without_downloads(wire):
    cards = library(1_200)
    db = FakeDB(cards)
    for row in cards[:1_150]:
        db.fingerprints[db.key(row)] = {"image_url": row["image_url"], "hashes": HASHES}
    pool = wire(db)
    calls: list[str] = []
    report = await idx.run_index(pool, ACTOR, fetch=fake_fetch(calls=calls), pacer=pacer())
    assert len(calls) == 50 and report["indexed"] == 50 and report["status"] == "COMPLETE"


def test_fingerprint_picture_reads_429_and_retry_after_from_the_shared_download(monkeypatch):
    async def busy(url, *, max_bytes, timeout_seconds, on_status=None):
        on_status(429, "7")
        return None
    monkeypatch.setattr(idx, "_fetch_reference_image_uncached", busy)
    assert asyncio.run(idx.fingerprint_picture("https://assets.tcgdex.net/en/sv/sv1/1/high.webp")) == (
        None, idx.RATE_LIMITED, 7.0)

    async def gone(url, *, max_bytes, timeout_seconds, on_status=None):
        on_status(404, None)
        return None
    monkeypatch.setattr(idx, "_fetch_reference_image_uncached", gone)
    assert asyncio.run(idx.fingerprint_picture("https://assets.tcgdex.net/en/sv/sv1/1/high.webp")) == (
        None, idx.DOWNLOAD_FAILED, None)


def test_the_scan_download_is_unchanged_when_nobody_asks_for_the_status():
    import inspect
    signature = inspect.signature(recognition_images._fetch_reference_image_uncached)
    assert signature.parameters["on_status"].default is None
    source = inspect.getsource(recognition_images._reference_image_hashes_uncached)
    assert "on_status" not in source


# --- R6 (4 Dec 2026): every picture the same day, and CardTrader thumbnails ---------------


@pytest.mark.parametrize("url, expected", [
    ("https://cardtrader.com/uploads/blueprints/image/122952/preview_snivy-holo-promo.jpg",
     "https://cardtrader.com/uploads/blueprints/image/122952/snivy-holo-promo.jpg"),
    ("https://www.cardtrader.com/uploads/blueprints/image/122952/preview_x.png",
     "https://www.cardtrader.com/uploads/blueprints/image/122952/x.png"),
    # Anything that is not CardTrader's exact thumbnail path is left alone.
    ("https://cardtrader.com/uploads/blueprints/image/122952/show_x.jpg",
     "https://cardtrader.com/uploads/blueprints/image/122952/show_x.jpg"),
    ("https://cardtrader.com/uploads/blueprints/image/122952/preview_x.jpg?v=1",
     "https://cardtrader.com/uploads/blueprints/image/122952/preview_x.jpg?v=1"),
    ("https://evil.example/uploads/blueprints/image/1/preview_x.jpg",
     "https://evil.example/uploads/blueprints/image/1/preview_x.jpg"),
    ("https://assets.tcgdex.net/en/sv/sv1/1/high.webp", "https://assets.tcgdex.net/en/sv/sv1/1/high.webp"),
])
def test_only_cardtrader_thumbnails_map_to_their_full_picture(url, expected):
    assert idx.full_size_picture_url(url) == expected


def test_a_cardtrader_thumbnail_is_fingerprinted_from_its_full_picture_and_the_floor_stays(monkeypatch):
    thumb = "https://cardtrader.com/uploads/blueprints/image/122952/preview_snivy.jpg"
    fetched: list[str] = []

    def picture(width, height):
        buffer = io.BytesIO()
        Image.new("RGB", (width, height), (40, 90, 160)).save(buffer, "JPEG")
        return recognition_images.ReferenceImagePayload(content_type="image/jpeg", data=buffer.getvalue())

    async def full(url, **_kwargs):
        fetched.append(url)
        return picture(734, 1024)
    monkeypatch.setattr(idx, "_fetch_reference_image_uncached", full)
    hashes, reason, _ = asyncio.run(idx.fingerprint_picture(thumb))
    assert reason is None and hashes and fetched == [idx.full_size_picture_url(thumb)]

    async def small(url, **_kwargs):
        return picture(180, 251)
    monkeypatch.setattr(idx, "_fetch_reference_image_uncached", small)
    # A 180 px picture is still refused: the relaxed floor is for display only.
    assert asyncio.run(idx.fingerprint_picture(thumb))[1] == idx.IMAGE_UNREADABLE


def _games():
    pokemon = library(450)
    kayou = [card("NARUTO_KAYOU", "Chinese", f"ky-{i:04d}", f"https://narutocardgame.gg/k/{i}.png",
                  provider="Naruto Card Game Archive", set_id="K1", set_name="Kayou 1") for i in range(120)]
    return pokemon + kayou


@pytest.mark.asyncio
async def test_the_daily_drain_indexes_every_game_with_no_row_cap_then_rests_until_the_next_day(wire):
    db = FakeDB(_games())
    pool = wire(db)
    first = await idx.run_daily_index(pool, ACTOR, slot=0, fetch=fake_fetch(), pacer=pacer())
    assert first["executed"] and first["drained"] and first["indexed"] == 570      # not capped at 100
    assert {k[0] for k in db.fingerprints} == {"POKEMON_TCG", "NARUTO_KAYOU"}
    assert db.runs[-1]["report"]["trigger"] == idx.DAILY_TRIGGER
    calls: list[str] = []
    again = await idx.run_daily_index(pool, ACTOR, slot=0, fetch=fake_fetch(calls=calls), pacer=pacer())
    assert again == {"executed": False, "reason": "DRAINED_TODAY"} and calls == []
    # The next day starts from the beginning: new cards (and earlier failures) are tried again.
    db.cards.append(card("POKEMON_TCG", "English", "sv9-0001", "https://assets.tcgdex.net/en/sv/sv9/1/high.webp"))
    nextday = await idx.run_daily_index(pool, ACTOR, slot=len(db.runs), fetch=fake_fetch(), pacer=pacer())
    assert nextday["executed"] and nextday["indexed"] == 1 and nextday["drained"]


@pytest.mark.asyncio
async def test_a_daily_step_cut_by_its_time_budget_resumes_on_the_next_pass(wire):
    db = FakeDB(_games())
    pool = wire(db)
    ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0])
    first = await idx.run_daily_index(pool, ACTOR, slot=0, fetch=fake_fetch(), pacer=pacer(),
                                      time_budget_seconds=50, clock=lambda: next(ticks, 100.0))
    assert first["stopped"] == "TIME_BUDGET" and first["indexed"] == 200 and not first["drained"]
    second = await idx.run_daily_index(pool, ACTOR, slot=0, fetch=fake_fetch(), pacer=pacer())
    assert second["resumed_from"] == str(db.runs[0]["id"]) and second["drained"]
    assert len(db.fingerprints) == 570


@pytest.mark.asyncio
async def test_the_daily_drain_never_raises_into_the_catalogue_pass():
    class Broken:
        @asynccontextmanager
        async def acquire(self):
            raise OSError("database unreachable")
            yield
    assert (await idx.run_daily_index(Broken(), ACTOR, slot=0))["executed"] is False


def test_the_daily_drain_runs_after_the_source_syncs_in_the_existing_pass():
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    body = source.split("async def daily_pass(", 1)[1].split("\nasync def ", 1)[0]
    syncs = body.index("await sync_source(pool,actor,source,settings)")
    drain = body.index("await run_daily_index(pool,actor,slot=daily_slot(now))")
    assert syncs < drain
    assert idx.DAILY_PASS_TIME_BUDGET_SECONDS <= 600
