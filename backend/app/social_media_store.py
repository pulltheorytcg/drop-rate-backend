"""Daily social posts: hosting the finished files, and the card picture they may use.

``store_media`` puts one finished picture or video where Instagram (and the other publishers)
can fetch it by a public https address, and returns the ``MediaRef`` that goes into the
immutable post snapshot (``social_posts.py``).

Where: Shopify Files on Drop Rate's own store, as the October 2026 pilot did
(docs/SOCIAL_PILOT_LOSSLESS_MEDIA.md). Drop Rate's object store (Supabase Storage, S3 API,
``object_storage.py``) is private by design and only hands out signed links that expire within
an hour; a post is approved hours or days after it is made, so a signed link would be dead by
publication, and making that bucket public needs its own rights/CDN approval. Shopify Files
gives a permanent https address on Shopify's CDN with the credentials the backend already has.

* Content-addressed: the file name carries the SHA-256 of the bytes (``dr-social-<sha>.jpg``).
  The same bytes are stored once: an existing file with that name is reused after its hosted
  bytes are read back and match; Shopify is told to refuse, never rename or replace, a duplicate.
* Uploaded as a plain file (Shopify "GenericFile"), so Shopify keeps the bytes as sent.
* Read-back: the hosted bytes are downloaded (no redirects, size cap) and must hash to the
  same SHA-256, or nothing is returned. A mismatch is never "fixed" by uploading again.
* The MediaRef's size and duration come from probing the bytes themselves, not from the caller.

``stock_picture_for_social`` returns Drop Rate's own verified stored copy of the stock picture
for one exact printing, or None. Read-only.

Nothing here runs on its own: no switch, no schedule. It writes only when the assemble step
(another part) calls it, and only to the Shopify store already configured in settings.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlsplit
from uuid import UUID

from .social_media_render import RenderError, probe_jpeg, probe_mp4
from .social_media_specs import get_format, validate_exact_dimensions
from .social_posts import MediaRef

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 8_000_000
MAX_VIDEO_BYTES = 60_000_000
POLL_ATTEMPTS, POLL_SECONDS = 10, 1.5
READBACK_SECONDS = 30.0
TRANSFER_SECONDS = 60.0
CDN_HOSTS = frozenset({'cdn.shopify.com'})
FILE_PREFIX = 'dr-social-'
CONTENT_TYPES = {'image': ('image/jpeg', 'jpg'), 'video': ('video/mp4', 'mp4')}
_GENERIC_FILE_ID = re.compile(r'gid://shopify/GenericFile/[0-9]+')


class SocialMediaStoreError(RuntimeError):
    """Storing failed or could not be verified. ``code`` is stable; nothing was returned."""

    def __init__(self, code: str, detail: str = ''):
        self.code, self.detail = code, detail
        super().__init__(f'{code}:{detail}' if detail else code)


# --- what is being stored ---------------------------------------------------------------

def describe_media(data: bytes, *, kind: Literal['image', 'video'], format_key: str) -> dict[str, Any]:
    """Probe the bytes themselves: exact size for the format, codec rules for video."""
    try:
        spec = get_format(format_key)
    except ValueError as exc:
        raise SocialMediaStoreError('MEDIA_FORMAT_UNKNOWN', str(format_key)[:64]) from exc
    if kind not in CONTENT_TYPES or (spec.media_kind != 'image_or_video' and spec.media_kind != kind):
        raise SocialMediaStoreError('MEDIA_KIND_INVALID', f'{kind} for {format_key}')
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise SocialMediaStoreError('MEDIA_EMPTY')
    limit = MAX_IMAGE_BYTES if kind == 'image' else MAX_VIDEO_BYTES
    if len(data) > limit:
        raise SocialMediaStoreError('MEDIA_TOO_LARGE')
    try:
        if kind == 'image':
            if not bytes(data[:3]) == b'\xff\xd8\xff':
                raise SocialMediaStoreError('MEDIA_FORMAT_INVALID', 'not a JPEG')
            width, height = probe_jpeg(bytes(data))
            duration_ms = None
        else:
            probe = probe_mp4(bytes(data))
            width, height, duration_ms = probe.width, probe.height, probe.duration_ms
        validate_exact_dimensions(format_key, width=width, height=height)
    except RenderError as exc:
        raise SocialMediaStoreError('MEDIA_PROBE_FAILED', exc.code) from exc
    except ValueError as exc:
        raise SocialMediaStoreError('MEDIA_DIMENSIONS_INVALID', str(exc)) from exc
    content_type, extension = CONTENT_TYPES[kind]
    digest = hashlib.sha256(data).hexdigest()
    return {'kind': kind, 'format_key': format_key, 'sha256': digest, 'byte_count': len(data),
            'content_type': content_type, 'width': width, 'height': height, 'duration_ms': duration_ms,
            'filename': f'{FILE_PREFIX}{digest}.{extension}'}


# --- Shopify Files ----------------------------------------------------------------------

STAGED_SQL = """
mutation DropRateSocialStaged($input: [StagedUploadInput!]!) {
  stagedUploadsCreate(input: $input) {
    stagedTargets { url resourceUrl parameters { name value } }
    userErrors { field message }
  }
}"""

CREATE_SQL = """
mutation DropRateSocialFileCreate($files: [FileCreateInput!]!) {
  fileCreate(files: $files) {
    files { id fileStatus ... on GenericFile { url mimeType originalFileSize } }
    userErrors { field message code }
  }
}"""

FILE_SQL = """
query DropRateSocialFile($id: ID!) {
  node(id: $id) {
    ... on GenericFile { id fileStatus url mimeType originalFileSize fileErrors { code message } }
  }
}"""

FIND_SQL = """
query DropRateSocialFind($query: String!) {
  files(first: 5, query: $query) {
    nodes { id fileStatus ... on GenericFile { url mimeType originalFileSize } }
  }
}"""


def _shopify_client():
    from .settings import get_settings
    from .shopify_client import ShopifyAdminClient
    settings = get_settings()
    if not (settings.shopify_shop_domain and settings.shopify_client_id and settings.shopify_client_secret):
        raise SocialMediaStoreError('STORE_NOT_CONFIGURED')
    return ShopifyAdminClient(shop_domain=settings.shopify_shop_domain, client_id=settings.shopify_client_id,
                              client_secret=settings.shopify_client_secret,
                              api_version=settings.shopify_api_version)


def _hosted_url(row: dict, info: dict) -> str | None:
    """The CDN address of a READY file that is exactly ours, or None."""
    url = row.get('url') if isinstance(row, dict) else None
    if (not isinstance(row.get('id'), str) or not _GENERIC_FILE_ID.fullmatch(row['id'])
            or str(row.get('fileStatus') or '').upper() != 'READY' or not isinstance(url, str)):
        return None
    parts = urlsplit(url)
    path = parts.path.rsplit('/', 1)[-1]
    if (parts.scheme != 'https' or parts.hostname not in CDN_HOSTS or parts.port not in (None, 443)
            or parts.username or parts.password or parts.fragment or path != info['filename']):
        return None
    size = row.get('originalFileSize')
    if size is not None and int(size) != info['byte_count']:
        return None
    return url


async def default_fetch(url: str, *, max_bytes: int, timeout_seconds: float = READBACK_SECONDS) -> bytes:
    """Download the hosted copy: fixed CDN host, no redirects, hard size cap and deadline."""
    import httpx
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.hostname not in CDN_HOSTS:
        raise SocialMediaStoreError('READBACK_HOST_REFUSED')
    data = bytearray()
    try:
        async with asyncio.timeout(timeout_seconds):
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=10), follow_redirects=False,
                                         headers={'Accept': '*/*', 'Accept-Encoding': 'identity'}) as http:
                async with http.stream('GET', url) as response:
                    if response.status_code != 200:
                        raise SocialMediaStoreError('READBACK_FAILED', f'http {response.status_code}')
                    async for chunk in response.aiter_raw():
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            raise SocialMediaStoreError('READBACK_TOO_LARGE')
    except SocialMediaStoreError:
        raise
    except (httpx.HTTPError, TimeoutError) as exc:
        raise SocialMediaStoreError('READBACK_FAILED', type(exc).__name__) from exc
    return bytes(data)


Fetch = Callable[..., Awaitable[bytes]]


async def verify_hosted(url: str, *, sha256: str, byte_count: int, fetch: Fetch | None = None) -> None:
    """The hosted bytes must be exactly ours (length and SHA-256), or this raises."""
    data = await (fetch or default_fetch)(url, max_bytes=byte_count)
    if len(data) != byte_count or hashlib.sha256(data).hexdigest() != sha256:
        raise SocialMediaStoreError('READBACK_HASH_MISMATCH')


async def _find_existing(client, info: dict) -> str | None:
    data = await client.graphql(query=FIND_SQL, variables={'query': f'filename:{info["filename"]}'})
    files = data.get('files') if isinstance(data, dict) else None
    nodes = files.get('nodes') if isinstance(files, dict) else None
    if not isinstance(nodes, list):
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'file search')
    for node in nodes:
        url = _hosted_url(node, info) if isinstance(node, dict) else None
        if url:
            return url
    return None


def _user_errors(payload: dict, what: str) -> list[dict]:
    errors = payload.get('userErrors')
    if errors is None:
        return []
    if not isinstance(errors, list):
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', what)
    return [e for e in errors if isinstance(e, dict)]


async def _stage(client, data: bytes, info: dict, *, post=None) -> str:
    staged = await client.graphql(query=STAGED_SQL, variables={'input': [{
        'filename': info['filename'], 'mimeType': info['content_type'], 'httpMethod': 'POST',
        'resource': 'FILE', 'fileSize': str(info['byte_count'])}]})
    payload = staged.get('stagedUploadsCreate') if isinstance(staged, dict) else None
    if not isinstance(payload, dict):
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'staged upload')
    if _user_errors(payload, 'staged upload'):
        raise SocialMediaStoreError('PROVIDER_REFUSED', 'staged upload')
    targets = payload.get('stagedTargets')
    if not isinstance(targets, list) or len(targets) != 1 or not isinstance(targets[0], dict):
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'staged target')
    target = targets[0]
    from .comic_listing_preparation import _allowed_staged_url
    if not _allowed_staged_url(target.get('url')) or not _allowed_staged_url(target.get('resourceUrl')):
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'staged destination')
    parameters = target.get('parameters')
    if not isinstance(parameters, list) or not 1 <= len(parameters) <= 32:
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'staged parameters')
    parts = []
    for part in parameters:
        name, value = (part.get('name'), part.get('value')) if isinstance(part, dict) else (None, None)
        if (not isinstance(name, str) or not 0 < len(name) <= 100 or name.lower() == 'file'
                or any(c in name for c in '\r\n\x00') or not isinstance(value, str) or len(value) > 16_384):
            raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'staged parameters')
        parts.append((name, (None, value)))
    parts.append(('file', (info['filename'], data, info['content_type'])))
    await (post or _post_staged)(target['url'], parts)
    return target['resourceUrl']


async def _post_staged(url: str, parts: list) -> None:
    import httpx
    try:
        async with asyncio.timeout(TRANSFER_SECONDS):
            async with httpx.AsyncClient(timeout=httpx.Timeout(TRANSFER_SECONDS, connect=10),
                                         follow_redirects=False) as http:
                response = await http.post(url, files=parts)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise SocialMediaStoreError('PROVIDER_FAILED', 'upload did not finish') from exc
    if not 200 <= response.status_code < 300:
        raise SocialMediaStoreError('PROVIDER_REFUSED', f'upload http {response.status_code}')


async def _create(client, resource_url: str, info: dict, alt: str) -> dict | None:
    created = await client.graphql(query=CREATE_SQL, variables={'files': [{
        'originalSource': resource_url, 'contentType': 'FILE', 'alt': alt[:512],
        'filename': info['filename'], 'duplicateResolutionMode': 'RAISE_ERROR'}]})
    payload = created.get('fileCreate') if isinstance(created, dict) else None
    if not isinstance(payload, dict):
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'file create')
    errors = _user_errors(payload, 'file create')
    if errors:
        if all(e.get('code') == 'FILENAME_ALREADY_EXISTS' for e in errors):
            return None  # another run stored these exact bytes first: reuse theirs
        raise SocialMediaStoreError('PROVIDER_REFUSED', 'file create: ' + ','.join(
            sorted({str(e.get('code') or 'UNKNOWN')[:60] for e in errors})))
    files = payload.get('files')
    if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
            or not isinstance(files[0].get('id'), str) or not _GENERIC_FILE_ID.fullmatch(files[0]['id'])):
        raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'file receipt')
    return files[0]


async def _wait_ready(client, row: dict, info: dict, sleep) -> str:
    for attempt in range(POLL_ATTEMPTS + 1):
        status = str(row.get('fileStatus') or '').upper()
        if status == 'FAILED':
            raise SocialMediaStoreError('PROVIDER_FILE_FAILED')
        url = _hosted_url(row, info)
        if url:
            return url
        if status not in {'UPLOADED', 'PROCESSING', 'READY'}:
            raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'file status')
        if status == 'READY':
            raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'ready file is not ours')
        if attempt == POLL_ATTEMPTS:
            break
        await sleep(POLL_SECONDS)
        data = await client.graphql(query=FILE_SQL, variables={'id': row['id']})
        node = data.get('node') if isinstance(data, dict) else None
        if not isinstance(node, dict):
            raise SocialMediaStoreError('PROVIDER_INVALID_RESPONSE', 'file lookup')
        row = node
    raise SocialMediaStoreError('PROVIDER_NOT_READY')


async def store_media(data: bytes, *, kind: Literal['image', 'video'], format_key: str, alt_text: str = '',
                      client=None, fetch: Fetch | None = None, post=None, sleep=asyncio.sleep) -> MediaRef:
    """Host these exact bytes publicly (once per content hash) and return their verified MediaRef.

    Raises ``SocialMediaStoreError`` with a stable code on any doubt. A failure after the file
    was created leaves it in Shopify Files under its hash name; the next call finds and
    re-verifies it instead of uploading a second copy.
    """
    info = describe_media(data, kind=kind, format_key=format_key)
    data = bytes(data)
    client = client or _shopify_client()
    try:
        url = await _find_existing(client, info)
        if url is None:
            resource_url = await _stage(client, data, info, post=post)
            row = await _create(client, resource_url, info, alt_text)
            if row is None:
                url = await _find_existing(client, info)
                if url is None:
                    raise SocialMediaStoreError('PROVIDER_NOT_READY', 'duplicate reported but not found')
            else:
                url = await _wait_ready(client, row, info, sleep)
    except SocialMediaStoreError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider errors become one code; their text is not kept
        log.warning('SOCIAL_MEDIA_STORE_PROVIDER_FAILED type=%s sha256=%s', type(exc).__name__, info['sha256'])
        raise SocialMediaStoreError('PROVIDER_FAILED', type(exc).__name__) from exc
    await verify_hosted(url, sha256=info['sha256'], byte_count=info['byte_count'], fetch=fetch)
    return MediaRef(kind=kind, format_key=format_key, url=url, sha256=info['sha256'],
                    byte_count=info['byte_count'], content_type=info['content_type'], width=info['width'],
                    height=info['height'], duration_ms=info['duration_ms'])


# --- the card picture a post may use ----------------------------------------------------

PRODUCT_SQL = """select p.id,p.product_type,p.language,p.variant from tcg.catalogue_products p where p.id=$1"""

# Every live stock-picture row for exactly this printing and language, whoever made it.
PICTURES_SQL = """select m.id,m.approval_status,m.rights_status,m.public_source_url,m.source_type
 from tcg.media_assets m
 where m.catalogue_id=$1 and m.scope='CANONICAL_CARD' and m.side='FRONT'
   and m.rights_tier='STOREFRONT_ALLOWED' and m.source_status='ACTIVE' and m.revoked_at is null
   and lower(btrim(coalesce(m.media_language,'')))=lower(btrim($2))
   and lower(btrim(coalesce(m.media_variant,'')))=lower(btrim($3))
 order by m.id"""

# Our verified stored copy made for that approved row from exactly its source address.
ASSET_COPY_SQL = """select mirror.object_key,mirror.content_sha256,mirror.size_bytes
 from tcg.media_object_mirrors mirror join tcg.media_assets m on m.id=mirror.media_asset_id
 where mirror.media_asset_id=any($1::uuid[]) and mirror.source_url=$2 and m.public_source_url=$2
   and mirror.verified_at is not null and mirror.content_type='image/webp'
 order by mirror.verified_at desc, mirror.id limit 1"""


def _text(value: object) -> str:
    return ' '.join(str(value or '').split())


async def _read_copy(row: dict | None) -> bytes | None:
    if not row:
        return None
    from .object_storage import configured_object_storage
    store = configured_object_storage()
    if store is None:
        return None
    try:
        return await asyncio.to_thread(store.read_verified_media, row['object_key'],
                                       expected_sha256=row['content_sha256'], expected_size=int(row['size_bytes']))
    except Exception as exc:  # noqa: BLE001 - unavailable is None; never a different picture
        log.warning('SOCIAL_STOCK_PICTURE_COPY_UNREADABLE type=%s', type(exc).__name__)
        return None


async def stock_picture_for_social(connection, *, catalogue_id: UUID, language: str) -> bytes | None:
    """Drop Rate's own verified stored copy of the stock picture for one exact printing, or None.

    The same identity rules as ``stock_listing_image`` (owner approved social use, 25 Dec 2026):

    * a card in the catalogue, in exactly this language (a catalogue row in another language
      gives None) and its own variant;
    * a picture a person rejected for that printing keeps the whole printing out (None);
    * exactly one trusted picture: approved, rights verified, the catalogue's own canonical
      card front (never a seller's scan or inventory photo). Two different approved pictures
      for one printing is ambiguous: None, never a guess;
    * only from our stored, SHA-256-verified copy of that exact source address; the source
      address itself is never fetched here.

    Read-only: SELECTs and one storage read. Database errors propagate; storage problems give None.
    """
    from .language import clean_language
    from .stock_listing_image import _copy_row

    wanted = clean_language(language)
    if not wanted:
        return None
    product = await connection.fetchrow(PRODUCT_SQL, catalogue_id)
    if product is None or product['product_type'] != 'CARD':
        return None
    catalogue_language = clean_language(product['language'])
    if catalogue_language and catalogue_language != wanted:
        return None
    rows = [dict(r) for r in await connection.fetch(PICTURES_SQL, catalogue_id, wanted, _text(product['variant']))]
    if any(r['approval_status'] == 'REJECTED' for r in rows):
        return None
    trusted = [r for r in rows if r['approval_status'] == 'APPROVED' and r['rights_status'] == 'VERIFIED'
               and r['source_type'] in {'OFFICIAL_PROVIDER', 'LICENSED_PROVIDER'}
               and isinstance(r['public_source_url'], str) and r['public_source_url'].startswith('https://')]
    sources = {r['public_source_url'] for r in trusted}
    if len(sources) != 1:
        return None
    url = sources.pop()
    copy = await connection.fetchrow(ASSET_COPY_SQL, [r['id'] for r in trusted], url)
    if copy is None:
        mirror = await _copy_row(connection, url)  # TCGplayer / football copies, exact address only
        copy = mirror if mirror else None
    return await _read_copy(dict(copy) if copy else None)
