"""Small, bounded browse thumbnails; recognition and detail retain originals."""
from __future__ import annotations

import asyncio
import io
import hashlib
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit

from PIL import Image

from .recognition_images import (ReferenceFetchFailure, ReferenceImagePayload, note_reference_fetch_failure,
                                 reference_fetch_failure, reference_image_bytes)

logger = logging.getLogger(__name__)

MAX_BYTES = 32_000_000
MAX_ENTRIES = 1024
TTL = 6 * 60 * 60
_cache: OrderedDict[str, tuple[float, ReferenceImagePayload]] = OrderedDict()
_inflight: dict[str, asyncio.Task] = {}


def reference_version(source_url: str) -> str:
    """Stable public-reference version; changes when the verified source changes."""
    if not isinstance(source_url, str) or not source_url:
        return ''
    return hashlib.sha256(source_url.encode('utf-8')).hexdigest()[:12]


def thumbnail(payload):
    with Image.open(io.BytesIO(payload.data)) as source:
        source.thumbnail((384, 540), Image.Resampling.LANCZOS)
        image = source.convert('RGBA' if 'A' in source.getbands() else 'RGB')
        output = io.BytesIO()
        image.save(output, format='WEBP', quality=78, method=3)
    return ReferenceImagePayload('image/webp', output.getvalue())


async def reference_thumbnail(url):
    cached = _cache.get(url)
    if cached and cached[0] > time.monotonic():
        _cache.move_to_end(url)
        return cached[1]

    async def fetch():
        try:
            original = await reference_image_bytes(url)
            if original is None:
                return None
            try:
                payload = await asyncio.to_thread(thumbnail, original)
            except (OSError, ValueError, Image.DecompressionBombError):
                # An upstream file Pillow cannot resize is "no usable picture", never a 500.
                note_reference_fetch_failure(url, ReferenceFetchFailure("INVALID", 200))
                return None
            _cache[url] = (time.monotonic() + TTL, payload)
            _cache.move_to_end(url)
            total = sum(len(row[1].data) for row in _cache.values())
            while len(_cache) > MAX_ENTRIES or total > MAX_BYTES:
                _, removed = _cache.popitem(last=False)
                total -= len(removed[1].data)
            return payload
        finally:
            _inflight.pop(url, None)

    task = _inflight.get(url)
    if task is None:
        if len(_inflight) >= 64:
            return None
        task = asyncio.create_task(fetch())
        _inflight[url] = task
    return await asyncio.shield(task)


async def close_artwork_tasks():
    tasks = list(_inflight.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _inflight.clear()


# 20 Dec 2026: the browse picture route (catalogue_browser.reference_image and the owner
# collection's reference picture). On 19 Dec seven tiles answered 502 because TCGdex has no
# file at all for three 30th Celebration Mew printings (B, G, R: high and low both 404), and
# every view fetched the provider again. Now: a picture the provider does not have (404/410,
# or an unusable file) answers 404 so the tile keeps its placeholder; a passing fault (5xx,
# connection error) is retried once, then answers 502 with Retry-After; a refusal (403) or
# rate limit (429) is never retried at once. Every failure is remembered briefly so a burst
# of tiles does not reach the provider again. Never a substitute picture (CLAUDE.md 9-10).
MISSING_TTL = 30 * 60
REFUSED_TTL = 5 * 60
TRANSIENT_TTL = 30
RATE_LIMIT_MAX_TTL = 5 * 60
RETRY_DELAY = 0.25
UNAVAILABLE_MAX_ENTRIES = 1024
PERMANENT_KINDS = frozenset({"MISSING", "INVALID"})
RETRYABLE_KINDS = frozenset({"UPSTREAM_ERROR", "TRANSPORT"})
_unavailable: OrderedDict[tuple[str, str], tuple[float, "BrowseImageFailure"]] = OrderedDict()


@dataclass(frozen=True, slots=True)
class BrowseImageFailure:
    kind: str
    status: int | None
    retry_after: int
    fresh: bool  # this request reached the provider (log it); False = remembered failure

    @property
    def missing(self) -> bool:
        return self.kind in PERMANENT_KINDS


def _ttl(failure: ReferenceFetchFailure) -> int:
    if failure.kind in PERMANENT_KINDS:
        return MISSING_TTL
    if failure.kind == "REFUSED":
        return REFUSED_TTL
    if failure.kind == "RATE_LIMITED":
        value = (failure.retry_after or "").strip()
        return min(RATE_LIMIT_MAX_TTL, max(TRANSIENT_TTL, int(value))) if value.isdigit() else 60
    return TRANSIENT_TTL


def _remember(key: tuple[str, str], failure: ReferenceFetchFailure) -> BrowseImageFailure:
    ttl = _ttl(failure)
    result = BrowseImageFailure(failure.kind, failure.status, ttl, True)
    _unavailable[key] = (time.monotonic() + ttl, result)
    _unavailable.move_to_end(key)
    while len(_unavailable) > UNAVAILABLE_MAX_ENTRIES:
        _unavailable.popitem(last=False)
    return result


def reference_host(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except (TypeError, ValueError):
        return ""


async def browse_reference_image(url: str, *, size: str = "grid", thumbnail_fetch=None, original_fetch=None
                                 ) -> tuple[ReferenceImagePayload | None, BrowseImageFailure | None]:
    """One browse picture: the bytes, or why there is none. Never raises for provider faults.

    The route modules pass their own imported fetchers so existing test doubles still apply."""
    key = (url, "grid" if size == "grid" else "detail")
    remembered = _unavailable.get(key)
    if remembered is not None:
        expires, failure = remembered
        if expires > time.monotonic():
            left = max(1, int(expires - time.monotonic()))
            return None, BrowseImageFailure(failure.kind, failure.status, left, False)
        _unavailable.pop(key, None)
    fetch = ((thumbnail_fetch or reference_thumbnail) if key[1] == "grid"
             else (original_fetch or reference_image_bytes))
    for attempt in range(2):
        payload = await fetch(url)
        if payload is not None:
            return payload, None
        failure = reference_fetch_failure(url)
        if failure is None:
            # Too many cold fetches already in flight: nothing reached the provider.
            return None, BrowseImageFailure("BUSY", None, 2, False)
        if attempt == 0 and failure.kind in RETRYABLE_KINDS:
            await asyncio.sleep(RETRY_DELAY)
            continue
        return None, _remember(key, failure)
    return None, None  # pragma: no cover - the loop always returns


def clear_browse_failures() -> None:
    _unavailable.clear()
