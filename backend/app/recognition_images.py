from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import io
import re
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError


TRUSTED_REFERENCE_HOSTS = {
    "assets.tcgdex.net",
    # Canonical sealed-product artwork is only selected from approved,
    # storefront-licensed media_assets; some of those assets live on Shopify.
    "cdn.shopify.com",
    "onepiece-cardgame.com",
    "www.onepiece-cardgame.com",
    "cards.tcggraph.io",
    "cardtrader.com",
    "www.dbs-cardgame.com",
    "narutocardgame.gg",
    # Football checklist front pictures, only via the catalogue_browser gate (exact path).
    "stock-photos.gletech.com",
    # Scryfall's card-image host, for Magic only (owner decision 28 Nov 2026).
    # No other Scryfall host, and no Yu-Gi-Oh! or Lorcana picture source.
    "cards.scryfall.io",
}

REFERENCE_HASH_CACHE_TTL_SECONDS = 6 * 60 * 60
REFERENCE_HASH_CACHE_MAX_ENTRIES = 2048
REFERENCE_IMAGE_BYTES_CACHE_TTL_SECONDS = 60 * 60
REFERENCE_IMAGE_BYTES_CACHE_MAX_ENTRIES = 48
REFERENCE_IMAGE_BYTES_CACHE_MAX_ITEM_BYTES = 2_000_000
_REFERENCE_HASH_CACHE: OrderedDict[str, tuple[float, tuple[int, ...]]] = OrderedDict()
_REFERENCE_HASH_INFLIGHT: dict[str, asyncio.Task[tuple[int, ...] | None]] = {}
_REFERENCE_IMAGE_BYTES_CACHE: OrderedDict[str, tuple[float, "ReferenceImagePayload"]] = OrderedDict()
_REFERENCE_BYTES_INFLIGHT: dict[tuple, asyncio.Task] = {}
_REFERENCE_FETCHES = asyncio.Semaphore(6)
_REFERENCE_HTTP_CLIENT: httpx.AsyncClient | None = None
# 20 Dec 2026: why the last fetch of a URL failed, so the browse picture route can tell
# "the provider has no such picture" (answer 404, placeholder) from a passing upstream fault
# (answer 502, retry later). A passive record only: it never short-circuits a fetch, so batch
# and mirror jobs behave exactly as before. Kinds: MISSING (404/410), REFUSED (401/403/451),
# RATE_LIMITED (429), UPSTREAM_ERROR (5xx or other status), TIMEOUT, TRANSPORT, INVALID
# (redirect off the allowlist, wrong type, oversize, undecodable or too small).
REFERENCE_FAILURE_MAX_ENTRIES = 512
_REFERENCE_FAILURES: OrderedDict[str, "ReferenceFetchFailure"] = OrderedDict()
_FAILURE_SINK: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "reference_fetch_failure_sink", default=None)


async def close_reference_http_client() -> None:
    global _REFERENCE_HTTP_CLIENT
    tasks = list(_REFERENCE_BYTES_INFLIGHT.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _REFERENCE_BYTES_INFLIGHT.clear()
    if _REFERENCE_HTTP_CLIENT is not None:
        await _REFERENCE_HTTP_CLIENT.aclose()
        _REFERENCE_HTTP_CLIENT = None


def _reference_http_client() -> httpx.AsyncClient:
    global _REFERENCE_HTTP_CLIENT
    if _REFERENCE_HTTP_CLIENT is None or _REFERENCE_HTTP_CLIENT.is_closed:
        _REFERENCE_HTTP_CLIENT = httpx.AsyncClient(
            follow_redirects=False, limits=httpx.Limits(max_connections=8, max_keepalive_connections=8))
    return _REFERENCE_HTTP_CLIENT


def _clear_reference_image_hash_cache() -> None:
    """Test/maintenance hook; production callers should rely on TTL eviction."""
    _REFERENCE_HASH_CACHE.clear()
    _REFERENCE_HASH_INFLIGHT.clear()
    _REFERENCE_IMAGE_BYTES_CACHE.clear()
    _REFERENCE_FAILURES.clear()


@dataclass(frozen=True, slots=True)
class ReferenceFetchFailure:
    kind: str
    status: int | None = None
    retry_after: str | None = None


def note_reference_fetch_failure(url: str, failure: ReferenceFetchFailure) -> None:
    _REFERENCE_FAILURES[url] = failure
    _REFERENCE_FAILURES.move_to_end(url)
    while len(_REFERENCE_FAILURES) > REFERENCE_FAILURE_MAX_ENTRIES:
        _REFERENCE_FAILURES.popitem(last=False)


def reference_fetch_failure(url: str) -> ReferenceFetchFailure | None:
    """Why the latest fetch of this URL failed (peek: every waiter on a shared fetch reads it)."""
    return _REFERENCE_FAILURES.get(url)


def _status_failure(status: int, retry_after: str | None) -> ReferenceFetchFailure:
    if status in {404, 410}:
        return ReferenceFetchFailure("MISSING", status)
    if status in {401, 403, 451}:
        return ReferenceFetchFailure("REFUSED", status)
    if status == 429:
        return ReferenceFetchFailure("RATE_LIMITED", status, retry_after)
    return ReferenceFetchFailure("UPSTREAM_ERROR", status)


class RecognitionImageError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class DecodedRecognitionImage:
    mime_type: str
    data: bytes
    sha256: str
    size_bytes: int
    width: int
    height: int
    hashes: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ReferenceImagePayload:
    content_type: str
    data: bytes


def _dhash(image: Image.Image, *, size: int = 16) -> int:
    grey = image.convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
    pixels = list(grey.getdata())
    value = 0
    for row in range(size):
        start = row * (size + 1)
        for col in range(size):
            value <<= 1
            value |= int(pixels[start + col] > pixels[start + col + 1])
    return value


def _centre_crop(image: Image.Image, fraction: float) -> Image.Image:
    if fraction >= 1.0:
        return image
    width, height = image.size
    crop_width = max(1, round(width * fraction))
    crop_height = max(1, round(height * fraction))
    left = max(0, (width - crop_width) // 2)
    top = max(0, (height - crop_height) // 2)
    return image.crop((left, top, left + crop_width, top + crop_height))


def _fingerprints(image: Image.Image) -> tuple[int, ...]:
    normalized = ImageOps.exif_transpose(image).convert("RGB")
    values: list[int] = []
    for fraction in (1.0, 0.92, 0.84, 0.76):
        crop = _centre_crop(normalized, fraction)
        for angle in (0, 180):
            rotated = crop.rotate(angle, expand=True) if angle else crop
            values.append(_dhash(rotated))
    return tuple(dict.fromkeys(values))


def reference_display_min_dimension(url: str) -> int:
    """CardTrader's exact blueprint thumbnails are 180px; scans remain 200px."""
    try:
        parsed = urlparse(url)
        if (parsed.scheme == 'https'
                and parsed.hostname in {'cardtrader.com', 'www.cardtrader.com'}
                and parsed.port in {None, 443}
                and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and re.fullmatch(
                    r'/uploads/blueprints/image/[0-9]+/preview_[A-Za-z0-9_.()-]+\.(?:png|webp|jpg|jpeg)',
                    parsed.path, flags=re.I)):
            return 180
    except (TypeError, ValueError):
        pass
    return 200


def _open_image(data: bytes, *, min_dimension: int = 200) -> tuple[Image.Image, int, int]:
    if not data:
        raise RecognitionImageError("Recognition image is empty")
    Image.MAX_IMAGE_PIXELS = 40_000_000
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise RecognitionImageError("Recognition image is invalid or unsafe") from exc

    if getattr(image, "is_animated", False):
        raise RecognitionImageError("Animated images are not supported")
    width, height = image.size
    if width < min_dimension or height < min_dimension:
        raise RecognitionImageError("Recognition image resolution is too low")
    if width * height > 40_000_000:
        raise RecognitionImageError("Recognition image dimensions are too large")
    return image, width, height


def decode_image_data_url(value: str, *, max_bytes: int) -> DecodedRecognitionImage:
    if not isinstance(value, str) or not value.startswith("data:image/"):
        raise RecognitionImageError("Recognition requires an image data URL")
    try:
        header, encoded = value.split(",", 1)
    except ValueError as exc:
        raise RecognitionImageError("Recognition image data URL is malformed") from exc
    if ";base64" not in header:
        raise RecognitionImageError("Recognition image must be base64 encoded")

    mime_type = header[5:].split(";", 1)[0].strip().casefold()
    if mime_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise RecognitionImageError("Recognition image must be JPEG, PNG or WebP")

    estimated = (len(encoded) * 3) // 4
    if estimated > max_bytes + 3:
        raise RecognitionImageError("Recognition image exceeds the configured size limit")

    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise RecognitionImageError("Recognition image base64 payload is invalid") from exc
    if len(data) > max_bytes:
        raise RecognitionImageError("Recognition image exceeds the configured size limit")

    image, width, height = _open_image(data)
    return DecodedRecognitionImage(
        mime_type=mime_type,
        data=data,
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        width=width,
        height=height,
        hashes=_fingerprints(image),
    )


def hash_similarity(left: tuple[int, ...], right: tuple[int, ...]) -> float | None:
    if not left or not right:
        return None
    bits = 16 * 16
    best = 0.0
    for a in left:
        for b in right:
            distance = (a ^ b).bit_count()
            similarity = 1.0 - (distance / bits)
            if similarity > best:
                best = similarity
    return round(max(0.0, min(1.0, best)), 5)


REFERENCE_IMAGE_MAX_REDIRECTS = 3


def _trusted_reference_url(url: str) -> bool:
    from .book_artwork import publisher_cover_url
    from .pokemon_official_artwork import official_image_url
    from .tcgcsv_pokemon_artwork import tcgplayer_image_url
    if publisher_cover_url(url) or official_image_url(url) or tcgplayer_image_url(url):
        return True
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return False
    host = parsed.hostname.casefold().rstrip(".")
    return host in TRUSTED_REFERENCE_HOSTS or any(
        host.endswith(f".{trusted}") for trusted in TRUSTED_REFERENCE_HOSTS
    )


def _trusted_reference_redirect(current_url: str, location: str) -> str | None:
    clean = str(location or "").strip()
    if not clean:
        return None
    try:
        target = urljoin(current_url, clean)
    except ValueError:
        return None
    return target if _trusted_reference_url(target) else None


def _cache_reference_image_bytes(url: str, payload: ReferenceImagePayload) -> None:
    if len(payload.data) > REFERENCE_IMAGE_BYTES_CACHE_MAX_ITEM_BYTES:
        return
    _REFERENCE_IMAGE_BYTES_CACHE[url] = (
        time.monotonic() + REFERENCE_IMAGE_BYTES_CACHE_TTL_SECONDS,
        payload,
    )
    _REFERENCE_IMAGE_BYTES_CACHE.move_to_end(url)
    while len(_REFERENCE_IMAGE_BYTES_CACHE) > REFERENCE_IMAGE_BYTES_CACHE_MAX_ENTRIES:
        _REFERENCE_IMAGE_BYTES_CACHE.popitem(last=False)


async def _fetch_reference_image_uncached(
    url: str,
    *,
    max_bytes: int,
    timeout_seconds: float,
    on_status: Callable[[int, str | None], None] | None = None,
) -> ReferenceImagePayload | None:
    from .book_artwork import publisher_cover_url
    failures = _FAILURE_SINK.get()

    def fail(kind: str, status: int | None = None, retry_after: str | None = None,
             failure: ReferenceFetchFailure | None = None) -> None:
        if failures is not None:
            failures.append(failure or ReferenceFetchFailure(kind, status, retry_after))
        return None

    current = url
    data = b""
    content_type = ""
    try:
        client = _reference_http_client()
        for redirect_count in range(REFERENCE_IMAGE_MAX_REDIRECTS + 1):
            if not _trusted_reference_url(current):
                return fail("INVALID")
            async with client.stream(
                "GET",
                current,
                timeout=httpx.Timeout(timeout_seconds), follow_redirects=False,
                headers={"Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.5"},
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    if redirect_count >= REFERENCE_IMAGE_MAX_REDIRECTS:
                        return fail("INVALID", response.status_code)
                    target = _trusted_reference_redirect(
                        current,
                        response.headers.get("location", ""),
                    )
                    if target is None:
                        return fail("INVALID", response.status_code)
                    current = target
                    continue

                if on_status is not None and response.status_code >= 400:
                    # Optional, for the picture index's pacing (Retry-After);
                    # scans pass nothing and behave exactly as before.
                    on_status(response.status_code, response.headers.get("retry-after"))
                if not 200 <= response.status_code < 300:
                    return fail("", failure=_status_failure(
                        response.status_code, response.headers.get("retry-after")))
                content_type = response.headers.get("content-type", "").split(";", 1)[0].casefold()
                if content_type not in {
                    "image/jpeg",
                    "image/png",
                    "image/webp",
                    "image/avif",
                } and not (not content_type and publisher_cover_url(current)):
                    return fail("INVALID", response.status_code)
                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > max_bytes:
                            return fail("INVALID", response.status_code)
                    except ValueError:
                        return fail("INVALID", response.status_code)
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        return fail("INVALID", response.status_code)
                    chunks.append(chunk)
                data = b"".join(chunks)
                break
        else:
            return fail("INVALID")
    except httpx.TimeoutException:
        return fail("TIMEOUT")
    except httpx.HTTPError:
        return fail("TRANSPORT")

    try:
        image, _, _ = _open_image(data, min_dimension=max(
            reference_display_min_dimension(url), reference_display_min_dimension(current)))
    except RecognitionImageError:
        return fail("INVALID", 200)
    # Some VIZ publisher JPEGs omit Content-Type. Only those exact publisher
    # paths may use a decoded raster format; HTML/SVG and declared bad MIME fail.
    if not content_type:
        content_type = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp",
                        "AVIF": "image/avif"}.get(image.format)
        if not content_type:
            return fail("INVALID", 200)
    return ReferenceImagePayload(content_type=content_type, data=data)


async def reference_image_bytes(
    url: str,
    *,
    max_bytes: int = REFERENCE_IMAGE_BYTES_CACHE_MAX_ITEM_BYTES,
    timeout_seconds: float = 12.0,
) -> ReferenceImagePayload | None:
    """Fetch a trusted card image for authenticated same-origin rendering."""
    if not _trusted_reference_url(url):
        return None

    now = time.monotonic()
    cached = _REFERENCE_IMAGE_BYTES_CACHE.get(url)
    if cached is not None:
        expires_at, payload = cached
        if expires_at > now and len(payload.data) <= max_bytes:
            _REFERENCE_IMAGE_BYTES_CACHE.move_to_end(url)
            return payload
        _REFERENCE_IMAGE_BYTES_CACHE.pop(url, None)

    # A cancelled browser request must not cancel another reader of the same
    # public image. Cache hits never queue behind cold provider downloads.
    key = (url, max_bytes, timeout_seconds)
    async def fetch():
        try:
            failures: list[ReferenceFetchFailure] = []
            _FAILURE_SINK.set(failures)  # this task's own context; callers are unaffected
            async with _REFERENCE_FETCHES:
                payload = await _fetch_reference_image_uncached(
                    url, max_bytes=max_bytes, timeout_seconds=timeout_seconds)
            if payload is not None:
                _cache_reference_image_bytes(url, payload)
                _REFERENCE_FAILURES.pop(url, None)
            else:
                note_reference_fetch_failure(url, failures[-1] if failures else ReferenceFetchFailure("INVALID"))
            return payload
        finally:
            _REFERENCE_BYTES_INFLIGHT.pop(key, None)
    task = _REFERENCE_BYTES_INFLIGHT.get(key)
    if task is None:
        if len(_REFERENCE_BYTES_INFLIGHT) >= 64:
            return None
        task = asyncio.create_task(fetch())
        _REFERENCE_BYTES_INFLIGHT[key] = task
    return await asyncio.shield(task)


async def _reference_image_hashes_uncached(
    url: str,
    *,
    max_bytes: int,
    timeout_seconds: float,
) -> tuple[int, ...] | None:
    payload = await _fetch_reference_image_uncached(
        url,
        max_bytes=max_bytes,
        timeout_seconds=timeout_seconds,
    )
    if payload is None:
        return None

    _cache_reference_image_bytes(url, payload)
    try:
        image, _, _ = _open_image(payload.data)
    except RecognitionImageError:
        return None
    return _fingerprints(image)


class ReferenceDownloadBudget:
    """How many reference pictures one scan may download (task 17c).

    Only real downloads count: cache hits and joining a download another scan
    already started are free. When the budget is spent the picture is treated
    as unavailable, exactly like a picture host that did not answer.
    """

    # Skipped pictures recorded by name in the scan telemetry (bounded).
    MAX_SKIPPED_RECORDED = 24

    def __init__(self, limit: int) -> None:
        self.limit = max(0, int(limit))
        self.used = 0
        self.refused = 0
        self.skipped: list[dict[str, str | None]] = []

    def take(self, url: str = "", label: str | None = None) -> bool:
        if self.used >= self.limit:
            self.refused += 1
            if len(self.skipped) < self.MAX_SKIPPED_RECORDED:
                self.skipped.append({"candidate": label, "url": str(url)[:300]})
            return False
        self.used += 1
        return True

    def to_dict(self) -> dict[str, Any]:
        return {"limit": self.limit, "downloads": self.used, "refused": self.refused,
                "skipped": [dict(item) for item in self.skipped]}


_DOWNLOAD_BUDGET: contextvars.ContextVar[ReferenceDownloadBudget | None] = contextvars.ContextVar(
    "reference_download_budget", default=None,
)


# Which candidate the current download is for (set per evidence task), so a
# skipped picture is recorded by candidate, not only counted.
_DOWNLOAD_LABEL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "reference_download_label", default=None,
)


@contextmanager
def reference_download_label(label: str | None):
    token = _DOWNLOAD_LABEL.set(label)
    try:
        yield
    finally:
        _DOWNLOAD_LABEL.reset(token)


@contextmanager
def reference_download_budget(limit: int):
    """Give one scan (and the tasks it starts) a download budget."""
    budget = ReferenceDownloadBudget(limit)
    token = _DOWNLOAD_BUDGET.set(budget)
    try:
        yield budget
    finally:
        _DOWNLOAD_BUDGET.reset(token)


async def reference_image_hashes(
    url: str,
    *,
    max_bytes: int = 10_000_000,
    timeout_seconds: float = 12.0,
) -> tuple[int, ...] | None:
    """Return trusted reference fingerprints with TTL/LRU and in-flight de-duplication."""
    if not _trusted_reference_url(url):
        return None

    now = time.monotonic()
    cached = _REFERENCE_HASH_CACHE.get(url)
    if cached is not None:
        expires_at, hashes = cached
        if expires_at > now:
            _REFERENCE_HASH_CACHE.move_to_end(url)
            return hashes
        _REFERENCE_HASH_CACHE.pop(url, None)

    task = _REFERENCE_HASH_INFLIGHT.get(url)
    if task is None:
        budget = _DOWNLOAD_BUDGET.get()
        if budget is not None and not budget.take(url, _DOWNLOAD_LABEL.get()):
            return None
        task = asyncio.create_task(
            _reference_image_hashes_uncached(
                url,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
            )
        )
        _REFERENCE_HASH_INFLIGHT[url] = task

    try:
        hashes = await task
    finally:
        if _REFERENCE_HASH_INFLIGHT.get(url) is task:
            _REFERENCE_HASH_INFLIGHT.pop(url, None)

    # Cache only successful fingerprints. Transient provider/network failures must
    # recover immediately on the next scan rather than becoming negative-cache hits.
    if hashes:
        _REFERENCE_HASH_CACHE[url] = (
            time.monotonic() + REFERENCE_HASH_CACHE_TTL_SECONDS,
            hashes,
        )
        _REFERENCE_HASH_CACHE.move_to_end(url)
        while len(_REFERENCE_HASH_CACHE) > REFERENCE_HASH_CACHE_MAX_ENTRIES:
            _REFERENCE_HASH_CACHE.popitem(last=False)
    return hashes

