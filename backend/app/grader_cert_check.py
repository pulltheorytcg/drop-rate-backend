"""PSA certificate check for a seller adding a slab: fetched on demand, shown, never stored (8 Dec 2026).

Owner decisions (7 Dec): the grader's data is shown only while the seller looks at it. Nothing from
the grader's response is written anywhere (database, storage, listings, logs, scanner, training or
picture matching). What Drop Rate keeps is its own: the seller's confirmation that the details
shown match their slab, with the grade and certificate number the seller entered, and a
content-free call log (tcg.grader_api_calls) whose certificate column is an HMAC, never the number.

Nothing about the grader's API lives in this public repository. The address, the key's header
name, the key itself, which response fields to show and which top-level keys to report as present
or absent all come from Railway variables:

  TCG_PSA_DEVELOPER_ENABLED        on/off, default off (fail-safe: an unreadable value keeps off)
  TCG_PSA_DEVELOPER_API_URL        https address with a {certificate} placeholder
  TCG_PSA_DEVELOPER_KEY_HEADER     the header that carries the key
  TCG_PSA_DEVELOPER_API_KEY        the key (secret)
  TCG_PSA_DEVELOPER_DISPLAY_FIELDS JSON {"Label": "dotted.path", ...}: what the seller is shown
  TCG_PSA_DEVELOPER_PROBE_KEYS     comma-separated top-level keys whose presence (true/false only)
                                   is logged, e.g. to learn whether pictures are returned
  TCG_PSA_DAILY_CALL_LIMIT         calls per Pacific-time day, default 25 (fail-safe, 1 to 1000)
  TCG_PSA_LOG_HASH_KEY             secret key for the certificate HMAC in the call log

One call per request, an 8 second timeout and no retries. When the day's calls are used up the
seller is told "PSA check unavailable today, try tomorrow" and no call is made.

11 Dec 2026 (Fable, after PSA's written reply of 10 Dec: ordinary hosting is fine, no model training,
caching up to 60 days, no permanent storage):

  TCG_PSA_SCAN_CHECK_ENABLED       on/off, default off: a seller's scan of a PSA slab whose certificate
                                   number was read triggers the look-up (POST /psa/scan). Needs
                                   TCG_PSA_DEVELOPER_ENABLED too. Same cap, message and call log.
  TCG_PSA_CACHE_ENABLED            on/off, default off: the fields shown are kept in tcg.grader_cert_cache
                                   for TCG_PSA_CACHE_DAYS (1 to 60, default 60) and reused until they expire;
                                   a later look-up is a fresh call against the cap. Expired rows are purged
                                   daily (psa_cache.py). Never refreshed on a timer.
  TCG_PSA_DEVELOPER_SECTIONS_PARAM the query parameter name for asking extra response sections; used only by
                                   the founder probe, which records the response's SHAPE (names and kinds,
                                   never a value) in the call log, once.

Nothing from PSA goes into the scanner, the bench, training or picture matching. 12 Dec 2026 (Fable's ruling from
PSA's terms): slab look-ups and intake use this route too (psa_developer_lookup.py), and PSA's picture of a slab
may be SHOWN on the scan result and our item page through our own route from the <= 60-day cache
(slab_official_picture.py). PSA pictures are not saved as listing pictures until the 60-day refresh job exists.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
from typing import Annotated, Any
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .ownership import current_owner

log = logging.getLogger(__name__)

PROVIDER = "PSA"
CERT_PAGE = "https://www.psacard.com/cert/"
CERTIFICATE = re.compile(r"^\d{7,10}$")
HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
TIMEOUT_SECONDS = 8.0
LIMIT_MESSAGE = "PSA check unavailable today, try tomorrow."
RESERVE_SQL = "select tcg.reserve_grader_call($1,$2,$3,$4,$5,$6)"
FINISH_SQL = "select tcg.finish_grader_call($1,$2,$3,$4)"
LEFT_SQL = "select tcg.grader_calls_left($1,$2)"
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_TRUE, _FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off"}

router = APIRouter(prefix="/api/v1/grader-check", tags=["grader-check"])


def _switch(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE or raw in _FALSE:
        return raw in _TRUE
    log.warning("SETTING_INVALID_FALLBACK name=%s fallback=%s", name, default)
    return default


def _number(name: str, default: int, low: int, high: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        if low <= value <= high:
            return value
    except ValueError:
        pass
    log.warning("SETTING_INVALID_FALLBACK name=%s fallback=%s", name, default)
    return default


def config() -> dict[str, Any] | None:
    """Everything needed to call, or None when it is not set up. Never logs a value."""
    url = (os.getenv("TCG_PSA_DEVELOPER_API_URL") or "").strip()
    header = (os.getenv("TCG_PSA_DEVELOPER_KEY_HEADER") or "").strip()
    key = (os.getenv("TCG_PSA_DEVELOPER_API_KEY") or "").strip()
    hash_key = (os.getenv("TCG_PSA_LOG_HASH_KEY") or "").strip()
    if (not url.startswith("https://") or "{certificate}" not in url or not urlsplit(url).hostname
            or not HEADER_NAME.fullmatch(header) or not key or len(hash_key) < 16):
        return None
    try:
        fields = json.loads(os.getenv("TCG_PSA_DEVELOPER_DISPLAY_FIELDS") or "{}")
    except ValueError:
        fields = {}
    if not isinstance(fields, dict):
        fields = {}
    fields = {str(label)[:40]: str(path)[:120] for label, path in fields.items() if label and path}
    probes = [p.strip() for p in (os.getenv("TCG_PSA_DEVELOPER_PROBE_KEYS") or "").split(",") if p.strip()][:10]
    sections_param = (os.getenv("TCG_PSA_DEVELOPER_SECTIONS_PARAM") or "").strip()
    return {"url": url, "header": header, "key": key, "hash_key": hash_key.encode(), "fields": fields,
            "probes": probes, "limit": _number("TCG_PSA_DAILY_CALL_LIMIT", 25, 1, 1000),
            "sections_param": sections_param if HEADER_NAME.fullmatch(sections_param or "-") and sections_param else None,
            "cache": _switch("TCG_PSA_CACHE_ENABLED"), "cache_days": _number("TCG_PSA_CACHE_DAYS", 60, 1, 60)}


def http_client() -> httpx.AsyncClient:
    """One client per call: 8 second timeout, no redirects, no retries."""
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)


def cert_hmac(hash_key: bytes, certificate: str) -> str:
    return hmac.new(hash_key, certificate.encode(), hashlib.sha256).hexdigest()


def pick(document: Any, path: str) -> Any:
    """The value at a dotted path, or None. Lists are read by index ("a.0.b")."""
    value = document
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value if isinstance(value, (str, int, float, bool)) else None


def display(document: Any, fields: dict[str, str]) -> list[dict[str, str]]:
    """Only the configured fields, as text, for the seller to look at."""
    shown = []
    for label, path in fields.items():
        value = pick(document, path)
        if value is not None and str(value).strip():
            shown.append({"label": label, "value": str(value)[:200]})
    return shown


def outcome_for(status: int) -> str:
    if status == 200:
        return "OK"
    if status == 404:
        return "NOT_FOUND"
    if status == 429:
        return "LIMIT"
    if status in (401, 403):
        return "REFUSED"
    return "ERROR"


async def _call(settings: dict[str, Any], certificate: str, *, sections: str | None = None) -> tuple[int, Any, int]:
    """One GET to the grader: (HTTP status, JSON document or None, milliseconds). Never raises."""
    started = time.monotonic()
    status, document = 0, None
    url = settings["url"].replace("{certificate}", quote(certificate, safe=""))
    if sections and settings.get("sections_param"):
        url += ("&" if "?" in url else "?") + urlencode({settings["sections_param"]: sections})
    try:
        async with http_client() as http:
            response = await http.get(url, headers={settings["header"]: settings["key"], "Accept": "application/json"})
            status = response.status_code
            if status == 200:
                document = response.json()
    except (httpx.HTTPError, ValueError):
        status = status or 0
    return status, document, int((time.monotonic() - started) * 1000)


def _answer(outcome: str, document: Any, settings: dict[str, Any], page: str, *, prepared: bool = False,
            from_cache: bool = False) -> JSONResponse:
    if outcome == "OK":
        body = {"status": "OK", "fields": document if prepared else display(document, settings["fields"]),
                "cert_page_url": page, "cached": from_cache,
                "note": "Shown for you to check against your slab."}
        return JSONResponse(body, headers=NO_STORE)
    if outcome == "LIMIT":
        return JSONResponse({"status": "LIMIT", "message": LIMIT_MESSAGE, "cert_page_url": page}, status_code=429,
                            headers=NO_STORE)
    if outcome == "NOT_FOUND":
        return JSONResponse({"status": "NOT_FOUND", "message": "PSA has no certificate with that number.",
                             "cert_page_url": page}, status_code=404, headers=NO_STORE)
    return JSONResponse({"status": "UNAVAILABLE", "message": "PSA could not be reached. Try again later.",
                         "cert_page_url": page}, status_code=503, headers=NO_STORE)


class CertificateCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    certificate_number: str = Field(min_length=7, max_length=14)
    inventory_id: UUID | None = None


class SellerConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inventory_id: UUID
    certificate_number: str = Field(min_length=7, max_length=14)
    grade: str = Field(min_length=1, max_length=10)


def _clean(certificate: str) -> str:
    value = re.sub(r"[\s-]+", "", certificate)
    if not CERTIFICATE.fullmatch(value):
        raise HTTPException(422, "A PSA certificate number is 7 to 10 digits")
    return value


@router.post("/psa")
async def check_psa_certificate(payload: CertificateCheck, request: Request,
                                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> JSONResponse:
    """Look one certificate up for the seller to see. Shown only; nothing from it is stored."""
    if not _switch("TCG_PSA_DEVELOPER_ENABLED"):
        raise HTTPException(404, "PSA check is not switched on")
    settings = config()
    if settings is None:
        raise HTTPException(503, "PSA check is not set up")
    certificate = _clean(payload.certificate_number)
    request_id = getattr(request.state, "request_id", None) or "grader-check"
    pool = request.app.state.db_pool
    async with user_connection(pool, user.user_id, request_id) as connection:
        owner = await current_owner(connection)
        call_id = await connection.fetchval(
            RESERVE_SQL, PROVIDER, settings["limit"], "SELLER_ADD",
            cert_hmac(settings["hash_key"], certificate), owner["id"], payload.inventory_id)
    page = CERT_PAGE + certificate
    if call_id is None:
        return JSONResponse({"status": "LIMIT", "message": LIMIT_MESSAGE, "cert_page_url": page}, status_code=429,
                            headers=NO_STORE)
    status, document, duration = await _call(settings, certificate)
    outcome = outcome_for(status) if (status != 200 or document is not None) else "ERROR"
    async with user_connection(pool, user.user_id, request_id) as connection:
        await connection.fetchval(FINISH_SQL, call_id, status or None, outcome, duration)
    probes = {key: isinstance(document, dict) and key in document for key in settings["probes"]}
    log.info("GRADER_CHECK provider=%s outcome=%s http=%s ms=%s probes=%s", PROVIDER, outcome, status,
             duration, json.dumps(probes, sort_keys=True))
    return _answer(outcome, document, settings, page)


CONFIRM_SQL = """
update tcg.inventory_items
   set source_record = coalesce(source_record, '{}'::jsonb) || jsonb_build_object('grader_check', $4::jsonb),
       updated_at = now()
 where id = $1 and owner_id = $2 and upper(btrim(coalesce(grading_company, ''))) = 'PSA'
   and regexp_replace(coalesce(certificate_number, ''), '[[:space:]-]+', '', 'g') = $3
returning id
"""


@router.post("/psa/confirm")
async def confirm_psa_certificate(payload: SellerConfirmation, request: Request,
                                  user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """The seller says the details shown match their slab. Stores only the seller's own words."""
    certificate = _clean(payload.certificate_number)
    request_id = getattr(request.state, "request_id", None) or "grader-confirm"
    record = {"provider": PROVIDER, "certificate_number": certificate, "grade": payload.grade.strip()[:10],
              "seller_confirmed": True, "confirmed_by": str(user.user_id),
              "confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        owner = await current_owner(connection)
        done = await connection.fetchval(CONFIRM_SQL, payload.inventory_id, owner["id"], certificate,
                                         json.dumps(record))
    if not done:
        raise HTTPException(404, "No PSA slab of yours with that certificate number")
    return {"status": "CONFIRMED", "cert_page_url": CERT_PAGE + certificate}


# --- 11 Dec 2026: the look-up a seller's scan triggers, the 60-day cache, the founder probe ------------------------

SCAN_RUN_SQL = """
select r.ai_observation->>'object_type' as object_type, r.ai_observation->>'grader' as grader,
       r.ai_observation->>'certificate_number' as certificate_number, r.inventory_id
  from tcg.recognition_runs r where r.id=$1 and r.owner_id=$2
"""
CACHE_GET_SQL = "select tcg.get_grader_cert_cache($1,$2)"
CACHE_PUT_SQL = "select tcg.put_grader_cert_cache($1,$2,$3::jsonb,$4)"
SHAPE_SQL = "select tcg.record_grader_call_shape($1,$2::jsonb)"
SHAPES_SQL = "select called_at, outcome, http_status, response_shape from tcg.grader_call_shapes($1)"


def scan_certificate(run: dict[str, Any] | None) -> str | None:
    """The certificate number our own scan read, when the slab reads as PSA with 7 to 10 digits; else None."""
    if not run or str(run.get("object_type") or "").upper() != "GRADED_CARD":
        return None
    if "PSA" not in re.sub(r"[^A-Z]", "", str(run.get("grader") or "").upper()):
        return None
    number = re.sub(r"[\s-]+", "", str(run.get("certificate_number") or ""))
    return number if CERTIFICATE.fullmatch(number) else None


# 12 Dec 2026 (lead): label-like fields of list items whose distinct VALUES the probe may record (e.g. PSA's
# imageSide "Front"/"Back", imageSize, imageType): short enum labels, never names, numbers or addresses.
LABEL_KEY = re.compile(r"(side|size|type)$", re.I)
LABEL_VALUE = re.compile(r"^[A-Za-z][A-Za-z _-]{0,23}$")


def _labels(items: list) -> dict[str, list[str]]:
    found: dict[str, set[str]] = {}
    for item in items[:50]:
        if not isinstance(item, dict):
            continue
        for key, value in item.items():
            if LABEL_KEY.search(str(key)) and isinstance(value, str) and LABEL_VALUE.fullmatch(value):
                found.setdefault(str(key)[:60], set()).add(value)
    return {key: sorted(values)[:12] for key, values in found.items()}


def shape(document: Any, depth: int = 0) -> Any:
    """The response's shape: names and kinds, never a value, with two exceptions (12 Dec 2026): a web address also
    gives its HOSTNAME (never the path or query), and a list of objects gives the distinct values of its label-like
    fields (side/size/type; short words only). Text says only its length, whether it is a web address and whether it
    is inline data; lists say their length and the shape of their first item."""
    if depth > 6:
        return "deeper"
    if isinstance(document, dict):
        return {str(key)[:60]: shape(value, depth + 1) for key, value in list(document.items())[:80]}
    if isinstance(document, list):
        found = {"list": len(document), "item": shape(document[0], depth + 1) if document else None}
        labels = _labels(document)
        if labels:
            found["labels"] = labels
        return found
    if isinstance(document, bool):
        return "bool"
    if isinstance(document, (int, float)):
        return "number"
    if isinstance(document, str):
        kind = "url" if document.startswith(("http://", "https://")) else "data" if document.startswith("data:") \
            or (len(document) > 200 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", document[:400])) else "text"
        if kind == "url":
            return {"text": kind, "length": len(document), "host": (urlsplit(document).hostname or "")[:100]}
        return {"text": kind, "length": len(document)}
    return "null" if document is None else type(document).__name__


class ScanCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID


@router.post("/psa/scan")
async def check_psa_from_scan(payload: ScanCheck, request: Request,
                              user: Annotated[AuthenticatedUser, Depends(require_user)]) -> JSONResponse:
    """A seller scanned a PSA slab and our scan read its certificate number: look it up for them to see."""
    if not (_switch("TCG_PSA_DEVELOPER_ENABLED") and _switch("TCG_PSA_SCAN_CHECK_ENABLED")):
        raise HTTPException(404, "PSA check is not switched on")
    settings = config()
    if settings is None:
        raise HTTPException(503, "PSA check is not set up")
    request_id = getattr(request.state, "request_id", None) or "grader-scan"
    pool = request.app.state.db_pool
    async with user_connection(pool, user.user_id, request_id) as connection:
        owner = await current_owner(connection)
        row = await connection.fetchrow(SCAN_RUN_SQL, payload.run_id, owner["id"])
        certificate = scan_certificate(dict(row) if row else None)
        if certificate is None:
            return JSONResponse({"status": "NOT_A_PSA_SLAB"}, headers=NO_STORE)
        digest = cert_hmac(settings["hash_key"], certificate)
        page = CERT_PAGE + certificate
        if settings["cache"]:
            cached = await connection.fetchval(CACHE_GET_SQL, PROVIDER, digest)
            if cached is not None:
                shown = json.loads(cached) if isinstance(cached, str) else cached
                return _answer("OK", shown, settings, page, prepared=True, from_cache=True)
        call_id = await connection.fetchval(RESERVE_SQL, PROVIDER, settings["limit"], "SCAN", digest, owner["id"],
                                            row["inventory_id"])
    if call_id is None:
        return _answer("LIMIT", None, settings, page)
    status, document, duration = await _call(settings, certificate)
    outcome = outcome_for(status) if (status != 200 or document is not None) else "ERROR"
    shown = display(document, settings["fields"]) if outcome == "OK" else None
    async with user_connection(pool, user.user_id, request_id) as connection:
        await connection.fetchval(FINISH_SQL, call_id, status or None, outcome, duration)
        if shown is not None and settings["cache"]:
            await connection.fetchval(CACHE_PUT_SQL, PROVIDER, digest, json.dumps(shown), settings["cache_days"])
    log.info("GRADER_CHECK provider=%s purpose=SCAN outcome=%s http=%s ms=%s", PROVIDER, outcome, status, duration)
    return _answer(outcome, shown, settings, page, prepared=True)


class ProbeCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    certificate_number: str = Field(min_length=7, max_length=14)
    sections: str | None = Field(default=None, max_length=80, pattern=r"^[A-Za-z0-9_,.-]+$")


@router.post("/psa/probe")
async def probe_psa_shape(payload: ProbeCheck, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> JSONResponse:
    """Founders only: one look-up to learn the response's SHAPE (names and kinds, whether pictures come back,
    web address or inline data, sizes). Counts against the day's cap. No value is returned, kept or logged."""
    from .access_control import require_platform_admin  # noqa: PLC0415
    if not _switch("TCG_PSA_DEVELOPER_ENABLED"):
        raise HTTPException(404, "PSA check is not switched on")
    settings = config()
    if settings is None:
        raise HTTPException(503, "PSA check is not set up")
    if payload.sections and not settings["sections_param"]:
        raise HTTPException(422, "TCG_PSA_DEVELOPER_SECTIONS_PARAM is not set")
    certificate = _clean(payload.certificate_number)
    request_id = getattr(request.state, "request_id", None) or "grader-probe"
    pool = request.app.state.db_pool
    async with user_connection(pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        owner = await current_owner(connection)
        call_id = await connection.fetchval(RESERVE_SQL, PROVIDER, settings["limit"], "PROBE",
                                            cert_hmac(settings["hash_key"], certificate), owner["id"], None)
    if call_id is None:
        return _answer("LIMIT", None, settings, CERT_PAGE + certificate)
    status, document, duration = await _call(settings, certificate, sections=payload.sections)
    outcome = outcome_for(status) if (status != 200 or document is not None) else "ERROR"
    found = shape(document) if document is not None else None
    async with user_connection(pool, user.user_id, request_id) as connection:
        await connection.fetchval(FINISH_SQL, call_id, status or None, outcome, duration)
        if found is not None:
            await connection.fetchval(SHAPE_SQL, call_id, json.dumps(found))
    return JSONResponse({"status": outcome, "http_status": status or None, "sections": payload.sections,
                         "shape": found}, headers=NO_STORE)


@router.get("/psa/shapes")
async def psa_shapes(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Founders only: the probes' recorded shapes, newest first."""
    from .access_control import require_platform_admin  # noqa: PLC0415
    request_id = getattr(request.state, "request_id", None) or "grader-shapes"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(SHAPES_SQL, 20)]
    for row in rows:
        if isinstance(row.get("response_shape"), str):
            row["response_shape"] = json.loads(row["response_shape"])
        row["called_at"] = row["called_at"].isoformat() if row.get("called_at") else None
    return {"probes": rows}
