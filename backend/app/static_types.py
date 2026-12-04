"""Content types for files under /assets, independent of the host (4 Dec 2026).

Starlette names a static file's type from Python's ``mimetypes``, which reads
the host's own MIME database first. Railway's image has no entry for
``.webp`` or ``.woff2``, so pictures and fonts went out as
``text/plain; charset=utf-8`` and, being "text", were gzipped (by Railway's
edge before plan 24-H, then by the app's own compression too). CI's image
knows the types, so tests there passed. The app now names the types of the
files it serves itself, and compression never touches an already-compressed
file whatever type it is labelled with.
"""
from __future__ import annotations

import mimetypes
from pathlib import PurePath

# Every extension the app ships under backend/app/static, and a few it may.
STATIC_TYPES: dict[str, str] = {
    ".avif": "image/avif",
    ".css": "text/css",
    ".gif": "image/gif",
    ".html": "text/html",
    ".ico": "image/x-icon",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "text/javascript",
    ".json": "application/json",
    ".map": "application/json",
    ".mjs": "text/javascript",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".webmanifest": "application/manifest+json",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}

# Already compressed: gzipping them again only costs time, whatever their label.
PRECOMPRESSED_EXTENSIONS = frozenset({
    ".avif", ".br", ".gif", ".gz", ".ico", ".jpeg", ".jpg", ".png", ".webp", ".woff", ".woff2", ".zip",
})


def static_content_type(path: str | PurePath) -> str | None:
    """The type for a static file by its extension, or None to let Starlette guess."""
    return STATIC_TYPES.get(PurePath(str(path)).suffix.lower())


def is_precompressed_path(path: str) -> bool:
    return PurePath(path.split("?", 1)[0]).suffix.lower() in PRECOMPRESSED_EXTENSIONS


def register_static_types() -> None:
    """Teach this process's ``mimetypes`` the same table, for any other caller."""
    for extension, content_type in STATIC_TYPES.items():
        mimetypes.add_type(content_type, extension)
