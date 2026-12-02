"""Make a listing's stock picture at least 500x500 px (Google's minimum).

Google Merchant Center rejects product images under 500x500 px from 31 Jan 2027.
Some exact-printing stock pictures only exist smaller than that at every free
source we use: CardTrader's own originals for Dragon Ball Super Masters BT13 are
251x350, BT18 313x437, BT20/23/24 about 470x656, and Bandai's own card list is
260x364 (measured 2 Dec 2026).

Owner decision, 2 Dec 2026: fix them all. The only way to do that without a
paid feed is to enlarge the *same* exact-printing picture. This module:

* never changes which card or printing is shown: it only resizes the exact
  bytes it was given (no crop, no border, no text, no other edit);
* enlarges by at most ``MAX_ENLARGE`` (2x), so a thumbnail is never blown up
  into a blurred mess; anything smaller is refused and left as it is;
* keeps the aspect ratio and makes the *shorter* side exactly 500 px;
* records what it did (original size, new size) so provenance stays truthful.

Pictures that are already big enough are returned unchanged.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import re
from collections import OrderedDict
from dataclasses import dataclass

from .shopify_google_channel import GOOGLE_MIN_IMAGE_PX

MIN_PX = GOOGLE_MIN_IMAGE_PX
MAX_ENLARGE = 2.0
MAX_SOURCE_BYTES = 8_000_000
MAX_SOURCE_PIXELS = 25_000_000
TRANSFER_SECONDS = 45
SOURCE_SECONDS = 15
NOTE_MARKER = "ENLARGED_FOR_LISTING_V1"
# Left on a stock-picture row when Sell had to use the small original instead
# (timeout, upload failure, ...): the backfill reports it and fixes it later.
PENDING_MARKER = "ENLARGE_PENDING_V1"
# Header read: enough for PNG/JPEG/WebP dimensions in practice; a picture whose
# size is not found in this many bytes is treated as "size unknown".
PROBE_BYTES = 65_536
KNOWN_SIZES_MAX = 4096
_KNOWN_SIZES: OrderedDict[str, tuple[int, int]] = OrderedDict()
_FORMATS = {"PNG", "JPEG", "WEBP"}


@dataclass(frozen=True)
class Picture:
    data: bytes
    mime_type: str
    width: int
    height: int
    source_width: int
    source_height: int
    source_sha256: str = ""

    @property
    def enlarged(self) -> bool:
        return (self.width, self.height) != (self.source_width, self.source_height)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def extension(self) -> str:
        return "png" if self.mime_type == "image/png" else "jpg"


@dataclass(frozen=True)
class Refusal:
    code: str
    reason: str


def big_enough(width: int | None, height: int | None) -> bool:
    return (isinstance(width, int) and isinstance(height, int)
            and not isinstance(width, bool) and not isinstance(height, bool)
            and width >= MIN_PX and height >= MIN_PX)


def _open(data: bytes):
    from PIL import Image

    if not isinstance(data, (bytes, bytearray)) or not 0 < len(data) <= MAX_SOURCE_BYTES:
        return None
    try:
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > MAX_SOURCE_PIXELS:
            return None
        image.load()
    except Exception:  # noqa: BLE001 - any unreadable picture is simply refused
        return None
    if image.format not in {"PNG", "JPEG", "WEBP"}:
        return None
    return image


def image_size(data: bytes) -> tuple[int, int] | None:
    image = _open(data)
    return (image.width, image.height) if image is not None else None


def plan_listing_picture(data: bytes) -> Picture | Refusal:
    """The listing picture for these exact-printing bytes, or why there is none."""
    from PIL import Image

    image = _open(data)
    if image is None:
        return Refusal("UNREADABLE", "The stock picture could not be read.")
    width, height = image.width, image.height
    source_sha = hashlib.sha256(data).hexdigest()
    if big_enough(width, height):
        mime = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}[image.format]
        return Picture(bytes(data), mime, width, height, width, height, source_sha)
    scale = MIN_PX / min(width, height)
    if scale > MAX_ENLARGE:
        return Refusal("TOO_SMALL_TO_ENLARGE",
                       f"The only stock picture is {width}x{height}; making it {MIN_PX}px would need more "
                       f"than {MAX_ENLARGE:g}x enlargement, so it is left as it is.")
    # Whole-number arithmetic: the short side is exactly MIN_PX, the long side rounds up.
    short, long = min(width, height), max(width, height)
    stretched = -(-long * MIN_PX // short)
    new_size = (MIN_PX, stretched) if width <= height else (stretched, MIN_PX)
    has_alpha = image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info)
    resized = image.convert("RGBA" if has_alpha else "RGB").resize(new_size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    if has_alpha:
        resized.save(out, format="PNG", optimize=True)
        mime = "image/png"
    else:
        resized.save(out, format="JPEG", quality=92, optimize=True)
        mime = "image/jpeg"
    return Picture(out.getvalue(), mime, new_size[0], new_size[1], width, height, source_sha)


def provenance_note(picture: Picture) -> str:
    if not picture.enlarged:
        return f"Stock picture {picture.width}x{picture.height}, used as published by its source."
    return (f"{NOTE_MARKER}: same exact-printing picture enlarged from {picture.source_width}x"
            f"{picture.source_height} to {picture.width}x{picture.height} (Google 500px minimum, owner "
            f"decision 2 Dec 2026); no crop, border, text or other change.")


def enlargeable(width: int, height: int) -> bool:
    """Whether a picture of this size can be brought to 500px within MAX_ENLARGE."""
    return min(width, height) > 0 and MIN_PX / min(width, height) <= MAX_ENLARGE


def remember_size(url: str, size: tuple[int, int]) -> None:
    _KNOWN_SIZES[url] = size
    _KNOWN_SIZES.move_to_end(url)
    while len(_KNOWN_SIZES) > KNOWN_SIZES_MAX:
        _KNOWN_SIZES.popitem(last=False)


def known_size(url: str) -> tuple[int, int] | None:
    """Size already known in this process, without any network call.

    From an earlier probe or download, or from the reference-picture cache (the
    seller's app usually loaded this exact picture moments before Sell).
    """
    size = _KNOWN_SIZES.get(url)
    if size is not None:
        return size
    from . import recognition_images

    cached = recognition_images._REFERENCE_IMAGE_BYTES_CACHE.get(url)
    if cached is None:
        return None
    size = _header_size(cached[1].data)
    if size is not None:
        remember_size(url, size)
    return size


def _header_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from the start of a file; never decodes pixels."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in _FORMATS:
                return None
            return int(image.width), int(image.height)
    except Exception:  # noqa: BLE001 - not enough bytes yet, or not a picture
        return None


async def probe_size(url: str, *, timeout_seconds: float) -> tuple[int, int] | None:
    """Cheap size check: read at most PROBE_BYTES of a trusted picture.

    Same host and redirect rules as reference pictures. Returns None when the
    size could not be found in time; the caller then treats it as unknown.
    """
    import httpx

    from .recognition_images import (REFERENCE_IMAGE_MAX_REDIRECTS, _reference_http_client,
                                     _trusted_reference_redirect, _trusted_reference_url)

    current = url
    try:
        async with asyncio.timeout(timeout_seconds):
            client = _reference_http_client()
            for _ in range(REFERENCE_IMAGE_MAX_REDIRECTS + 1):
                if not _trusted_reference_url(current):
                    return None
                async with client.stream("GET", current, timeout=httpx.Timeout(timeout_seconds),
                                         follow_redirects=False,
                                         headers={"Range": f"bytes=0-{PROBE_BYTES - 1}",
                                                  "Accept": "image/webp,image/png,image/jpeg"}) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        current = _trusted_reference_redirect(current, response.headers.get("location", ""))
                        if current is None:
                            return None
                        continue
                    if response.status_code not in {200, 206}:
                        return None
                    data = b""
                    async for chunk in response.aiter_bytes():
                        data += chunk
                        size = _header_size(data[:PROBE_BYTES])
                        if size is not None:
                            remember_size(url, size)
                            return size
                        if len(data) >= PROBE_BYTES:
                            return None
                    return None
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - timeout or network: size unknown
        return None
    return None


async def fetch_source(url: str, *, timeout_seconds: float = SOURCE_SECONDS) -> bytes | None:
    """Download a trusted stock picture (same host rules as reference images)."""
    from .recognition_images import reference_image_bytes

    payload = await reference_image_bytes(url, max_bytes=MAX_SOURCE_BYTES, timeout_seconds=timeout_seconds)
    if payload is None:
        return None
    size = _header_size(payload.data)
    if size is not None:
        remember_size(url, size)
    return payload.data


def safe_filename(*parts: object) -> str:
    text = "-".join(str(part) for part in parts if part)
    return (re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "card")[:120]


async def _transfer(target: dict, picture: Picture, filename: str, *, seconds: float = TRANSFER_SECONDS) -> None:
    import httpx

    from .comic_listing_preparation import _allowed_staged_url
    from .shopify_client import ShopifyApiError

    if not _allowed_staged_url(target.get("url")) or not _allowed_staged_url(target.get("resourceUrl")):
        raise ShopifyApiError("Shopify returned an unsupported upload destination")
    parameters = target.get("parameters")
    if not isinstance(parameters, list) or not 1 <= len(parameters) <= 32:
        raise ShopifyApiError("Shopify returned invalid upload parameters")
    parts = []
    for part in parameters:
        name, value = (part.get("name"), part.get("value")) if isinstance(part, dict) else (None, None)
        if (not isinstance(name, str) or not 0 < len(name) <= 100 or name.lower() == "file"
                or any(char in name for char in "\r\n\x00") or not isinstance(value, str) or len(value) > 16_384):
            raise ShopifyApiError("Shopify returned invalid upload parameters")
        parts.append((name, (None, value)))
    parts.append(("file", (filename, picture.data, picture.mime_type)))
    try:
        async with asyncio.timeout(seconds):
            async with httpx.AsyncClient(timeout=httpx.Timeout(min(30, seconds), connect=min(10, seconds)),
                                         follow_redirects=False) as http:
                response = await http.post(target["url"], files=parts)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise ShopifyApiError("Picture upload to Shopify did not finish") from exc
    if not 200 <= response.status_code < 300:
        raise ShopifyApiError("Picture upload to Shopify was refused")


def upload_tag(picture: Picture) -> str:
    digest = picture.source_sha256 or picture.sha256
    return f"dr{digest[:16]}-{picture.width}x{picture.height}"


def upload_filename(picture: Picture, label: str) -> str:
    """Shopify file name; ends in a tag from the *source* picture's hash and the new size.

    The same source picture enlarged again gets the same name, so a retry can
    find the file an earlier, interrupted attempt already uploaded.
    """
    return f"{safe_filename(label)[:80]}-{upload_tag(picture)}.{picture.extension}"


async def find_uploaded(client, picture: Picture, filename: str) -> dict | None:
    """A READY Shopify file already made from this same source picture at this size, if any.

    Only trusted when Shopify's own answer shows the tag in the file's URL, the
    exact size and READY; anything else means "upload again".
    """
    finder = getattr(client, "find_image_files", None)
    if finder is None:
        return None
    tag = upload_tag(picture)
    for row in await finder(filename=filename):
        image = row.get("image") if isinstance(row, dict) and isinstance(row.get("image"), dict) else {}
        url = str(image.get("url") or "")
        if (str(row.get("fileStatus") or "").upper() == "READY" and isinstance(row.get("id"), str)
                and re.fullmatch(r"gid://shopify/MediaImage/[0-9]+", row["id"])
                and url.startswith("https://") and tag in url
                and (image.get("width"), image.get("height")) == (picture.width, picture.height)):
            return row
    return None


async def stage_picture(client, picture: Picture, filename: str, *,
                        transfer_seconds: float = TRANSFER_SECONDS) -> str:
    """Send the bytes to Shopify's staging area; returns the resource URL for fileCreate.

    Nothing appears in Shopify Files until fileCreate, so stopping here leaves
    no file behind.
    """
    target = await client.create_staged_image_upload(filename=filename, mime_type=picture.mime_type,
                                                     file_size=len(picture.data))
    await _transfer(target, picture, filename, seconds=transfer_seconds)
    return target["resourceUrl"]


async def upload_picture(client, picture: Picture, *, filename: str, alt_text: str,
                         transfer_seconds: float = TRANSFER_SECONDS) -> dict:
    """Put prepared picture bytes into Shopify Files; returns Shopify's file row.

    Reuses a READY file from an earlier interrupted attempt for the same source
    picture instead of uploading a second copy.
    """
    name = upload_filename(picture, filename)
    existing = await find_uploaded(client, picture, name)
    if existing is not None:
        return existing
    resource_url = await stage_picture(client, picture, name, transfer_seconds=transfer_seconds)
    return await client.create_file_from_url(source_url=resource_url, alt_text=alt_text)
