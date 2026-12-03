"""Stamp /assets links in served pages with a fingerprint of the file itself.

Pages are no-store, but versioned assets (``?v=``) are cached by browsers for a
day (see the cache middleware in main.py). The ``?v=`` tags used to be written
by hand, so a deploy that changed a script without changing its tag left
phones running the old script for up to a day (3 Dec 2026: the scanner's photo
checks shipped, but a phone that had loaded the scanner earlier kept the old
copy). Every served page now carries ``?v=<first 12 hex of sha256(file)>``, so
a changed file always gets a new URL and an unchanged one keeps its cache.

Only same-origin ``/assets/...`` ``.js``/``.css`` links in ``src``/``href``
attributes are touched, only for files that exist inside the static folder.
Anything else (other folders, missing files, external URLs) is left exactly as
written. The hand-written tag stays in the HTML source as a fallback.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from fastapi.responses import HTMLResponse

STATIC_DIR = Path(__file__).resolve().parent / "static"

_ASSET_LINK = re.compile(
    r"""(?P<attr>\b(?:src|href)=)(?P<quote>["'])/assets/(?P<path>[A-Za-z0-9_\-./]+\.(?:js|mjs|css))"""
    r"""(?:\?v=[^"'#\s]*)?(?P=quote)"""
)
_cache: dict[str, tuple[int, int, str]] = {}


def asset_fingerprint(relative: str, static_dir: Path = STATIC_DIR) -> str | None:
    """sha256 prefix of a static file, or None if it is missing or outside the folder."""
    root = static_dir.resolve()
    try:
        path = (root / relative).resolve()
        path.relative_to(root)
        stat = path.stat()
    except (OSError, ValueError):
        return None
    if not path.is_file():
        return None
    key = str(path)
    cached = _cache.get(key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    _cache[key] = (stat.st_mtime_ns, stat.st_size, digest)
    return digest


def version_assets(html: str, static_dir: Path = STATIC_DIR) -> str:
    def replace(match: re.Match[str]) -> str:
        digest = asset_fingerprint(match.group("path"), static_dir)
        if digest is None:
            return match.group(0)
        quote = match.group("quote")
        return f"{match.group('attr')}{quote}/assets/{match.group('path')}?v={digest}{quote}"

    return _ASSET_LINK.sub(replace, html)


class VersionedHTMLResponse(HTMLResponse):
    """HTMLResponse whose /assets links carry content fingerprints."""

    def render(self, content: Any) -> bytes:
        if isinstance(content, str):
            content = version_assets(content)
        return super().render(content)
