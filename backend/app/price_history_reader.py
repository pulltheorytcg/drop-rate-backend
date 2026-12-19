"""Read our own price archives back into compact daily points, so the estimate engine can see trends.

19 Dec 2026. Two kinds of archive file exist in private storage, and until now nothing read either:

1. Reference market history (``reference_history_archive.py``, since 26 Oct 2026; 240 files, about
   1,260,300 rows on 19 Dec). One gzip NDJSON file per archive run, content addressed:
   ``<prefix>/reference-history/<sha256>.ndjson.gz`` plus ``<sha256>.manifest.json``. Each line is
   one ``tcg.reference_market_history`` row as ``row_to_json`` (12 fields: id, reference_kind,
   provider, system_code, language, provider_id, quotes, quote_digest, market_value_minor,
   market_value_high_minor, pricing_updated_at, recorded_at), ordered by id. A row is written each
   time a printing's evidence changes. The manifest (schema
   ``drop-rate-reference-history-postgres-json-gzip-v2``) records row count, raw bytes, the SHA-256
   of the NDJSON, the root of per-line SHA-256s and the gzip SHA-256; the database receipt
   (``tcg.reference_history_r2_archives``) records both objects' SHA-256 and the row count and root.
2. Cardmarket price guides (``cardmarket_guide_archive.py``, from 19 Dec 2026, switch off):
   ``<prefix>/price-archive/cardmarket-price-guide/<game id>/<YYYY-MM-DD>.json.gz``, one gzip JSON
   object ``{"source":"CARDMARKET_PRICE_GUIDE","game_id","currency":"EUR","created_at","columns",
   "rows"}`` with ``columns[0] == "idProduct"`` and one array per product. The SHA-256 of the gzip
   bytes is recorded as object metadata at upload; there is no database row.

Every file is checked against its recorded hash before use. A history file must also match its
manifest and receipt line by line (count, NDJSON SHA-256, content root, row schema). A damaged,
truncated, wrong-version or unverifiable file is refused and counted, and nothing from it is kept:
the points of one file are written in one transaction together with the file's DONE record.

Each file is reduced to points ``(source, line, item key, field, currency, day, value in minor
units)``; one point per series per UTC day, the day's latest observation. History rows give a
``REFERENCE_MARKET_VALUE/market_value`` point in GBP (the accepted library value the engine uses)
and one point per priced quote in the quote's own currency (``source_field|finish``). Guide files
give ``trend`` and foil ``trend`` points in EUR, only for games listed in
``TCG_PRICE_HISTORY_GUIDE_GAMES`` (default none: all six games would add ~400,000 points a day).

Bounded: files are streamed from a local temporary copy, never held in memory whole; at most
``MAX_FILES_PER_PASS`` files and ``PASS_SECONDS`` per pass; ``tcg.price_history_files`` remembers
which files are done, so the next pass resumes. Switch ``TCG_PRICE_HISTORY_READER_ENABLED``
(default off). Read only towards storage; writes only the three ``tcg.price_history_*`` tables and
its ``PRICE_HISTORY_BACKFILL`` receipt. Nothing here is shown on any screen.

Trend functions at the bottom are pure and used by ``drop_rate_estimates.py`` behind
``TCG_DROP_RATE_ESTIMATES_TREND_ENABLED``.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median
from typing import Any, Callable, Hashable, Iterable, Iterator, Mapping, NamedTuple, Sequence
from uuid import UUID, uuid4

from . import reference_history_archive as rha
from .object_storage import ObjectStorageError, sha256_file

log = logging.getLogger(__name__)

SETTING = "TCG_PRICE_HISTORY_READER_ENABLED"
GUIDE_GAMES_SETTING = "TCG_PRICE_HISTORY_GUIDE_GAMES"
JOB = "PRICE_HISTORY_BACKFILL"
READER_VERSION = 1
LOCK = 847220131

HISTORY_KIND, GUIDE_KIND = "REFERENCE_HISTORY", "CARDMARKET_GUIDE"
HISTORY_SOURCE = "REFERENCE_MARKET_VALUE"
GUIDE_SOURCE = "CARDMARKET_PRICE_GUIDE"
GUIDE_ARCHIVE_SOURCE = "cardmarket-price-guide"        # object_storage price archive name
GUIDE_FORMAT_SOURCE = "CARDMARKET_PRICE_GUIDE"         # "source" inside the file
GUIDE_FIELDS = ("trend", "trend-foil", "trend-holo")
GUIDE_GAMES_ALLOWED = frozenset({1, 3, 6, 13, 18, 19})
CURRENCIES = frozenset({"GBP", "EUR", "USD", "JPY"})

MAX_FILES_PER_PASS = 8
PASS_SECONDS = 300.0
MAX_ATTEMPTS = 3
WRITE_BATCH = 5000
MAX_POINTS_PER_FILE = 1_000_000
MAX_HISTORY_ROWS = 100_000                 # the writer's own limits
MAX_HISTORY_RAW_BYTES = 128_000_000
MAX_GUIDE_BYTES = 32_000_000
MAX_GUIDE_HEADER = 65_536
MAX_GUIDE_ROW = 4096
MAX_VALUE_MINOR = 10_000_000_000
EARLIEST_DAY = date(2020, 1, 1)
RETRY_AFTER = timedelta(hours=1)

_SOURCE = re.compile(r"[A-Z0-9_]{1,40}")
_ON = {"1", "true", "yes", "on"}
_last_attempt: dict[str, datetime] = {}


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in _ON


def guide_games() -> tuple[int, ...]:
    """Cardmarket game numbers whose kept guides are read. Unknown entries are ignored."""
    games = []
    for part in os.getenv(GUIDE_GAMES_SETTING, "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) in GUIDE_GAMES_ALLOWED and int(part) not in games:
            games.append(int(part))
    return tuple(games)


class FileRejected(Exception):
    """A file that must not be used. ``reason`` is a short code stored with the file."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Point(NamedTuple):
    source: str
    line: str
    item_key: str
    field: str
    currency: str
    observed_at: datetime
    value_minor: int

    @property
    def day(self) -> date:
        return self.observed_at.astimezone(timezone.utc).date()

    @property
    def series(self) -> tuple[str, str, str, str, str]:
        return (self.source, self.line, self.item_key, self.field, self.currency)


@dataclass
class Tally:
    rows: int = 0
    points: int = 0
    invalid_points: int = 0
    unpriced_quotes: int = 0
    reasons: dict = field(default_factory=dict)

    def invalid(self, reason: str) -> None:
        self.invalid_points += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1


def library_key(kind: str, provider: str, language: str, provider_id: str) -> str | None:
    """The item key of one library printing's series. None if a part could make it ambiguous."""
    parts = (kind, provider, language, provider_id)
    if not all(isinstance(p, str) and p and "|" not in p for p in parts):
        return None
    return "|".join(parts)


def _stamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        return None
    stamp = stamp.astimezone(timezone.utc)
    return stamp if stamp.date() >= EARLIEST_DAY else None


def _minor(value: Any) -> int | None:
    return value if type(value) is int and 0 < value < MAX_VALUE_MINOR else None


# --- Reference market history archive -------------------------------------------------------------

def verify_history_file(path: Path, manifest_bytes: bytes, receipt: Mapping[str, Any]) -> dict:
    """Check a downloaded history file against its manifest and database receipt; raise FileRejected.

    Same checks as ``reference_history_archive.verify_restore`` without a database: format, gzip
    SHA-256 and length, every line's schema and order, row count, raw bytes, NDJSON SHA-256 and the
    content root. Streams the file; nothing is kept.
    """
    try:
        manifest = json.loads(manifest_bytes)
    except (ValueError, UnicodeError):
        raise FileRejected("MANIFEST_UNREADABLE") from None
    if not isinstance(manifest, dict) or manifest.get("schema") != rha.FORMAT:
        raise FileRejected("WRONG_VERSION")
    try:
        expected = (manifest["gzip_sha256"], manifest["gzip_bytes"], manifest["row_count"],
                    manifest["raw_bytes"], manifest["ndjson_sha256"], manifest["content_root_sha256"])
    except KeyError:
        raise FileRejected("MANIFEST_INCOMPLETE") from None
    if (manifest["gzip_sha256"] != receipt.get("archive_file_sha256")
            or manifest["row_count"] != receipt.get("row_count")
            or manifest["content_root_sha256"] != receipt.get("content_root_sha256")):
        raise FileRejected("MANIFEST_DIFFERS_FROM_RECEIPT")
    if sha256_file(path) != (expected[0], expected[1]):
        raise FileRejected("HASH_MISMATCH")
    root, raw_digest = hashlib.sha256(), hashlib.sha256()
    count = raw_size = 0
    previous = None
    try:
        with gzip.open(path, "rb") as stream:
            while True:
                raw = stream.readline(rha.MAX_LINE_BYTES + 1)
                if not raw:
                    break
                if len(raw) > rha.MAX_LINE_BYTES or not raw.endswith(b"\n"):
                    raise FileRejected("TRUNCATED_LINE")
                line = raw[:-1]
                try:
                    row = rha.validate_row(line)
                except ObjectStorageError:
                    raise FileRejected("ROW_SCHEMA") from None
                if previous is not None and row["id"] <= previous:
                    raise FileRejected("ROW_ORDER")
                previous = row["id"]
                count += 1
                raw_size += len(raw)
                if count > MAX_HISTORY_ROWS or raw_size > MAX_HISTORY_RAW_BYTES:
                    raise FileRejected("OVER_LIMIT")
                root.update(hashlib.sha256(line).hexdigest().encode("ascii"))
                raw_digest.update(raw)
    except (OSError, EOFError, zlib.error):
        raise FileRejected("DAMAGED") from None
    if (count, raw_size, raw_digest.hexdigest(), root.hexdigest()) != (expected[2], expected[3], expected[4], expected[5]):
        raise FileRejected("CONTENT_MISMATCH")
    return manifest


def history_row_points(row: Mapping[str, Any], tally: Tally) -> list[Point]:
    """Points of one validated history row. A malformed quote is skipped and counted, never guessed."""
    key = library_key(row.get("reference_kind"), row.get("provider"), row.get("language"), row.get("provider_id"))
    line = row.get("system_code")
    if key is None or not isinstance(line, str) or not 0 < len(line) <= 60:
        tally.invalid("IDENTITY")
        return []
    recorded = _stamp(row.get("recorded_at"))
    valued_at = _stamp(row.get("pricing_updated_at")) or recorded
    if valued_at is None or (recorded and valued_at > recorded + timedelta(days=1)):
        tally.invalid("TIMESTAMP")
        return []
    points = []
    if row.get("market_value_minor") is not None:
        value = _minor(row.get("market_value_minor"))
        if value:
            points.append(Point(HISTORY_SOURCE, line, key, "market_value", "GBP", valued_at, value))
        else:
            tally.invalid("MARKET_VALUE")
    for quote in row.get("quotes") or []:
        if not isinstance(quote, dict):
            tally.invalid("QUOTE_SHAPE")
            continue
        if quote.get("original_minor") is None:
            tally.unpriced_quotes += 1
            continue
        source, value, currency = quote.get("source"), _minor(quote.get("original_minor")), quote.get("original_currency")
        source_field, finish = quote.get("source_field"), quote.get("finish")
        name = (f"{source_field}|{finish}" if isinstance(finish, str) and finish else source_field)
        observed = _stamp(quote.get("observed_at")) if quote.get("observed_at") is not None else valued_at
        if (not isinstance(source, str) or not _SOURCE.fullmatch(source) or source == HISTORY_SOURCE
                or not value or currency not in CURRENCIES
                or not isinstance(source_field, str) or not source_field or not isinstance(name, str)
                or not 0 < len(name) <= 80 or observed is None
                or (recorded and observed > recorded + timedelta(days=1))):
            tally.invalid("QUOTE")
            continue
        points.append(Point(source, line, key, name, currency, observed, value))
    return points


def history_points(path: Path, tally: Tally) -> Iterator[Point]:
    """Points of a history file that ``verify_history_file`` has accepted, streamed."""
    try:
        with gzip.open(path, "rb") as stream:
            for raw in stream:
                row = rha.validate_row(raw[:-1])
                tally.rows += 1
                yield from history_row_points(row, tally)
    except (OSError, EOFError, zlib.error, ObjectStorageError):
        raise FileRejected("DAMAGED") from None


# --- Cardmarket price-guide archive ---------------------------------------------------------------

def _guide_rows(stream) -> Iterator[list]:
    """The row arrays of a guide file written by ``cardmarket_guide_archive.compact``, streamed.

    That writer uses compact separators and the rows hold numbers and nulls only, so each row is a
    flat ``[...]``. Anything else (a nested value, a missing end) refuses the whole file.
    """
    buffer = ""
    done = False
    while True:
        while not done and "]" not in buffer:
            chunk = stream.read(65_536)
            if not chunk:
                done = True
                break
            buffer += chunk
            if len(buffer) > MAX_GUIDE_ROW + 65_536 and "]" not in buffer:
                raise FileRejected("DAMAGED")
        buffer = buffer.lstrip(",")
        if buffer.startswith("]"):
            rest = buffer[1:] + stream.read(16)
            if rest != "}":
                raise FileRejected("TRUNCATED")
            return
        if not buffer.startswith("[") or "]" not in buffer:
            raise FileRejected("TRUNCATED" if done else "DAMAGED")
        end = buffer.index("]")
        text, buffer = buffer[:end + 1], buffer[end + 1:]
        if len(text) > MAX_GUIDE_ROW or "[" in text[1:] or not buffer[:1] in (",", "]", ""):
            raise FileRejected("DAMAGED")
        try:
            yield json.loads(text)
        except ValueError:
            raise FileRejected("DAMAGED") from None


def _guide_minor(value: Any) -> int | None:
    """EUR to cents, exactly (Decimal of the JSON text value), or None when blank or zero."""
    if value is None:
        return None
    if type(value) not in (int, float) or value != value or not 0 <= value < 10_000_000:
        raise ValueError("price")
    try:
        cents = int((Decimal(repr(value)) * 100).quantize(Decimal(1)))
    except InvalidOperation:
        raise ValueError("price") from None
    return cents or None


def guide_points(path: Path, *, game_id: int, day: str, tally: Tally) -> Iterator[Point]:
    """Points of one kept guide file (already checked against its SHA-256), streamed."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            header = ""
            while '"rows":[' not in header:
                chunk = stream.read(4096)
                if not chunk or len(header) > MAX_GUIDE_HEADER:
                    raise FileRejected("WRONG_VERSION")
                header += chunk
            head, rest = header.split('"rows":[', 1)
            try:
                meta = json.loads(head + '"rows":[]}')
            except ValueError:
                raise FileRejected("WRONG_VERSION") from None
            columns = meta.get("columns")
            created = _stamp(meta.get("created_at"))
            if (meta.get("source") != GUIDE_FORMAT_SOURCE or meta.get("currency") != "EUR"
                    or meta.get("game_id") != game_id or not isinstance(columns, list)
                    or not columns or columns[0] != "idProduct"
                    or not all(isinstance(c, str) for c in columns) or len(set(columns)) != len(columns)):
                raise FileRejected("WRONG_VERSION")
            if created is None or datetime.fromisoformat(meta["created_at"]).date().isoformat() != day:
                raise FileRejected("DATE_MISMATCH")
            wanted = [(columns.index(f), f) for f in GUIDE_FIELDS if f in columns]
            line = f"cardmarket:{game_id}"

            class _Joined:
                def __init__(self):
                    self.first = rest

                def read(self, size):
                    if self.first:
                        out, self.first = self.first, ""
                        return out
                    return stream.read(size)

            seen = set()
            for row in _guide_rows(_Joined()):
                tally.rows += 1
                product = row[0] if row else None
                if len(row) != len(columns) or type(product) is not int or product <= 0 or product in seen:
                    tally.invalid("GUIDE_ROW")
                    continue
                seen.add(product)
                for index, name in wanted:
                    try:
                        cents = _guide_minor(row[index])
                    except ValueError:
                        tally.invalid("GUIDE_PRICE")
                        continue
                    if cents and cents < MAX_VALUE_MINOR:
                        yield Point(GUIDE_SOURCE, line, str(product), name, "EUR", created, cents)
    except (OSError, EOFError, zlib.error, UnicodeError):
        raise FileRejected("DAMAGED") from None


# --- Writing --------------------------------------------------------------------------------------

TABLES_SQL = """select to_regclass('tcg.price_history_points') is not null
   and to_regclass('tcg.price_history_series') is not null
   and to_regclass('tcg.price_history_files') is not null
   and to_regprocedure('tcg_private.reference_history_r2_archive_files()') is not null"""
RECEIPTS_SQL = "select * from tcg_private.reference_history_r2_archive_files()"
FILES_SQL = "select object_key, status, attempts from tcg.price_history_files"
FILE_START_SQL = """
insert into tcg.price_history_files(kind, object_key, sha256, status, reader_version, read_by)
values ($1, $2, $3, 'DONE', $4, $5)
on conflict (object_key) do update set status = 'DONE', reason = null, sha256 = excluded.sha256,
       reader_version = excluded.reader_version, read_by = excluded.read_by,
       attempts = least(tcg.price_history_files.attempts + 1, 100), read_at = clock_timestamp()
returning id
"""
FILE_DONE_SQL = """update tcg.price_history_files set rows_read = $2, points_read = $3, invalid_points = $4,
       read_at = clock_timestamp() where id = $1"""
FILE_REJECTED_SQL = """
insert into tcg.price_history_files(kind, object_key, sha256, status, reason, reader_version, read_by)
values ($1, $2, $3, 'REJECTED', $4, $5, $6)
on conflict (object_key) do update set status = 'REJECTED', reason = excluded.reason,
       attempts = least(tcg.price_history_files.attempts + 1, 100), read_by = excluded.read_by,
       read_at = clock_timestamp()
 where tcg.price_history_files.status <> 'DONE'
"""
SERIES_SQL = """
insert into tcg.price_history_series(source, line, item_key, field, currency)
select distinct x.source, x.line, x.item_key, x.field, x.currency
  from jsonb_to_recordset($1::jsonb) as x(source text, line text, item_key text, field text, currency text)
on conflict (line, item_key, source, field, currency) do nothing
"""
# One point per series per day. A re-run adds nothing; a later observation of the SAME day (a day
# split across two archive files) replaces an earlier one; an older one never does.
POINTS_SQL = """
insert into tcg.price_history_points(series_id, observed_at, value_minor, day, file_id)
select s.id, x.observed_at, x.value_minor, (x.observed_at at time zone 'UTC')::date, $2::int
  from jsonb_to_recordset($1::jsonb) as x(source text, line text, item_key text, field text,
       currency text, observed_at timestamptz, value_minor bigint)
  join tcg.price_history_series s on (s.line, s.item_key, s.source, s.field, s.currency)
       = (x.line, x.item_key, x.source, x.field, x.currency)
on conflict (series_id, day) do update set observed_at = excluded.observed_at,
       value_minor = excluded.value_minor, file_id = excluded.file_id
 where (excluded.observed_at, excluded.value_minor)
       > (tcg.price_history_points.observed_at, tcg.price_history_points.value_minor)
"""
LATEST_SQL = """select id, started_at, status, report from tcg.catalogue_job_runs
 where job = $1 order by started_at desc limit 1"""
RECEIPT_SQL = """insert into tcg.catalogue_job_runs(job, actor_user_id, status, report, finished_at)
values ($1, $2, $3, $4::jsonb, now()) returning id"""


def dedupe(points: Iterable[Point]) -> list[Point]:
    """One point per series per day: the latest observation (then the higher value, for a tie)."""
    best: dict[tuple, Point] = {}
    for point in points:
        key = (*point.series, point.day)
        held = best.get(key)
        if held is None or (point.observed_at, point.value_minor) > (held.observed_at, held.value_minor):
            best[key] = point
    return list(best.values())


def _payload(points: Sequence[Point]) -> str:
    return json.dumps([{"source": p.source, "line": p.line, "item_key": p.item_key, "field": p.field,
                        "currency": p.currency, "observed_at": p.observed_at.isoformat(),
                        "value_minor": p.value_minor} for p in points], separators=(",", ":"))


def _take(iterator: Iterator[Point], size: int) -> list[Point]:
    out = []
    for point in iterator:
        out.append(point)
        if len(out) >= size:
            break
    return out


async def _write_file(pool, actor: UUID, kind: str, object_key: str, sha256: str | None,
                      points: Iterator[Point], tally: Tally) -> int:
    """All points of one file and its DONE record in ONE transaction: all or nothing."""
    from .access_control import require_platform_admin
    from .db import user_connection
    written = 0
    async with user_connection(pool, actor, f"price-history-write:{uuid4()}") as connection:
        await require_platform_admin(connection)
        file_id = await connection.fetchval(FILE_START_SQL, kind, object_key, sha256, READER_VERSION, actor)
        while True:
            batch = await asyncio.to_thread(_take, points, WRITE_BATCH)
            if not batch:
                break
            written += len(batch)
            if written > MAX_POINTS_PER_FILE:
                raise FileRejected("OVER_LIMIT")
            batch = dedupe(batch)
            body = _payload(batch)
            await connection.execute(SERIES_SQL, body)
            await connection.execute(POINTS_SQL, body, file_id)
        tally.points = written
        await connection.execute(FILE_DONE_SQL, file_id, tally.rows, written, tally.invalid_points)
    return written


async def _reject(pool, actor: UUID, kind: str, object_key: str, sha256: str | None, reason: str) -> None:
    from .access_control import require_platform_admin
    from .db import user_connection
    async with user_connection(pool, actor, f"price-history-reject:{uuid4()}") as connection:
        await require_platform_admin(connection)
        await connection.execute(FILE_REJECTED_SQL, kind, object_key, sha256, reason[:120], READER_VERSION, actor)


class StorageFailed(Exception):
    """Storage could not be read (not a verdict on the file)."""


def _download_history(store, receipt: Mapping[str, Any], directory: Path) -> tuple[Path, bytes]:
    """Manifest then archive, each checked against the SHA-256 in the database receipt."""
    try:
        manifest_path, archive_path = directory / "manifest.json", directory / "archive.ndjson.gz"
        for key, digest, target in ((receipt["manifest_object_key"], receipt["manifest_file_sha256"], manifest_path),
                                    (receipt["archive_object_key"], receipt["archive_file_sha256"], archive_path)):
            size = store.reference_history_object_size(key, digest)
            store.download_verified_file(key, target, expected_sha256=digest, expected_size=size)
    except ObjectStorageError as exc:
        if "SHA-256" in str(exc) or "length differs" in str(exc) or "identity" in str(exc):
            raise FileRejected("HASH_MISMATCH") from None
        raise StorageFailed(type(exc).__name__) from None
    except FileRejected:
        raise
    except Exception as exc:
        raise StorageFailed(type(exc).__name__) from None
    return archive_path, manifest_path.read_bytes()


def _download_guide(store, game_id: int, day: str, directory: Path) -> tuple[Path, str]:
    target = directory / "guide.json.gz"
    try:
        found = store.download_price_archive(GUIDE_ARCHIVE_SOURCE, game_id, day, target, max_bytes=MAX_GUIDE_BYTES)
    except ObjectStorageError as exc:
        text = str(exc)
        if "SHA-256" in text or "length differs" in text or "over the limit" in text:
            raise FileRejected("HASH_MISMATCH" if "SHA-256" in text else "OVER_LIMIT") from None
        raise StorageFailed(type(exc).__name__) from None
    except Exception as exc:
        raise StorageFailed(type(exc).__name__) from None
    return target, found["sha256"]


def guide_object_key(game_id: int, day: str) -> str:
    """The name a kept guide is recorded under in tcg.price_history_files (storage prefix left out)."""
    return f"{GUIDE_ARCHIVE_SOURCE}/{game_id}/{day}"


def pending_work(receipts: Sequence[Mapping], guides: Mapping[int, Sequence[str]],
                 files: Mapping[str, tuple[str, int]]) -> list[tuple[str, Any]]:
    """Files still to read, oldest first: not DONE, and refused fewer than MAX_ATTEMPTS times."""
    def open_(key):
        state = files.get(key)
        return state is None or (state[0] != "DONE" and state[1] < MAX_ATTEMPTS)
    work = [(HISTORY_KIND, dict(r)) for r in receipts if open_(r["archive_object_key"])]
    for game_id in sorted(guides):
        work += [(GUIDE_KIND, (game_id, day)) for day in sorted(guides[game_id])
                 if open_(guide_object_key(game_id, day))]
    return work


async def backfill(pool, actor: UUID, store, *, now: datetime | None = None,
                   max_files: int | None = None, seconds: float | None = None,
                   games: Sequence[int] | None = None, clock: Callable[[], float] = time.monotonic,
                   record: bool = True) -> dict:
    """One bounded pass. Never raises for a bad file or a storage failure; reports them."""
    from .access_control import require_platform_admin
    from .db import user_connection
    from .job_database import lock_session
    now = now or datetime.now(timezone.utc)
    max_files = MAX_FILES_PER_PASS if max_files is None else max_files
    started = clock()
    deadline = started + (PASS_SECONDS if seconds is None else seconds)
    games = guide_games() if games is None else tuple(games)
    report: dict[str, Any] = {"reader_version": READER_VERSION, "files_read": 0, "points_written": 0,
                              "rows_read": 0, "invalid_points": 0, "rejected": {}, "storage_failed": 0,
                              "remaining": None, "guide_games": list(games), "stopped": None,
                              "measured_at": now.isoformat()}
    async with user_connection(pool, actor, f"price-history-check:{uuid4()}", readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if not await connection.fetchval(TABLES_SQL):
            log.error("PRICE_HISTORY_MIGRATION_MISSING")
            return {"status": "MIGRATION_MISSING", "report": report}
    if store is None:
        report["stopped"] = "STORAGE_NOT_CONFIGURED"
        return await _finish(pool, actor, "FAILED", report, started, clock, record)
    async with lock_session(pool, timeout=15) as lock:
        if not await lock.fetchval("select pg_try_advisory_lock($1)", LOCK):
            return {"status": "BUSY", "report": report}
        try:
            async with user_connection(pool, actor, f"price-history-list:{uuid4()}", readonly_snapshot=True) as connection:
                await require_platform_admin(connection)
                receipts = [dict(r) for r in await connection.fetch(RECEIPTS_SQL)]
                files = {r["object_key"]: (r["status"], r["attempts"]) for r in await connection.fetch(FILES_SQL)}
            guides: dict[int, list[str]] = {}
            for game_id in games:
                try:
                    guides[game_id] = await asyncio.to_thread(store.list_price_archive_days, GUIDE_ARCHIVE_SOURCE, game_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    report["storage_failed"] += 1
                    log.error("PRICE_HISTORY_GUIDE_LIST_FAILED game=%s type=%s", game_id, type(exc).__name__)
            work = pending_work(receipts, guides, files)
            done = 0
            for kind, item in work:
                if done >= max_files:
                    report["stopped"] = "FILE_LIMIT"
                    break
                if clock() >= deadline:
                    report["stopped"] = "TIME_LIMIT"
                    break
                done += 1
                if kind == HISTORY_KIND:
                    key, sha = item["archive_object_key"], item["archive_file_sha256"]
                else:
                    key, sha = guide_object_key(*item), None
                tally = Tally()
                try:
                    with tempfile.TemporaryDirectory(prefix="drop-rate-price-history-") as directory:
                        if kind == HISTORY_KIND:
                            path, manifest = await asyncio.to_thread(_download_history, store, item, Path(directory))
                            await asyncio.to_thread(verify_history_file, path, manifest, item)
                            points = history_points(path, tally)
                        else:
                            path, sha = await asyncio.to_thread(_download_guide, store, *item, Path(directory))
                            points = guide_points(path, game_id=item[0], day=item[1], tally=tally)
                        written = await _write_file(pool, actor, kind, key, sha, points, tally)
                    report["files_read"] += 1
                    report["points_written"] += written
                    report["rows_read"] += tally.rows
                    report["invalid_points"] += tally.invalid_points
                except FileRejected as exc:
                    report["rejected"][exc.reason] = report["rejected"].get(exc.reason, 0) + 1
                    log.error("PRICE_HISTORY_FILE_REJECTED key=%s reason=%s", key, exc.reason)
                    await _reject(pool, actor, kind, key, sha, exc.reason)
                except StorageFailed as exc:
                    # Storage is down or refusing: count one attempt for this file and stop the pass.
                    report["storage_failed"] += 1
                    log.error("PRICE_HISTORY_STORAGE_FAILED key=%s type=%s", key, exc)
                    await _reject(pool, actor, kind, key, sha, "STORAGE_FAILED")
                    report["stopped"] = "STORAGE_FAILED"
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # The database write failed: that file's transaction rolled back, so none of
                    # its points exist and it is not marked done. Earlier files stay. Stop here.
                    report["write_failed"] = type(exc).__name__
                    log.error("PRICE_HISTORY_WRITE_FAILED key=%s type=%s", key, type(exc).__name__)
                    report["stopped"] = "WRITE_FAILED"
                    break
            report["remaining"] = len(work) - report["files_read"] - sum(report["rejected"].values())
        finally:
            await lock.execute("select pg_advisory_unlock($1)", LOCK)
    failed = report["storage_failed"] or report["rejected"] or report.get("write_failed")
    status = ("COMPLETE" if not failed else "PARTIAL" if report["files_read"] else "FAILED")
    return await _finish(pool, actor, status, report, started, clock, record)


async def _finish(pool, actor, status, report, started, clock, record):
    from .access_control import require_platform_admin
    from .db import user_connection
    report["seconds"] = round(clock() - started, 2)
    run_id = None
    if record:
        async with user_connection(pool, actor, f"price-history-receipt:{uuid4()}") as connection:
            await require_platform_admin(connection)
            run_id = await connection.fetchval(RECEIPT_SQL, JOB, actor, status, json.dumps(report, default=str))
    log.warning("PRICE_HISTORY_BACKFILL status=%s files=%s points=%s rejected=%s remaining=%s",
                status, report["files_read"], report["points_written"], report["rejected"], report["remaining"])
    return {"id": str(run_id) if run_id else None, "status": status, "report": report}


def due(latest, now: datetime) -> bool:
    """Hourly while files remain or a pass failed; once a UTC day when caught up."""
    if latest is None:
        return True
    report = latest["report"]
    if isinstance(report, str):
        report = json.loads(report)
    caught_up = latest["status"] == "COMPLETE" and (report or {}).get("remaining") == 0
    if caught_up:
        return latest["started_at"] < now.replace(hour=0, minute=0, second=0, microsecond=0)
    return latest["started_at"] < now - RETRY_AFTER


async def scheduled_pass(pool, actor: UUID, *, now: datetime | None = None, store=None):
    """From the daily catalogue pass. Off unless enabled; never raises into the pass."""
    if not enabled():
        return None
    from .access_control import require_platform_admin
    from .db import user_connection
    now = now or datetime.now(timezone.utc)
    last = _last_attempt.get("at")
    if last is not None and now - last < timedelta(minutes=55):
        return None
    _last_attempt["at"] = now
    try:
        async with user_connection(pool, actor, f"price-history-due:{uuid4()}", readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            if not await connection.fetchval(TABLES_SQL):
                log.error("PRICE_HISTORY_MIGRATION_MISSING")
                return {"status": "MIGRATION_MISSING"}
            latest = await connection.fetchrow(LATEST_SQL, JOB)
        if not due(latest, now):
            return None
        if store is None:
            from .object_storage import configured_object_storage
            store = configured_object_storage()
        return await backfill(pool, actor, store, now=now)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("PRICE_HISTORY_BACKFILL_PASS_FAILED type=%s", type(exc).__name__)
        return None


# --- Trend functions (pure) -----------------------------------------------------------------------

TREND_TOLERANCE_DAYS = 10       # a series' value "as of" a day is its last point at most 10 days before
TREND_MIN_SAMPLE = 5

SERIES_SQL_READ = """
select s.item_key, p.day, p.value_minor
  from tcg.price_history_points p join tcg.price_history_series s on s.id = p.series_id
 where s.line = $1 and s.source = $2 and s.field = $3 and s.currency = $4 and p.day >= $5
 order by s.item_key, p.day
"""


def series_from_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[tuple[date, int]]]:
    """``{item_key: [(day, value), ...]}`` sorted by day, from (item_key, day, value_minor) rows."""
    out: dict[str, list[tuple[date, int]]] = {}
    for row in rows:
        value = _minor(row.get("value_minor"))
        if isinstance(row.get("item_key"), str) and isinstance(row.get("day"), date) and value:
            out.setdefault(row["item_key"], []).append((row["day"], value))
    for points in out.values():
        points.sort()
    return out


def value_at(series: Sequence[tuple[date, int]], day: date, *, tolerance_days: int = TREND_TOLERANCE_DAYS) -> int | None:
    """The series' value as of ``day``: its last point on or before that day, if recent enough."""
    found = None
    for point_day, value in series:
        if point_day > day:
            break
        found = (point_day, value)
    if found is None or (day - found[0]).days > tolerance_days:
        return None
    return found[1]


def movement(series_by_item: Mapping[Hashable, Sequence[tuple[date, int]]], start: date, end: date, *,
             min_sample: int = TREND_MIN_SAMPLE, tolerance_days: int = TREND_TOLERANCE_DAYS,
             exclude: Hashable | None = None) -> dict | None:
    """Robust movement of a group between two days: the median of (value at end / value at start)
    over the items that have both. None when fewer than ``min_sample`` items qualify or end <= start."""
    if not isinstance(start, date) or not isinstance(end, date) or end <= start:
        return None
    ratios = []
    for item, series in series_by_item.items():
        if item == exclude:
            continue
        first = value_at(series, start, tolerance_days=tolerance_days)
        last = value_at(series, end, tolerance_days=tolerance_days)
        if first and last:
            ratios.append(last / first)
    if len(ratios) < max(1, min_sample):
        return None
    ratios.sort()
    return {"ratio": round(median(ratios), 4), "sample": len(ratios), "start": start.isoformat(),
            "end": end.isoformat(), "p25": round(ratios[len(ratios) // 4], 4),
            "p75": round(ratios[(3 * len(ratios)) // 4], 4)}


async def load_line_series(connection, line: str, since: date, *, source: str = HISTORY_SOURCE,
                           field_name: str = "market_value", currency: str = "GBP") -> dict[str, list[tuple[date, int]]]:
    """One line's series of one source/field since a day. Read only."""
    rows = await connection.fetch(SERIES_SQL_READ, line, source, field_name, currency, since)
    return series_from_rows(dict(r) for r in rows)
