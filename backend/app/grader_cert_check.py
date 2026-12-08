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
from urllib.parse import quote, urlsplit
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
    return {"url": url, "header": header, "key": key, "hash_key": hash_key.encode(), "fields": fields,
            "probes": probes, "limit": _number("TCG_PSA_DAILY_CALL_LIMIT", 25, 1, 1000)}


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
    started = time.monotonic()
    status, document = 0, None
    try:
        async with http_client() as http:
            response = await http.get(settings["url"].replace("{certificate}", quote(certificate, safe="")),
                                      headers={settings["header"]: settings["key"], "Accept": "application/json"})
            status = response.status_code
            if status == 200:
                document = response.json()
    except (httpx.HTTPError, ValueError):
        status = status or 0
    outcome = outcome_for(status) if (status != 200 or document is not None) else "ERROR"
    duration = int((time.monotonic() - started) * 1000)
    async with user_connection(pool, user.user_id, request_id) as connection:
        await connection.fetchval(FINISH_SQL, call_id, status or None, outcome, duration)
    probes = {key: isinstance(document, dict) and key in document for key in settings["probes"]}
    log.info("GRADER_CHECK provider=%s outcome=%s http=%s ms=%s probes=%s", PROVIDER, outcome, status,
             duration, json.dumps(probes, sort_keys=True))
    if outcome == "OK":
        body = {"status": "OK", "fields": display(document, settings["fields"]), "cert_page_url": page,
                "note": "Shown for you to check against your slab; Drop Rate does not keep these details."}
        return JSONResponse(body, headers=NO_STORE)
    if outcome == "LIMIT":
        return JSONResponse({"status": "LIMIT", "message": LIMIT_MESSAGE, "cert_page_url": page}, status_code=429,
                            headers=NO_STORE)
    if outcome == "NOT_FOUND":
        return JSONResponse({"status": "NOT_FOUND", "message": "PSA has no certificate with that number.",
                             "cert_page_url": page}, status_code=404, headers=NO_STORE)
    return JSONResponse({"status": "UNAVAILABLE", "message": "PSA could not be reached. Try again later.",
                         "cert_page_url": page}, status_code=503, headers=NO_STORE)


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
