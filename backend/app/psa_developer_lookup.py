"""PSA certificates through PSA's developer API for slab look-ups and intake (12 Dec 2026).

The old PSA route (GetByCertNumber with the 12 slabs' token) answers HTTP 403 "Access to this API is limited to
approved customers" (Sunny's slab test, 12 Dec, five calls), so every PSA slab fell back to a manual check with the
message "Grading certificate provider is unavailable". The founder probe the same day (certificate 113437109,
sections=imaging) answered 200 with: number, flags.valid, gradeValue, gradeShort/LongDescription,
specDetails {itemNumber, variety, description, subjectDetails[0].name, categoryDetails {setName, yearIssued}} and
imageDetails: a list of {imageSide, imageSize, imageUrl, imageType} (front and back, several sizes).

When TCG_PSA_DEVELOPER_ENABLED is on and configured (grader_cert_check.config), every automatic PSA look-up
(slab scan, look-up by number, the manual Look up button, slab intake) uses this route instead of the old one
(owner, 8 Dec: the old automatic path goes off once the new one answers):
  * only from a request that was allowed to spend a call (allow(...) at the route: SCAN or SELLER_ADD), against
    the same 25-a-day ledger (tcg.reserve_grader_call);
  * the record is kept in tcg.grader_cert_cache for at most TCG_PSA_CACHE_DAYS (<= 60, the database refuses
    longer) when TCG_PSA_CACHE_ENABLED is on, and reused until it expires; a later look-up is a fresh call;
  * it carries the grader's front and back picture addresses (a sensible size), for our own picture route to pass
    on; the pictures themselves are never stored here.
Off: the old route is used exactly as before.
"""
from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from . import grader_cert_check as gcc

log = logging.getLogger(__name__)

SOURCE = "PSA_DEVELOPER_API"
NOT_AVAILABLE = "PSA check not available"
# Display size first: big enough for a phone, smaller than the original scan.
SIZE_ORDER = ("large", "medium", "original", "small", "thumb")
_allowance: ContextVar[dict | None] = ContextVar("psa_developer_allowance", default=None)


def active() -> bool:
    return gcc._switch("TCG_PSA_DEVELOPER_ENABLED") and gcc.config() is not None


def allow(pool: Any, user_id: UUID, request_id: str, purpose: str) -> None:
    """This request may spend one PSA call (SCAN or SELLER_ADD) on behalf of this signed-in user."""
    _allowance.set({"pool": pool, "user_id": user_id, "request_id": request_id or "psa-developer",
                    "purpose": purpose if purpose in {"SCAN", "SELLER_ADD"} else "SCAN"})


def allow_request(request: Any, user: Any, purpose: str) -> None:
    """allow() from a route's request and signed-in user (tolerates a bare request, as in unit tests)."""
    state = getattr(getattr(request, "app", None), "state", None)
    allow(getattr(state, "db_pool", None), getattr(user, "user_id", None),
          str(getattr(getattr(request, "state", None), "request_id", "") or ""), purpose)


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = " ".join(str(value).split())
    return text or None


def pick_picture(images: Any, side: str) -> str | None:
    """The https address of that side's picture, at a display size; None when there is none."""
    if not isinstance(images, list):
        return None
    wanted = side.casefold()
    found = [i for i in images if isinstance(i, dict) and wanted in str(i.get("imageSide") or "").casefold()
             and str(i.get("imageUrl") or "").startswith("https://")]
    if not found:
        return None

    def rank(image: dict) -> int:
        size = str(image.get("imageSize") or "").casefold()
        return next((n for n, name in enumerate(SIZE_ORDER) if name in size), len(SIZE_ORDER))

    return str(sorted(found, key=rank)[0]["imageUrl"])


def record_fields(certificate: str, document: Any) -> dict[str, Any]:
    """The parts of PSA's answer a slab look-up uses, as plain values (what the cache keeps)."""
    doc = document if isinstance(document, dict) else {}
    spec = doc.get("specDetails") if isinstance(doc.get("specDetails"), dict) else {}
    category = spec.get("categoryDetails") if isinstance(spec.get("categoryDetails"), dict) else {}
    subjects = spec.get("subjectDetails") if isinstance(spec.get("subjectDetails"), list) else []
    subject = next((_text(s.get("name")) for s in subjects if isinstance(s, dict) and _text(s.get("name"))), None)
    grade = doc.get("gradeValue")
    grade_text = (str(int(grade)) if isinstance(grade, (int, float)) and not isinstance(grade, bool)
                  and float(grade).is_integer() else _text(grade))
    number = _text(doc.get("number")) or certificate
    flags = doc.get("flags") if isinstance(doc.get("flags"), dict) else {}
    return {"certificate_number": number, "valid": flags.get("valid") is True and number == certificate,
            "subject": subject, "card_number": _text(spec.get("itemNumber")), "variety": _text(spec.get("variety")),
            "description": _text(spec.get("description")), "set_brand": _text(category.get("setName")),
            "year": _text(category.get("yearIssued")), "grade": grade_text,
            "grade_description": _text(doc.get("gradeLongDescription")) or _text(doc.get("gradeShortDescription")),
            "front_image_url": pick_picture(doc.get("imageDetails"), "front"),
            "back_image_url": pick_picture(doc.get("imageDetails"), "back")}


def to_result(certificate: str, fields: dict[str, Any] | None) -> Any:
    """A GradingCertificateResult from the kept fields (None: PSA has no such certificate)."""
    from datetime import datetime, timezone  # noqa: PLC0415
    from .grading_certificates import (  # noqa: PLC0415
        CertificateLookupStatus, GradingCertificateResult, GradingProvider, provider_verification_url)
    found = bool(fields) and fields.get("valid") is True
    fields = fields or {}
    return GradingCertificateResult(
        provider=GradingProvider.PSA, certificate_number=fields.get("certificate_number") or certificate,
        status=CertificateLookupStatus.VERIFIED if found else CertificateLookupStatus.NOT_FOUND,
        automated=True, verified=found, source=SOURCE,
        verification_url=provider_verification_url(GradingProvider.PSA, certificate),
        fetched_at=datetime.now(timezone.utc),
        year=fields.get("year"), set_brand=fields.get("set_brand"), subject=fields.get("subject"),
        card_number=fields.get("card_number"), variety=fields.get("variety"), grade=fields.get("grade"),
        grade_description=fields.get("grade_description"),
        front_image_url=fields.get("front_image_url") if found else None,
        back_image_url=fields.get("back_image_url") if found else None)


async def lookup(certificate: str) -> Any:
    """The PSA record through the developer route. Raises CertificateProviderUpstreamError when no call may be
    spent here, the day's limit is reached or PSA did not answer (callers then fall back to the manual check)."""
    from .grading_certificates import CertificateProviderUpstreamError  # noqa: PLC0415
    allowance, settings = _allowance.get(), gcc.config()
    if allowance is None or settings is None:
        raise CertificateProviderUpstreamError(NOT_AVAILABLE, "PSA_NOT_AVAILABLE")
    digest = gcc.cert_hmac(settings["hash_key"], certificate)
    pool, user_id, request_id = allowance["pool"], allowance["user_id"], allowance["request_id"]
    async with gcc.user_connection(pool, user_id, request_id) as connection:
        owner = await gcc.current_owner(connection)
        if settings["cache"]:
            cached = await connection.fetchval(gcc.CACHE_GET_SQL, gcc.PROVIDER, digest)
            cached = json.loads(cached) if isinstance(cached, str) else cached
            if isinstance(cached, dict) and isinstance(cached.get("record"), dict):
                return to_result(certificate, cached["record"])
        call_id = await connection.fetchval(gcc.RESERVE_SQL, gcc.PROVIDER, settings["limit"], allowance["purpose"],
                                            digest, owner["id"], None)
    if call_id is None:
        raise CertificateProviderUpstreamError(gcc.LIMIT_MESSAGE, "PSA_RATE_LIMITED")
    status, document, duration = await gcc._call(settings, certificate, sections="imaging")
    outcome = gcc.outcome_for(status) if (status != 200 or document is not None) else "ERROR"
    fields = record_fields(certificate, document) if outcome == "OK" else None
    async with gcc.user_connection(pool, user_id, request_id) as connection:
        await connection.fetchval(gcc.FINISH_SQL, call_id, status or None, outcome, duration)
        if fields is not None and settings["cache"]:
            await connection.fetchval(gcc.CACHE_PUT_SQL, gcc.PROVIDER, digest, json.dumps({"record": fields}),
                                      settings["cache_days"])
    log.warning("PSA_DEVELOPER_LOOKUP purpose=%s outcome=%s http=%s ms=%s images=%s", allowance["purpose"], outcome,
                status, duration, bool(fields and fields.get("front_image_url")))
    if outcome == "NOT_FOUND":
        return to_result(certificate, None)
    if outcome == "LIMIT":
        raise CertificateProviderUpstreamError(gcc.LIMIT_MESSAGE, "PSA_RATE_LIMITED")
    if outcome != "OK":
        raise CertificateProviderUpstreamError(NOT_AVAILABLE, "PSA_NOT_AVAILABLE")
    return to_result(certificate, fields)
