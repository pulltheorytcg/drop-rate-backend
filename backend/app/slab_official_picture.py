"""The grader's own picture of a verified slab, shown on the scan result and our item page (12 Dec 2026).

Behind TCG_SLAB_OFFICIAL_PICTURE_ENABLED (default off). Sunny's slab test: "it recognises the certificate, but
doesn't pull up an official slab picture". The certificate look-up already returns the grader's picture address
(ACE: its certificate page's image), but the app's image policy (img-src) does not allow the grader's image host,
and nothing showed it. This route passes the picture through our own address:

GET /api/v1/grading-certificates/official-picture?provider=ACE&certificate=590532&side=FRONT
  * signed-in seller only; the certificate is looked up again (ACE answers are cached in the API for 6 hours);
  * only a VERIFIED record's own picture, and only from the grader's known image host (never a URL from the
    browser), at most MAX_IMAGE_BYTES of JPEG/PNG/WebP;
  * nothing is stored: the bytes are passed on with a private one-day browser cache (inside PSA's 60-day rule);
  * PSA: only once the developer look-up returns pictures and their host is listed in TCG_PSA_IMAGE_HOSTS
    (comma-separated https prefixes); until then 404. The old PSA route answers 403 (12 Dec).
Saving the picture as a listing picture stays where it is (slab_official_photo.save_official_slab_photo, at Add).
"""
from __future__ import annotations

import os
import re
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .auth import AuthenticatedUser, require_user

SWITCH = "TCG_SLAB_OFFICIAL_PICTURE_ENABLED"
ROUTE = "/api/v1/grading-certificates/official-picture"

router = APIRouter(tags=["slab-official-picture"])


def enabled() -> bool:
    return (os.getenv(SWITCH) or "").strip().casefold() in {"1", "true", "yes", "on"}


def allowed_hosts(provider: str) -> tuple[str, ...]:
    from .grading_certificates import ACE_IMAGE_HOST  # noqa: PLC0415
    if provider == "ACE":
        return (ACE_IMAGE_HOST,)
    if provider == "PSA":
        return tuple(h.strip() for h in (os.getenv("TCG_PSA_IMAGE_HOSTS") or "").split(",")
                     if h.strip().startswith("https://"))
    return ()


def picture_url(record: object, side: str = "FRONT") -> str | None:
    """The grader picture this record may show, or None (not verified, no picture, or an unknown host)."""
    if not getattr(record, "verified", False):
        return None
    provider = getattr(getattr(record, "provider", None), "value", getattr(record, "provider", None))
    url = str(getattr(record, "front_image_url" if side == "FRONT" else "back_image_url", "") or "")
    if provider == "PSA" and getattr(record, "source", None) == "PSA_DEVELOPER_API":
        # The address came from PSA's own authenticated answer (server side, never the browser): PSA's host.
        return url if url.startswith("https://") else None
    hosts = allowed_hosts(str(provider or ""))
    return url if url and any(url.startswith(h.rstrip("/") + "/") or url == h for h in hosts) else None


def picture_path(record: object, side: str = "FRONT") -> str | None:
    """Our own address for that picture, for the look-up answer (None when switched off or nothing to show)."""
    if not enabled() or picture_url(record, side) is None:
        return None
    provider = getattr(getattr(record, "provider", None), "value", getattr(record, "provider", ""))
    certificate = str(getattr(record, "certificate_number", "") or "")
    return f"{ROUTE}?provider={quote(str(provider))}&certificate={quote(certificate)}&side={side}"


def _content_type(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@router.get("/api/v1/grading-certificates/official-picture")
async def official_picture(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                           provider: str = Query(min_length=2, max_length=40),
                           certificate: str = Query(min_length=3, max_length=40),
                           side: str = Query(default="FRONT", max_length=40)) -> Response:
    if not enabled():
        raise HTTPException(404, "Official slab pictures are switched off")
    side = side.strip().upper()
    if side not in {"FRONT", "BACK"} or not re.fullmatch(r"[A-Za-z0-9-]{3,20}", certificate.strip()):
        raise HTTPException(404, "No such grader picture")
    from .grading_certificates import _require_active_owner, lookup_grading_certificate  # noqa: PLC0415
    from .slab_official_photo import _download  # noqa: PLC0415
    await _require_active_owner(request, user)
    name = provider.strip().upper()
    if name not in {"ACE", "PSA"}:
        raise HTTPException(404, "No automatic pictures for this grader")
    if name == "PSA":
        # Each view must not spend one of the day's 25 PSA calls: PSA pictures need the <= 60-day cache.
        from . import grader_cert_check, psa_developer_lookup  # noqa: PLC0415
        settings = grader_cert_check.config()
        if not (psa_developer_lookup.active() and settings and settings["cache"]):
            raise HTTPException(404, "PSA pictures need the PSA look-up and its 60-day cache switched on")
        psa_developer_lookup.allow_request(request, user, "SCAN")
    try:
        record = await lookup_grading_certificate(name, certificate)
    except Exception as exc:  # noqa: BLE001 - the picture is optional; never a 500
        raise HTTPException(404, "The grader's record is not available right now") from exc
    url = picture_url(record, side)
    if url is None:
        raise HTTPException(404, "No verified grader picture for this certificate")
    data = await _download(url)
    content_type = _content_type(data or b"")
    if not data or content_type is None:
        raise HTTPException(502, "The grader's picture is unavailable")
    return Response(content=data, media_type=content_type,
                    headers={"Cache-Control": "private, max-age=86400", "Content-Disposition": "inline"})
