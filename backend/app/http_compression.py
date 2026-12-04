"""GZip for text responses (plan 24-H part 2).

The hubs ship about 1.3 MB of script and style and the API answers in JSON,
all of it text that shrinks to roughly a fifth. Nothing in the app compressed
it, and whether the hosting edge does cannot be checked from the code, so the
app does it itself. Standard library only (no Brotli: that needs a new
runtime package).

Left exactly as they are: responses under ``minimum_size`` bytes (the gzip
header would outweigh the saving), anything that is not text (images and
fonts are already compressed), partial-content answers, responses that
already carry a ``Content-Encoding``, event streams, and clients that did not
ask for gzip. Pictures, fonts and archives are recognised by their extension
as well as their type (``static_types.PRECOMPRESSED_EXTENSIONS``), so a file a
host labels ``text/plain`` is still never gzipped.
"""
from __future__ import annotations

import gzip
import io

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .static_types import is_precompressed_path

COMPRESSIBLE_TYPES = frozenset({
    "application/javascript",
    "application/json",
    "application/manifest+json",
    "application/xml",
    "image/svg+xml",
})
DEFAULT_MINIMUM_SIZE = 1024


def is_compressible(content_type: str | None) -> bool:
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    if kind == "text/event-stream":
        return False
    return kind.startswith("text/") or kind in COMPRESSIBLE_TYPES


class CompressTextMiddleware:
    def __init__(self, app: ASGIApp, minimum_size: int = DEFAULT_MINIMUM_SIZE, compresslevel: int = 6) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] != "http" or "gzip" not in Headers(scope=scope).get("accept-encoding", "").lower()
                or is_precompressed_path(scope.get("path", ""))):
            await self.app(scope, receive, send)
            return
        await _Responder(self.app, self.minimum_size, self.compresslevel)(scope, receive, send)


class _Responder:
    def __init__(self, app: ASGIApp, minimum_size: int, compresslevel: int) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel
        self.start: Message | None = None
        self.started = False
        self.passthrough = False
        self.buffer = io.BytesIO()
        self.gzip_file: gzip.GzipFile | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.send = send
        await self.app(scope, receive, self.send_compressed)

    def eligible(self, headers: MutableHeaders, body: bytes, more_body: bool) -> bool:
        assert self.start is not None
        if self.start["status"] in {204, 206, 304} or self.start["status"] < 200:
            return False
        if "content-encoding" in headers or "content-range" in headers:
            return False
        if not is_compressible(headers.get("content-type")):
            return False
        # The app's own middleware hands even a short answer on in pieces, so the
        # declared length decides when there is one; only a stream of unknown
        # length is compressed without knowing its size.
        declared = headers.get("content-length")
        if declared is not None and declared.isdigit():
            return int(declared) >= self.minimum_size
        return more_body or len(body) >= self.minimum_size

    async def send_compressed(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            # Held until the first body chunk shows whether compressing is worth it.
            self.start = message
            return
        if message["type"] != "http.response.body" or self.start is None or self.passthrough:
            await self.send(message)
            return
        body = message.get("body", b"")
        more_body = message.get("more_body", False)
        if not self.started:
            self.started = True
            headers = MutableHeaders(raw=self.start["headers"])
            if not self.eligible(headers, body, more_body):
                self.passthrough = True
                await self.send(self.start)
                await self.send(message)
                return
            headers["Content-Encoding"] = "gzip"
            headers.add_vary_header("Accept-Encoding")
            if not more_body:
                compressed = gzip.compress(body, compresslevel=self.compresslevel)
                headers["Content-Length"] = str(len(compressed))
                await self.send(self.start)
                await self.send({"type": "http.response.body", "body": compressed, "more_body": False})
                return
            del headers["Content-Length"]
            self.gzip_file = gzip.GzipFile(mode="wb", fileobj=self.buffer, compresslevel=self.compresslevel)
            await self.send(self.start)
        assert self.gzip_file is not None
        self.gzip_file.write(body)
        if not more_body:
            self.gzip_file.close()
        chunk = self.buffer.getvalue()
        self.buffer.seek(0)
        self.buffer.truncate()
        await self.send({"type": "http.response.body", "body": chunk, "more_body": more_body})
