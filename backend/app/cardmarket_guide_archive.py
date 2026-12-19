"""Keep each day's Cardmarket price guide, so our own price history grows from today.

Measured 19 Dec 2026: the daily Cardmarket files are downloaded, read and thrown away. The
database keeps only the latest value per card, so we hold almost no price history (one day of
guides for Magic, Yu-Gi-Oh! and Lorcana; five dates for the card library). A pricing engine
that follows the market needs the series.

Once a day, for every game we carry, this downloads the official price-guide file (trend,
average, low and the 1, 7 and 30-day averages, with foil columns, for every Cardmarket product),
checks it, and stores it compressed in our private storage under the file's own date:

    <prefix>/price-archive/cardmarket-price-guide/<game>/<YYYY-MM-DD>.json.gz

Measured on the files of 19 Dec 2026: 336,276 products across six games, 5.2 MB a day
compressed (about 1.9 GB a year), no database rows.
A day already kept is never overwritten. Nothing is read from these files for display: they are
raw history for backtests and for a later version of the estimate engine.

Source terms: Cardmarket's public download statement of 15 July 2025 allows importing its
downloadable catalogue and price parameters into applications
(https://insight.cardmarket.com/en/Articles/scryfall-x-cardmarket; recorded in
docs/CARDMARKET_PUBLIC_BULK_READONLY_AUDIT_20261114.md). No signed-in or restricted API is used.

Behind ``TCG_CARDMARKET_GUIDE_ARCHIVE_ENABLED`` (default off). No database write at all: the
day's state is whether the object exists.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger(__name__)

SETTING = "TCG_CARDMARKET_GUIDE_ARCHIVE_ENABLED"
SOURCE = "cardmarket-price-guide"
BASE = "https://downloads.s3.cardmarket.com/productCatalog/"
# Cardmarket game numbers of the lines we carry.
GAMES = {1: "Magic", 3: "Yu-Gi-Oh!", 6: "Pokemon", 13: "Dragon Ball Super", 18: "One Piece", 19: "Lorcana"}
MAX_FILE_AGE = timedelta(days=3)
MAX_BYTES = 96_000_000
MIN_ROWS, MAX_ROWS = 100, 400_000
_last_attempt: dict[str, datetime] = {}


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def _price(value) -> float | None:
    """A non-negative finite price, or None. A file with any other kind of value is refused."""
    if value is None:
        return None
    if type(value) not in (int, float) or value != value or not 0 <= value < 10_000_000:
        raise ValueError("Invalid price in guide")
    return value


def compact(body: bytes, *, game_id: int, now: datetime) -> tuple[str, bytes, int]:
    """Check one downloaded guide and return (its date, the compressed file to keep, rows)."""
    payload = json.loads(body)
    created = datetime.strptime(str(payload["createdAt"]), "%Y-%m-%dT%H:%M:%S%z")
    if not now - MAX_FILE_AGE <= created <= now + timedelta(hours=1):
        raise ValueError("Guide file is not current")
    rows = payload["priceGuides"]
    if not isinstance(rows, list) or not MIN_ROWS <= len(rows) <= MAX_ROWS:
        raise ValueError("Guide file has an implausible number of rows")
    columns = sorted({key for row in rows if isinstance(row, dict) for key in row} - {"idProduct"})
    seen, kept = set(), []
    for row in rows:
        product = row.get("idProduct") if isinstance(row, dict) else None
        if type(product) is not int or product <= 0 or product in seen:
            raise ValueError("Invalid or duplicate product in guide")
        seen.add(product)
        kept.append([product, *(row.get(c) if c == "idCategory" else _price(row.get(c)) for c in columns)])
    kept.sort(key=lambda item: item[0])
    out = json.dumps({"source": "CARDMARKET_PRICE_GUIDE", "game_id": game_id, "currency": "EUR",
                      "created_at": created.isoformat(), "columns": ["idProduct", *columns], "rows": kept},
                     separators=(",", ":")).encode()
    return created.date().isoformat(), gzip.compress(out, 6, mtime=0), len(kept)


async def _download(client, game_id: int) -> bytes:
    async with client.stream("GET", f"{BASE}priceGuide/price_guide_{game_id}.json") as response:
        response.raise_for_status()
        body = bytearray()
        async for part in response.aiter_bytes():
            body.extend(part)
            if len(body) > MAX_BYTES:
                raise ValueError("Guide file exceeds limit")
    return bytes(body)


async def archive(storage, *, now: datetime | None = None, http_client=None) -> dict:
    """Keep today's file of every game. One game failing never stops the others."""
    now = now or datetime.now(timezone.utc)
    report = {"games": {}, "written": 0, "already_kept": 0, "failed": 0}
    if storage is None:
        return dict(report, status="STORAGE_NOT_CONFIGURED")
    client = http_client or httpx.AsyncClient(timeout=120, follow_redirects=False)
    try:
        for game_id, name in GAMES.items():
            entry = report["games"][name] = {}
            try:
                day, payload, rows = await asyncio.to_thread(
                    compact, await _download(client, game_id), game_id=game_id, now=now)
                stored = await asyncio.to_thread(storage.put_price_archive, SOURCE, game_id, day, payload)
                entry.update(day=day, rows=rows, bytes=len(payload), written=bool(stored["written"]))
                report["written" if stored["written"] else "already_kept"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                entry["failed"] = type(exc).__name__
                report["failed"] += 1
                log.error("CARDMARKET_GUIDE_ARCHIVE_FAILED game=%s type=%s", game_id, type(exc).__name__)
    finally:
        if http_client is None:
            await client.aclose()
    report["status"] = "COMPLETE" if not report["failed"] else "PARTIAL" if report["written"] + report["already_kept"] else "FAILED"
    return report


async def scheduled_pass(*, now: datetime | None = None, storage=None, http_client=None):
    """From the catalogue pass: at most one try every six hours. Off unless enabled; never raises."""
    if not enabled():
        return None
    now = now or datetime.now(timezone.utc)
    last = _last_attempt.get("at")
    if last is not None and now - last < timedelta(hours=6):
        return None
    _last_attempt["at"] = now
    try:
        if storage is None:
            from .object_storage import configured_object_storage
            storage = configured_object_storage()
        report = await archive(storage, now=now, http_client=http_client)
        log.warning("CARDMARKET_GUIDE_ARCHIVE status=%s written=%s already_kept=%s failed=%s",
                    report["status"], report["written"], report["already_kept"], report["failed"])
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("CARDMARKET_GUIDE_ARCHIVE_PASS_FAILED type=%s", type(exc).__name__)
        return None
