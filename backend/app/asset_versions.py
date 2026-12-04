"""Stamp /assets links in served pages with a fingerprint of the file itself.

Pages are no-store, but versioned assets (``?v=``) are cached by browsers (see
the cache middleware in main.py). The ``?v=`` tags used to be written by hand,
so a deploy that changed a script without changing its tag left phones running
the old script for up to a day (3 Dec 2026: the scanner's photo checks shipped,
but a phone that had loaded the scanner earlier kept the old copy). Every
served page now carries ``?v=<first 12 hex of sha256(file)>``, so a changed
file always gets a new URL and an unchanged one keeps its cache.

Plan 24-H part 2: pictures and fonts are fingerprinted too, in pages
(``src``/``href``) and inside stylesheets (``url(...)``). A stylesheet is served
with its ``url(/assets/...)`` links stamped, and its own fingerprint is taken
from that stamped text, so a changed font or picture also changes the
stylesheet's URL. A request whose ``?v=`` equals the file's current fingerprint
can never mean different bytes, so it is answered ``public, max-age=31536000,
immutable``; a hand-written tag keeps the old one-day rule.

Only same-origin ``/assets/...`` links are touched, only for files that exist
inside the static folder. Anything else (other folders, missing files, external
URLs) is left exactly as written. The hand-written tag stays in the HTML source
as a fallback.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi.responses import HTMLResponse
from starlette.exceptions import HTTPException
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from starlette.types import Scope

from .static_types import static_content_type

STATIC_DIR = Path(__file__).resolve().parent / "static"

IMMUTABLE = "public, max-age=31536000, immutable"
ONE_DAY = "public, max-age=86400"
REVALIDATE = "no-cache"

_MEDIA = r"png|jpe?g|webp|avif|gif|svg|ico|woff2?"
_ASSET_LINK = re.compile(
    r"""(?P<attr>\b(?:src|href)=)(?P<quote>["'])/assets/(?P<path>[A-Za-z0-9_\-./]+\.(?:js|mjs|css|webmanifest|"""
    + _MEDIA + r"""))(?:\?v=[^"'#\s]*)?(?P=quote)"""
)
# Pictures and fonts only: a stylesheet's fingerprint never depends on another stylesheet.
_CSS_URL = re.compile(
    r"""url\(\s*(?P<quote>["']?)/assets/(?P<path>[A-Za-z0-9_\-./]+\.(?:""" + _MEDIA + r"""))"""
    r"""(?:\?v=[^"')\s]*)?(?P=quote)\s*\)"""
)
_FINGERPRINT = re.compile(r"[0-9a-f]{12}")
_cache: dict[str, tuple[int, int, str]] = {}
# stylesheet path -> (its own stat, stats of the files it links, fingerprint, stamped bytes)
_css_cache: dict[str, tuple[tuple[int, int], tuple[tuple[str, int, int], ...], str, bytes]] = {}


def _resolve(relative: str, static_dir: Path) -> Path | None:
    root = static_dir.resolve()
    try:
        path = (root / relative).resolve()
        path.relative_to(root)
    except (OSError, ValueError):
        return None
    return path if path.is_file() else None


def _file_fingerprint(path: Path) -> str | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    cached = _cache.get(key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    _cache[key] = (stat.st_mtime_ns, stat.st_size, digest)
    return digest


def version_css(css: str, static_dir: Path = STATIC_DIR) -> str:
    """Stamp ``url(/assets/<picture or font>)`` links inside a stylesheet."""
    def replace(match: re.Match[str]) -> str:
        path = _resolve(match.group("path"), static_dir)
        digest = _file_fingerprint(path) if path else None
        if digest is None:
            return match.group(0)
        quote = match.group("quote")
        return f"url({quote}/assets/{match.group('path')}?v={digest}{quote})"

    return _CSS_URL.sub(replace, css)


def stylesheet(relative: str, static_dir: Path = STATIC_DIR) -> tuple[str, bytes] | None:
    """(fingerprint, bytes as served) of a stylesheet, or None if it is not one we serve."""
    path = _resolve(relative, static_dir)
    if path is None or path.suffix != ".css":
        return None

    def stats(text: str) -> tuple[tuple[str, int, int], ...]:
        found = []
        for name in sorted({match.group("path") for match in _CSS_URL.finditer(text)}):
            linked = _resolve(name, static_dir)
            if linked is None:
                found.append((name, 0, 0))
                continue
            stat = linked.stat()
            found.append((name, stat.st_mtime_ns, stat.st_size))
        return tuple(found)

    try:
        stat = path.stat()
        own = (stat.st_mtime_ns, stat.st_size)
        key = str(path)
        cached = _css_cache.get(key)
        if cached and cached[0] == own:
            # The stylesheet is unchanged; re-stat the few files it links.
            current = []
            for name, _mtime, _size in cached[1]:
                linked = _resolve(name, static_dir)
                if linked is None:
                    current.append((name, 0, 0))
                else:
                    linked_stat = linked.stat()
                    current.append((name, linked_stat.st_mtime_ns, linked_stat.st_size))
            if tuple(current) == cached[1]:
                return cached[2], cached[3]
        text = path.read_text(encoding="utf-8")
        body = version_css(text, static_dir).encode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    digest = hashlib.sha256(body).hexdigest()[:12]
    _css_cache[key] = (own, stats(text), digest, body)
    return digest, body


def asset_fingerprint(relative: str, static_dir: Path = STATIC_DIR) -> str | None:
    """sha256 prefix of a static file as served, or None if it is missing or outside the folder."""
    path = _resolve(relative, static_dir)
    if path is None:
        return None
    if path.suffix == ".css":
        rendered = stylesheet(relative, static_dir)
        if rendered is not None:
            return rendered[0]
    return _file_fingerprint(path)


def version_assets(html: str, static_dir: Path = STATIC_DIR) -> str:
    def replace(match: re.Match[str]) -> str:
        digest = asset_fingerprint(match.group("path"), static_dir)
        if digest is None:
            return match.group(0)
        quote = match.group("quote")
        return f"{match.group('attr')}{quote}/assets/{match.group('path')}?v={digest}{quote}"

    return _ASSET_LINK.sub(replace, html)


def asset_cache_control(url_path: str, version: str | None, static_dir: Path = STATIC_DIR) -> str:
    """Cache rule for one /assets request.

    ``?v=<current fingerprint>``: a year, immutable (the URL names these exact bytes).
    ``?v=<some other fingerprint>``: revalidate (an old page after a deploy, or a new
    page reaching an instance that is still the old release; never pin the wrong bytes).
    ``?v=<hand-written tag>``: a day, as before. No ``?v=``: revalidate, as before.
    """
    if not version:
        return REVALIDATE
    relative = unquote(url_path)[len("/assets/"):] if url_path.startswith("/assets/") else ""
    if relative and asset_fingerprint(relative, static_dir) == version:
        return IMMUTABLE
    return REVALIDATE if _FINGERPRINT.fullmatch(version) else ONE_DAY


class VersionedHTMLResponse(HTMLResponse):
    """HTMLResponse whose /assets links carry content fingerprints."""

    def render(self, content: Any) -> bytes:
        if isinstance(content, str):
            content = version_assets(content)
        return super().render(content)


class VersionedStaticFiles(StaticFiles):
    """/assets, with stylesheets served as fingerprinted (their url() links stamped)."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path.endswith(".css"):
            if scope["method"] not in ("GET", "HEAD"):
                raise HTTPException(status_code=405)
            rendered = stylesheet(path.replace("\\", "/"), Path(str(self.directory)))
            if rendered is not None:
                digest, body = rendered
                etag = f'"{digest}"'
                requested = dict(scope.get("headers") or []).get(b"if-none-match", b"").decode("latin-1")
                if etag in {value.strip().removeprefix("W/") for value in requested.split(",")}:
                    return Response(status_code=304, headers={"ETag": etag})
                return Response(body, media_type="text/css", headers={"ETag": etag})
        return await super().get_response(path, scope)

    def file_response(self, full_path, stat_result, scope: Scope, status_code: int = 200) -> Response:
        # The type comes from the app's own table, never the host's MIME
        # database (Railway's has no .webp or .woff2: static_types.py).
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result,
                                media_type=static_content_type(full_path))
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response
