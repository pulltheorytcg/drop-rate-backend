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
from dataclasses import dataclass

from .shopify_google_channel import GOOGLE_MIN_IMAGE_PX

MIN_PX = GOOGLE_MIN_IMAGE_PX
MAX_ENLARGE = 2.0
MAX_SOURCE_BYTES = 8_000_000
MAX_SOURCE_PIXELS = 25_000_000
TRANSFER_SECONDS = 45
NOTE_MARKER = "ENLARGED_FOR_LISTING_V1"


@dataclass(frozen=True)
class Picture:
    data: bytes
    mime_type: str
    width: int
    height: int
    source_width: int
    source_height: int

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
    if big_enough(width, height):
        mime = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}[image.format]
        return Picture(bytes(data), mime, width, height, width, height)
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
    return Picture(out.getvalue(), mime, new_size[0], new_size[1], width, height)


def provenance_note(picture: Picture) -> str:
    if not picture.enlarged:
        return f"Stock picture {picture.width}x{picture.height}, used as published by its source."
    return (f"{NOTE_MARKER}: same exact-printing picture enlarged from {picture.source_width}x"
            f"{picture.source_height} to {picture.width}x{picture.height} (Google 500px minimum, owner "
            f"decision 2 Dec 2026); no crop, border, text or other change.")


async def fetch_source(url: str) -> bytes | None:
    """Download a trusted stock picture (same host rules as reference images)."""
    from .recognition_images import reference_image_bytes

    payload = await reference_image_bytes(url, max_bytes=MAX_SOURCE_BYTES, timeout_seconds=15)
    return payload.data if payload is not None else None


def safe_filename(*parts: object) -> str:
    text = "-".join(str(part) for part in parts if part)
    return (re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "card")[:120]


async def _transfer(target: dict, picture: Picture, filename: str) -> None:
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
        async with asyncio.timeout(TRANSFER_SECONDS):
            async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10), follow_redirects=False) as http:
                response = await http.post(target["url"], files=parts)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise ShopifyApiError("Picture upload to Shopify did not finish") from exc
    if not 200 <= response.status_code < 300:
        raise ShopifyApiError("Picture upload to Shopify was refused")


async def upload_picture(client, picture: Picture, *, filename: str, alt_text: str) -> dict:
    """Put prepared picture bytes into Shopify Files; returns Shopify's file row."""
    name = f"{safe_filename(filename)}.{picture.extension}"
    target = await client.create_staged_image_upload(filename=name, mime_type=picture.mime_type,
                                                     file_size=len(picture.data))
    await _transfer(target, picture, name)
    return await client.create_file_from_url(source_url=target["resourceUrl"], alt_text=alt_text)
