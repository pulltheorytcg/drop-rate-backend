"""``ETag`` and ``Cache-Control: private, no-cache`` on a short list of safe reads
(plan 24-H part 2).

The seller hub asks for the same collection, overview, profile, channel and
games answers again and again, and most of the time nothing has changed. For
the paths listed here the answer now carries a fingerprint of its own bytes;
a client that sends it back in ``If-None-Match`` gets an empty 304 instead of
the whole answer. The server still runs the same query under the same
sign-in and row-level security checks: only the download is saved.

``private`` keeps shared caches out, ``no-cache`` means every use is checked
with the server first, and ``Vary: Authorization`` ties a stored copy to the
sign-in it was fetched with. Because the fingerprint is of the answer itself,
a different account can only ever match an identical answer.

Everything else keeps ``no-store``. Money (finance, settlements, payouts,
payout preferences, Stripe) must never appear in ``ETAG_PATHS``.
"""
from __future__ import annotations

import hashlib

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ETAG_PATHS = frozenset({
    "/api/v1/owner/inventory",
    "/api/v1/owner/overview",
    "/api/v1/owner/profile",
    "/api/v1/owner/channels",
    "/api/v1/catalogue-browser/games",
})
CACHE_CONTROL = "private, no-cache"
# An answer larger than this is passed through untouched rather than held in memory.
MAX_BODY_BYTES = 8 * 1024 * 1024


def body_etag(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


class ReadETagMiddleware:
    def __init__(self, app: ASGIApp, paths: frozenset[str] = ETAG_PATHS) -> None:
        self.app = app
        self.paths = paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "GET" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return
        if_none_match = Headers(scope=scope).get("if-none-match")
        start: Message | None = None
        chunks: list[bytes] = []
        size = 0
        passthrough = False

        async def send_checked(message: Message) -> None:
            nonlocal start, size, passthrough
            if passthrough:
                await send(message)
                return
            if message["type"] == "http.response.start":
                headers = Headers(raw=message["headers"])
                # Errors, redirects and anything already encoded keep their own headers (no-store).
                if message["status"] != 200 or "content-encoding" in headers:
                    passthrough = True
                    await send(message)
                    return
                start = message
                return
            if message["type"] != "http.response.body" or start is None:
                await send(message)
                return
            body = message.get("body", b"")
            chunks.append(body)
            size += len(body)
            more_body = message.get("more_body", False)
            if size > MAX_BODY_BYTES:
                passthrough = True
                await send(start)
                await send({"type": "http.response.body", "body": b"".join(chunks), "more_body": more_body})
                return
            if more_body:
                return
            payload = b"".join(chunks)
            etag = body_etag(payload)
            headers = MutableHeaders(raw=start["headers"])
            headers["ETag"] = etag
            headers["Cache-Control"] = CACHE_CONTROL
            headers.add_vary_header("Authorization")
            if etag_matches(if_none_match, etag):
                del headers["Content-Length"]
                del headers["Content-Type"]
                start["status"] = 304
                await send(start)
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            headers["Content-Length"] = str(len(payload))
            await send(start)
            await send({"type": "http.response.body", "body": payload, "more_body": False})

        await self.app(scope, receive, send_checked)
