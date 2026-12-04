"""A complete stored picture index for the scanner (plan 24-C, step 3 parts 1-2).

The scanner compares a photo with reference pictures. Only 4,506 of about
67,000 reference cards with a picture had a stored fingerprint (One Piece from
1 Oct, a few Dragon Ball, no Pokemon), so most scans download candidate
pictures during the scan. This module fills
``tcg.recognition_provider_reference_fingerprints`` for every reference card
with a picture on a trusted host, using exactly the fingerprint the scan uses
today (``recognition_images._fingerprints``, ``FINGERPRINT_VERSION``).

Nothing in the scan path changes here: the scan still downloads what it
downloads today and still compares at most 8 candidates. Those change only
after the coverage read-back (plan 24-C step 3 parts 3-4).

How a run behaves:

* founder-started (route with a confirm word, or the script), never an
  always-on loop; one run at a time (advisory lock);
* keyset batches of 200 in a fixed order, the cursor saved after every batch
  in ``tcg.reference_sync_runs`` (source ``reference_fingerprint_index``), so
  a run cut by a deploy resumes where it stopped;
* skips rows already current (same image URL and fingerprint version) and
  TCG Pocket (digital) printings, which the scan never offers;
* polite to each picture host: at most two requests at a time per host and a
  gap between requests; a host that fails five times in a row is left alone
  for the rest of the run (its rows stay eligible for the next run);
* failures are counted by our own reason code, never a provider message;
* a per-run row cap and time budget, and a size guard: the run stops before a
  batch that would take the table past 100 MB.

New reference cards get their fingerprint from the catalogue import itself
(``index_after_reference_sync``, called by the daily source sync after a
source loads): a small bounded batch, newest sets first, no second scheduler.

Every picture the same day (R6, 4 Dec 2026): the import hook alone covered
only 100 newest cards per source, so older gaps (about 3,600 Japanese Pokemon
left after a host pause, all 2,679 Naruto Kayou cards) waited for a founder
run. ``run_daily_index`` is called by the existing daily catalogue pass after
its source syncs: a resumable pass over every game with no row cap, paced by
the same per-host limits and bounded to ``DAILY_PASS_TIME_BUDGET_SECONDS`` per
pass, so it holds the catalogue lock for minutes, not hours. Each later pass
resumes from the saved cursor until the library is drained for that day; the
next day (after the 03:00 UK source syncs) starts again from the beginning, so
pictures that failed or whose host paused are tried once a day.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

from .db import user_connection
from .recognition_images import (
    RecognitionImageError,
    TRUSTED_REFERENCE_HOSTS,
    _fetch_reference_image_uncached,
    _fingerprints,
    _open_image,
    _trusted_reference_url,
)
from .recognition_provider_reference_index import rebuild_provider_reference_index
from .recognition_reference_index import FINGERPRINT_VERSION
from .reference_applicability import digital_reference_sql

log = logging.getLogger(__name__)

SOURCE = "reference_fingerprint_index"
CONFIRMATION = "INDEX_REFERENCE_PICTURES"
LOCK_NAME = "reference-fingerprint-index"
BATCH_SIZE = 200
DEFAULT_MAX_ROWS = 5_000
MAX_ROWS_LIMIT = 80_000
DEFAULT_TIME_BUDGET_SECONDS = 1_800.0
MAX_TIME_BUDGET_SECONDS = 4 * 3_600.0
TABLE_SIZE_LIMIT_BYTES = 100 * 1024 * 1024
DEFAULT_ROW_BYTES = 1_024           # used until the table has rows to measure
PER_HOST_CONCURRENCY = 2
PER_HOST_GAP_SECONDS = 0.25
HOST_PAUSE_AFTER_FAILURES = 5
MAX_FAILURE_SAMPLES = 50
# The daily drain (run_daily_index): every game, no row cap, a time budget per pass.
DAILY_TRIGGER = "DAILY"
DAILY_PASS_TIME_BUDGET_SECONDS = 600.0
# The catalogue import's own share: small, newest sets first.
IMPORT_HOOK_MAX_ROWS = 100
IMPORT_HOOK_TIME_BUDGET_SECONDS = 30.0

# Our reason codes (never a provider message, URL body or credential).
UNTRUSTED_HOST = "UNTRUSTED_HOST"
DOWNLOAD_FAILED = "DOWNLOAD_FAILED"          # host down, HTTP error, wrong type, too large or too small
IMAGE_UNREADABLE = "IMAGE_UNREADABLE"
NOT_WRITTEN = "NOT_WRITTEN"                   # picture changed or card left the library mid-run
HOST_PAUSED = "HOST_PAUSED"                   # not attempted: the host kept failing after its pauses
RATE_LIMITED = "RATE_LIMITED"                 # HTTP 429/503: the host asked us to wait

# A host whose downloads fail (or which says "wait") is paused for a while, then
# tried again, so a busy host costs time, not rows. Pictures that download but
# cannot be decoded say nothing about the host and never pause it.
HOST_PAUSE_BASE_SECONDS = 30.0
HOST_PAUSE_MAX_SECONDS = 600.0
HOST_MAX_PAUSES = 4                           # then the host is left for the next run
RATE_LIMIT_ATTEMPTS = 3                       # a 429/503 row is asked again after the pause

POCKET_SQL = digital_reference_sql("c", "s")

# Cards with a picture, one page at a time in the primary key's own order
# (provider, system_code, language, provider_id), so each page is an index range
# read. 4 Dec 2026: the first version joined the fingerprint table inside this
# query and ordered by another column order; for Pokémon the planner joined
# 33,430 cards through a non-unique index (6.8 million comparisons) and the query
# hit the 15 s statement limit after one batch. Which cards are already indexed
# is now a second, exact-key lookup (FINGERPRINTS_FOR_KEYS_SQL).
# $1 system_code|null, $2 language|null, $3..$6 cursor or nulls, $7 limit.
CARD_PAGE_SQL = f"""
select c.provider,c.system_code,c.language,c.provider_id,c.image_url,s.release_date
from tcg.reference_cards c
join tcg.reference_sets s
  on s.provider=c.provider and s.system_code=c.system_code
 and s.language=c.language and s.set_id=c.set_id
where c.image_url is not null and btrim(c.image_url)<>''
  and c.image_url like 'https://%'
  and (s.release_date is null or s.release_date<=current_date)
  and not {POCKET_SQL}
  and ($1::text is null or c.system_code=$1)
  and ($2::text is null or c.language=$2)
  and ($3::text is null or (c.provider,c.system_code,c.language,c.provider_id)>($3,$4,$5,$6))
order by c.provider,c.system_code,c.language,c.provider_id
limit $7
"""

# The import hook's share: the newest sets first, for one game (bounded page).
# $1 system_code, $2 limit.
NEWEST_PAGE_SQL = f"""
select c.provider,c.system_code,c.language,c.provider_id,c.image_url,s.release_date
from tcg.reference_cards c
join tcg.reference_sets s
  on s.provider=c.provider and s.system_code=c.system_code
 and s.language=c.language and s.set_id=c.set_id
where c.image_url is not null and btrim(c.image_url)<>''
  and c.image_url like 'https://%'
  and (s.release_date is null or s.release_date<=current_date)
  and not {POCKET_SQL}
  and c.system_code=$1
order by s.release_date desc nulls last,c.provider,c.system_code,c.language,c.provider_id
limit $2
"""

# Current fingerprints for exactly these cards, by the table's unique key.
# $1 version, $2..$5 parallel key arrays.
FINGERPRINTS_FOR_KEYS_SQL = """
select rf.provider,rf.system_code,rf.language,rf.provider_id,rf.image_url
from unnest($2::text[],$3::text[],$4::text[],$5::text[]) k(provider,system_code,language,provider_id)
join tcg.recognition_provider_reference_fingerprints rf
  on rf.provider=k.provider and rf.system_code=k.system_code
 and rf.language=k.language and rf.provider_id=k.provider_id
 and rf.fingerprint_version=$1
"""
CARD_PAGE_ROWS = 500
MAX_PAGES_PER_BATCH = 200          # at most 100,000 cards looked at to fill one batch
CURSOR_ORDER = "pk-v2"             # receipts with another cursor order start afresh

# A run cut by a deploy leaves its receipt RUNNING; the next run (holding the
# lock, so nothing else is running) closes it.
CLOSE_STALE_SQL = """
update tcg.reference_sync_runs
   set status='INCOMPLETE',finished_at=now(),
       report=coalesce(report,'{}'::jsonb)||jsonb_build_object('stopped','INTERRUPTED')
 where source=$1 and status='RUNNING'
"""

COVERAGE_SQL = f"""
select c.system_code,c.language,
  count(*)::integer as with_picture,
  count(*) filter (where h.trusted)::integer as trusted_host,
  count(*) filter (where rf.provider_id is not null and rf.image_url=c.image_url)::integer as indexed_current,
  count(*) filter (where rf.provider_id is not null and rf.image_url is distinct from c.image_url)::integer as stale,
  count(*) filter (where h.trusted and rf.provider_id is null)::integer as missing
from tcg.reference_cards c
join tcg.reference_sets s
  on s.provider=c.provider and s.system_code=c.system_code
 and s.language=c.language and s.set_id=c.set_id
left join tcg.recognition_provider_reference_fingerprints rf
  on rf.provider=c.provider and rf.system_code=c.system_code
 and rf.language=c.language and rf.provider_id=c.provider_id
 and rf.fingerprint_version=$1
cross join lateral (
  select exists(
    select 1 from unnest($2::text[]) t(host)
    where lower(split_part(split_part(c.image_url,'://',2),'/',1)) in (t.host)
       or lower(split_part(split_part(c.image_url,'://',2),'/',1)) like '%.' || t.host
  ) and c.image_url like 'https://%' as trusted
) h
where c.image_url is not null and btrim(c.image_url)<>''
  and (s.release_date is null or s.release_date<=current_date)
  and not {POCKET_SQL}
group by c.system_code,c.language
order by c.system_code,c.language
"""

TABLE_SIZE_SQL = """
select pg_total_relation_size('tcg.recognition_provider_reference_fingerprints')::bigint as bytes,
       (select count(*) from tcg.recognition_provider_reference_fingerprints)::bigint as rows
"""

LATEST_RUN_SQL = """
select id,status,started_at,finished_at,cards_loaded,report
from tcg.reference_sync_runs
where source=$1 and ($2::text is null or report->>'trigger'=$2)
order by started_at desc
limit 1
"""

# A fetcher answers (hashes, reason) or (hashes, reason, retry_after_seconds).
Fetcher = Callable[[str], Awaitable[tuple]]


def full_size_picture_url(url: str) -> str:
    """CardTrader's full blueprint picture for its exact thumbnail URL; any other URL unchanged."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    host = (parsed.hostname or "").casefold()
    directory, _, filename = parsed.path.rpartition("/")
    if (parsed.scheme == "https" and host in {"cardtrader.com", "www.cardtrader.com"}
            and parsed.port in {None, 443} and not parsed.query and not parsed.fragment
            and parsed.username is None and parsed.password is None
            and re.fullmatch(r"/uploads/blueprints/image/[0-9]+", directory)
            and re.fullmatch(r"preview_[A-Za-z0-9_.()-]+\.(?:png|webp|jpg|jpeg)", filename, flags=re.I)):
        return parsed._replace(path=f"{directory}/{filename.removeprefix('preview_')}").geturl()
    return url


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""


async def fingerprint_picture(url: str) -> tuple[tuple[int, ...] | None, str | None]:
    """The scan's own fingerprint for one reference picture, with our reason on failure.

    Same steps as ``recognition_images.reference_image_hashes`` (trusted host,
    the shared bounded download, the same decode and ``_fingerprints``) but
    without its in-memory cache or the scan's download budget, so an index run
    neither fills the scan's cache nor counts against a scan.
    """
    if not _trusted_reference_url(url):
        return None, UNTRUSTED_HOST, None
    # CardTrader's exact blueprint thumbnail (preview_..., 180 px) is below the
    # 200 px fingerprint floor, which stays (the relaxed floor is for display
    # only). The same blueprint's full picture is fingerprinted instead: 1,148
    # Pokemon reference cards failed as IMAGE_UNREADABLE every run (4 Dec 2026).
    url = full_size_picture_url(url)
    answer: dict[str, Any] = {}

    def on_status(status: int, retry_after: str | None) -> None:
        answer["status"], answer["retry_after"] = status, retry_after

    payload = await _fetch_reference_image_uncached(url, max_bytes=10_000_000, timeout_seconds=12.0,
                                                    on_status=on_status)
    if payload is None:
        if answer.get("status") in {429, 503}:
            return None, RATE_LIMITED, _retry_after_seconds(answer.get("retry_after"))
        return None, DOWNLOAD_FAILED, None
    try:
        image, _, _ = _open_image(payload.data)
    except RecognitionImageError:
        return None, IMAGE_UNREADABLE, None
    return _fingerprints(image), None, None


def _retry_after_seconds(value: object) -> float | None:
    """Retry-After as seconds (number form only; an HTTP date falls back to our backoff)."""
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return min(max(seconds, 1.0), HOST_PAUSE_MAX_SECONDS) if seconds == seconds else None


class HostPacer:
    """Per host: at most PER_HOST_CONCURRENCY requests, a gap between starts, and pauses.

    A host is paused after ``pause_after`` failed downloads in a row, or at once
    when it answers 429/503 (for its Retry-After, else an exponential backoff).
    Its rows wait for the pause to end; they are not skipped. Only after
    HOST_MAX_PAUSES pauses, or when the pause would outlast the run's deadline,
    is the host left for the next run (its rows count as HOST_PAUSED and stay
    eligible). Other hosts carry on throughout.
    """

    def __init__(self, gap: float = PER_HOST_GAP_SECONDS, concurrency: int = PER_HOST_CONCURRENCY,
                 pause_after: int = HOST_PAUSE_AFTER_FAILURES, clock=time.monotonic, sleep=asyncio.sleep,
                 pause_base: float = HOST_PAUSE_BASE_SECONDS, max_pauses: int = HOST_MAX_PAUSES):
        self.gap, self.concurrency, self.pause_after = gap, concurrency, pause_after
        self.clock, self.sleep = clock, sleep
        self.pause_base, self.max_pauses = pause_base, max_pauses
        self.deadline: float | None = None
        self.slots: dict[str, asyncio.Semaphore] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.last_start: dict[str, float] = {}
        self.consecutive_failures: Counter[str] = Counter()
        self.pause_count: Counter[str] = Counter()
        self.paused_until: dict[str, float] = {}
        self.paused: set[str] = set()           # given up for this run

    def _pause(self, host: str, seconds: float | None) -> None:
        self.pause_count[host] += 1
        self.consecutive_failures[host] = 0
        if self.pause_count[host] > self.max_pauses:
            self.paused.add(host)
            return
        backoff = self.pause_base * (2 ** (self.pause_count[host] - 1))
        wait = min(seconds if seconds is not None else backoff, HOST_PAUSE_MAX_SECONDS)
        until = self.clock() + wait
        if self.deadline is not None and until >= self.deadline:
            self.paused.add(host)
            return
        self.paused_until[host] = max(self.paused_until.get(host, 0.0), until)

    async def run(self, host: str, task: Callable[[], Awaitable[Any]]):
        slot = self.slots.setdefault(host, asyncio.Semaphore(self.concurrency))
        async with slot:
            lock = self.locks.setdefault(host, asyncio.Lock())
            async with lock:
                while True:
                    if host in self.paused:
                        return None, HOST_PAUSED, None
                    resume_at = max(self.paused_until.get(host, -1e9),
                                    self.last_start.get(host, -1e9) + self.gap)
                    wait = resume_at - self.clock()
                    if wait <= 0:
                        break
                    await self.sleep(wait)
                self.last_start[host] = self.clock()
            return await task()

    def record(self, host: str, reason: str | None, retry_after: float | None = None) -> None:
        if reason is None:
            self.consecutive_failures[host] = 0
        elif reason == RATE_LIMITED:
            self._pause(host, retry_after)
        elif reason == DOWNLOAD_FAILED:
            self.consecutive_failures[host] += 1
            if self.consecutive_failures[host] >= self.pause_after:
                self._pause(host, None)
        # IMAGE_UNREADABLE, UNTRUSTED_HOST, HOST_PAUSED: nothing about the host's health.


def _key(row: Mapping[str, Any]) -> list[str]:
    """The primary key's own order (CURSOR_ORDER pk-v2)."""
    return [str(row["provider"]), str(row["system_code"]), str(row["language"]), str(row["provider_id"])]


async def _not_current(connection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the cards whose fingerprint is already current for the same picture URL."""
    if not rows:
        return []
    keys = [_key(row) for row in rows]
    current = await connection.fetch(
        FINGERPRINTS_FOR_KEYS_SQL, FINGERPRINT_VERSION,
        [k[0] for k in keys], [k[1] for k in keys], [k[2] for k in keys], [k[3] for k in keys])
    done = {(r["provider"], r["system_code"], r["language"], r["provider_id"]): r["image_url"] for r in current}
    return [row for row in rows if done.get(tuple(_key(row))) != row["image_url"]]


async def _eligible(connection, *, cursor: list[str] | None, limit: int, system_code: str | None,
                    language: str | None, newest_first: bool = False) -> list[dict[str, Any]]:
    """Up to ``limit`` cards still to index after ``cursor``, each step an index read."""
    if newest_first:
        page = [dict(r) for r in await connection.fetch(NEWEST_PAGE_SQL, system_code, max(limit * 5, limit))]
        return (await _not_current(connection, page))[:limit]
    found: list[dict[str, Any]] = []
    after = list(cursor) if cursor else [None, None, None, None]
    for _ in range(MAX_PAGES_PER_BATCH):
        page = [dict(r) for r in await connection.fetch(
            CARD_PAGE_SQL, system_code, language, after[0], after[1], after[2], after[3], CARD_PAGE_ROWS)]
        if not page:
            break
        for row in await _not_current(connection, page):
            found.append(row)
            if len(found) >= limit:
                return found
        after = _key(page[-1])
        if len(page) < CARD_PAGE_ROWS:
            break
    return found


async def _fingerprint_batch(rows: list[dict[str, Any]], pacer: HostPacer, fetch: Fetcher,
                             reasons: Counter, samples: list[dict[str, Any]]) -> list[tuple[dict, tuple]]:
    async def one(row: dict[str, Any]):
        url = str(row["image_url"])
        host = host_of(url)
        if not _trusted_reference_url(url):
            return row, None, UNTRUSTED_HOST
        if host in pacer.paused:
            return row, None, HOST_PAUSED

        async def attempt():
            try:
                result = await fetch(url)
            except asyncio.CancelledError:
                raise
            except Exception:  # a picture must never stop the run
                return None, DOWNLOAD_FAILED, None
            hashes, reason, retry_after = (tuple(result) + (None, None, None))[:3]
            return hashes, reason, retry_after

        hashes = reason = None
        for _ in range(RATE_LIMIT_ATTEMPTS):
            hashes, reason, retry_after = await pacer.run(host, attempt)
            if reason == HOST_PAUSED:
                break
            pacer.record(host, None if hashes else reason, retry_after)
            if reason != RATE_LIMITED:
                break
            # The host asked us to wait: this row waits with it and is asked again.
        return row, hashes, reason

    results = await asyncio.gather(*(one(row) for row in rows))
    ready: list[tuple[dict, tuple]] = []
    for row, hashes, reason in results:
        if hashes:
            ready.append((row, tuple(hashes)))
            continue
        reason = reason or DOWNLOAD_FAILED
        reasons[f"{row['system_code']}|{row['language']}|{reason}"] += 1
        if reason != HOST_PAUSED and len(samples) < MAX_FAILURE_SAMPLES:
            samples.append({"system_code": row["system_code"], "language": row["language"],
                             "provider": row["provider"], "provider_id": row["provider_id"],
                             "host": host_of(str(row["image_url"])), "reason": reason})
    return ready


async def _size_allows(connection, batch_rows: int) -> tuple[bool, dict[str, int]]:
    size = await connection.fetchrow(TABLE_SIZE_SQL)
    current, count = int(size["bytes"] or 0), int(size["rows"] or 0)
    per_row = max(DEFAULT_ROW_BYTES // 2, current // count) if count else DEFAULT_ROW_BYTES
    projected = current + per_row * batch_rows
    return projected <= TABLE_SIZE_LIMIT_BYTES, {"table_bytes": current, "table_rows": count,
                                                 "projected_bytes": projected, "limit_bytes": TABLE_SIZE_LIMIT_BYTES}


async def _write_receipt(pool, actor: UUID, run_id: UUID | None, status: str, report: dict[str, Any]) -> UUID:
    async with user_connection(pool, actor, str(uuid4())) as connection:
        if run_id is None:
            return await connection.fetchval(
                "insert into tcg.reference_sync_runs(source,status,report) values($1,$2,$3::jsonb) returning id",
                SOURCE, status, json.dumps(report, default=str))
        await connection.execute(
            """update tcg.reference_sync_runs set status=$2,cards_loaded=$3,report=$4::jsonb,
                 finished_at=case when $2='RUNNING' then null else now() end
               where id=$1 and source=$5""",
            run_id, status, int(report.get("indexed_total", 0)), json.dumps(report, default=str), SOURCE)
        return run_id


def _merge_reasons(report: Mapping[str, Any] | None) -> Counter:
    counts: Counter = Counter()
    for key, value in ((report or {}).get("failures_by_key") or {}).items():
        try:
            counts[str(key)] += int(value)
        except (TypeError, ValueError):
            continue
    return counts


async def run_index(pool, actor: UUID, *, resume: bool = True, max_rows: int = DEFAULT_MAX_ROWS,
                    time_budget_seconds: float = DEFAULT_TIME_BUDGET_SECONDS,
                    system_code: str | None = None, language: str | None = None,
                    trigger: str = "FOUNDER", newest_first: bool = False,
                    fetch: Fetcher = fingerprint_picture, pacer: HostPacer | None = None,
                    clock=time.monotonic) -> dict[str, Any]:
    """One bounded, resumable pass. Returns the run report (also stored)."""
    max_rows = max(1, min(int(max_rows), MAX_ROWS_LIMIT))
    time_budget_seconds = max(1.0, min(float(time_budget_seconds), MAX_TIME_BUDGET_SECONDS))
    pacer = pacer or HostPacer(clock=clock)
    started = clock()
    pacer.deadline = started + time_budget_seconds
    async with pool.acquire() as lock_connection:
        if not await lock_connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", LOCK_NAME):
            return {"executed": False, "reason": "ALREADY_RUNNING"}
        try:
            async with user_connection(pool, actor, str(uuid4())) as connection:
                if not await connection.fetchval("select tcg.is_platform_admin()"):
                    raise PermissionError("The reference picture index needs a platform administrator")
                previous = await connection.fetchrow(LATEST_RUN_SQL, SOURCE, trigger) if resume else None
                # We hold the lock: any RUNNING receipt is a run a deploy cut short.
                await connection.execute(CLOSE_STALE_SQL, SOURCE)
            previous_report = previous["report"] if previous else None
            if isinstance(previous_report, str):
                previous_report = json.loads(previous_report)
            carry = bool(previous_report and not previous_report.get("drained")
                         and previous_report.get("system_code") == system_code
                         and previous_report.get("language") == language
                         and previous_report.get("fingerprint_version") == FINGERPRINT_VERSION
                         and previous_report.get("cursor_order") == CURSOR_ORDER)
            cursor = list(previous_report.get("cursor") or []) if carry else None
            reasons = _merge_reasons(previous_report) if carry else Counter()
            samples: list[dict[str, Any]] = []
            report: dict[str, Any] = {
                "trigger": trigger, "fingerprint_version": FINGERPRINT_VERSION,
                "system_code": system_code, "language": language,
                "resumed_from": str(previous["id"]) if carry else None,
                "cursor": cursor, "cursor_order": CURSOR_ORDER, "batches": 0, "attempted": 0, "indexed": 0,
                "indexed_total": int(previous_report.get("indexed_total", 0)) if carry else 0,
                "max_rows": max_rows, "time_budget_seconds": time_budget_seconds,
                "drained": False, "stopped": None,
            }
            run_id = await _write_receipt(pool, actor, None, "RUNNING", report)
            status = "INCOMPLETE"
            try:
                while True:
                    if report["attempted"] >= max_rows:
                        report["stopped"] = "ROW_CAP"
                        break
                    if clock() - started >= time_budget_seconds:
                        report["stopped"] = "TIME_BUDGET"
                        break
                    limit = min(BATCH_SIZE, max_rows - report["attempted"])
                    async with user_connection(pool, actor, str(uuid4())) as connection:
                        rows = await _eligible(connection, cursor=cursor, limit=limit, system_code=system_code,
                                               language=language, newest_first=newest_first)
                        if not rows:
                            report["drained"] = not newest_first
                            break
                        allowed, size = await _size_allows(connection, len(rows))
                        report["size"] = size
                        if not allowed:
                            report["stopped"] = "SIZE_LIMIT"
                            log.warning("REFERENCE_FINGERPRINT_INDEX_SIZE_LIMIT projected=%s limit=%s",
                                        size["projected_bytes"], size["limit_bytes"])
                            break
                    # Network outside any database transaction.
                    ready = await _fingerprint_batch(rows, pacer, fetch, reasons, samples)
                    async with user_connection(pool, actor, str(uuid4())) as connection:
                        written = await rebuild_provider_reference_index(
                            connection, actor_user_id=actor, prepared=ready)
                    not_written = len(ready) - int(written["indexed"])
                    if not_written > 0:
                        # Already current (another writer) or the picture changed mid-run.
                        reasons[f"*|*|{NOT_WRITTEN}"] += not_written
                    report["batches"] += 1
                    report["attempted"] += len(rows)
                    report["indexed"] += int(written["indexed"])
                    report["indexed_total"] += int(written["indexed"])
                    if not newest_first:
                        cursor = _key(rows[-1])
                        report["cursor"] = cursor
                    report["failures_by_key"] = dict(reasons)
                    report["failure_samples"] = samples
                    report["hosts_paused"] = sorted(pacer.paused)
                    await _write_receipt(pool, actor, run_id, "RUNNING", report)
                    if newest_first:
                        break  # the import's share is one batch
                status = ("COMPLETE" if report["drained"] and not report["stopped"] and not pacer.paused
                          else "INCOMPLETE")
            except asyncio.CancelledError:
                report["stopped"] = "INTERRUPTED"
                raise
            except Exception as exc:
                report["stopped"] = "ERROR"
                report["error_type"] = type(exc).__name__
                status = "FAILED"
                log.error("REFERENCE_FINGERPRINT_INDEX_FAILED type=%s", type(exc).__name__)
            finally:
                report["failures_by_key"] = dict(reasons)
                report["failure_samples"] = samples
                report["hosts_paused"] = sorted(pacer.paused)
                report["elapsed_seconds"] = round(clock() - started, 1)
                try:
                    await asyncio.shield(_write_receipt(pool, actor, run_id, status, report))
                except Exception:
                    log.error("REFERENCE_FINGERPRINT_INDEX_RECEIPT_FAILED run=%s", run_id)
            report["executed"] = True
            report["run_id"] = str(run_id)
            report["status"] = status
            return report
        finally:
            await lock_connection.execute("select pg_advisory_unlock(hashtextextended($1,0))", LOCK_NAME)


def _failures_table(report: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    rows = []
    for key, count in sorted(_merge_reasons(report).items()):
        system_code, language, reason = (key.split("|", 2) + ["", "", ""])[:3]
        rows.append({"system_code": system_code, "language": language, "reason": reason, "count": count})
    return rows


async def index_status(connection) -> dict[str, Any]:
    """Coverage per game and language, failures by reason, table size, last runs."""
    trusted = sorted(TRUSTED_REFERENCE_HOSTS)
    coverage = [dict(row) for row in await connection.fetch(COVERAGE_SQL, FINGERPRINT_VERSION, trusted)]
    size = await connection.fetchrow(TABLE_SIZE_SQL)
    runs = {}
    for trigger in ("FOUNDER", "IMPORT"):
        row = await connection.fetchrow(LATEST_RUN_SQL, SOURCE, trigger)
        if row:
            report = row["report"]
            if isinstance(report, str):
                report = json.loads(report)
            runs[trigger.lower()] = {
                "id": str(row["id"]), "status": row["status"], "started_at": row["started_at"],
                "finished_at": row["finished_at"], "indexed_total": int(report.get("indexed_total", 0)),
                "drained": bool(report.get("drained")), "stopped": report.get("stopped"),
                "cursor": report.get("cursor"), "hosts_paused": report.get("hosts_paused") or [],
                "failures": _failures_table(report), "failure_samples": (report.get("failure_samples") or [])[:20],
            }
    totals = {key: sum(int(row[key]) for row in coverage)
              for key in ("with_picture", "trusted_host", "indexed_current", "stale", "missing")}
    totals["coverage_of_trusted"] = (round(totals["indexed_current"] / totals["trusted_host"], 4)
                                     if totals["trusted_host"] else None)
    return {
        "fingerprint_version": FINGERPRINT_VERSION,
        "totals": totals,
        "coverage": coverage,
        "untrusted_hosts_note": "Rows on a host outside the scan's trusted list are counted in "
                                "with_picture but never fetched (reason UNTRUSTED_HOST).",
        "table": {"bytes": int(size["bytes"] or 0), "rows": int(size["rows"] or 0),
                  "limit_bytes": TABLE_SIZE_LIMIT_BYTES},
        "runs": runs,
    }


async def index_after_reference_sync(pool, actor: UUID, system_code: str, *,
                                     fetch: Fetcher = fingerprint_picture) -> dict[str, Any]:
    """The catalogue import's hook: one small batch of the newest unindexed cards of a game.

    Never raises into the import, and does nothing while a founder run holds the lock.
    """
    try:
        return await run_index(pool, actor, resume=False, max_rows=IMPORT_HOOK_MAX_ROWS,
                               time_budget_seconds=IMPORT_HOOK_TIME_BUDGET_SECONDS,
                               system_code=system_code, trigger="IMPORT", newest_first=True, fetch=fetch)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("REFERENCE_FINGERPRINT_IMPORT_HOOK_FAILED system=%s type=%s", system_code, type(exc).__name__)
        return {"executed": False, "reason": type(exc).__name__}


async def daily_index_due(connection, slot) -> bool:
    """True unless today's daily drain (since ``slot``) has already reached the end of the library."""
    latest = await connection.fetchrow(LATEST_RUN_SQL, SOURCE, DAILY_TRIGGER)
    if latest is None:
        return True
    report = latest["report"]
    if isinstance(report, str):
        report = json.loads(report)
    started = latest["started_at"]
    return not (started is not None and started >= slot and bool((report or {}).get("drained")))


async def run_daily_index(pool, actor: UUID, *, slot, fetch: Fetcher = fingerprint_picture,
                          time_budget_seconds: float = DAILY_PASS_TIME_BUDGET_SECONDS,
                          pacer: HostPacer | None = None, clock=time.monotonic) -> dict[str, Any]:
    """One bounded step of the daily drain over every game. Never raises into the catalogue pass."""
    try:
        async with user_connection(pool, actor, str(uuid4())) as connection:
            if not await daily_index_due(connection, slot):
                return {"executed": False, "reason": "DRAINED_TODAY"}
        return await run_index(pool, actor, resume=True, max_rows=MAX_ROWS_LIMIT,
                               time_budget_seconds=time_budget_seconds, trigger=DAILY_TRIGGER, fetch=fetch,
                               pacer=pacer, clock=clock)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("REFERENCE_FINGERPRINT_DAILY_FAILED type=%s", type(exc).__name__)
        return {"executed": False, "reason": type(exc).__name__}
