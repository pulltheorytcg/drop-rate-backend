"""Plan 31: Google Search Console figures for droprate.co.uk, read daily into the database.

The weekly improver needs to know which pages and searches are close to winning. Google gives
that through the Search Console API to a *service account* the owner adds to the property as a
read-only user. Its key lives only in the server setting ``TCG_GSC_SERVICE_ACCOUNT_JSON`` (the
whole JSON key, or the same base64-encoded); it is never written to this public repository.

Until the key is set everything here is quiet: the daily loop notes once that it is not connected,
the founders' panel says ``NOT_CONNECTED``, and the improver reports without search data.

Each day the loop reads the last 10 days that Google has finished (Google's figures settle about
2-3 days late) at two levels:

* page totals (``query = ''``), which include searches Google keeps private, and
* page + search pairs,

and stores them with ``tcg_private.record_search_console_rows`` (idempotent upsert). Read-only on
Google's side: the scope is ``webmasters.readonly``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from datetime import date, timedelta
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

log = logging.getLogger(__name__)

KEY_SETTING = "TCG_GSC_SERVICE_ACCOUNT_JSON"
SITE_SETTING = "TCG_GSC_SITE_URL"
DEFAULT_SITE = "https://droprate.co.uk/"
SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://searchconsole.googleapis.com/webmasters/v3"
ROW_LIMIT = 25000
DAYS_PER_READ = 10
SETTLE_DAYS = 2
FIRST_DELAY_SECONDS = 20 * 60
LOOP_SECONDS = 24 * 60 * 60
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class NotConnected(RuntimeError):
    """No usable service-account key on the server."""


def site_url() -> str:
    return (os.getenv(SITE_SETTING) or DEFAULT_SITE).strip() or DEFAULT_SITE


def service_account() -> dict[str, str] | None:
    """The key from the server setting, or None. Accepts raw JSON or base64 of it."""
    raw = (os.getenv(KEY_SETTING) or "").strip()
    if not raw:
        return None
    if not raw.startswith("{"):
        try:
            raw = base64.b64decode(raw, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            log.warning("SEARCH_CONSOLE_KEY_UNREADABLE not JSON or base64")
            return None
    try:
        key = json.loads(raw)
    except ValueError:
        log.warning("SEARCH_CONSOLE_KEY_UNREADABLE not JSON")
        return None
    if not isinstance(key, dict) or not key.get("client_email") or not key.get("private_key"):
        log.warning("SEARCH_CONSOLE_KEY_UNREADABLE missing client_email or private_key")
        return None
    return key


def connected() -> bool:
    return service_account() is not None


def signed_assertion(key: dict[str, str], now: float | None = None) -> str:
    issued = int(now if now is not None else time.time())
    claims = {"iss": key["client_email"], "scope": SCOPE, "aud": key.get("token_uri") or TOKEN_URL,
              "iat": issued, "exp": issued + 3600}
    return jwt.encode(claims, key["private_key"], algorithm="RS256",
                      headers={"kid": key["private_key_id"]} if key.get("private_key_id") else None)


async def access_token(http: httpx.AsyncClient, key: dict[str, str]) -> str:
    response = await http.post(key.get("token_uri") or TOKEN_URL, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": signed_assertion(key)})
    if response.status_code != 200:
        # Google's error names (e.g. invalid_grant) carry no secret; the body is not logged.
        raise NotConnected(f"Google refused the key ({response.status_code})")
    token = (response.json() or {}).get("access_token")
    if not token:
        raise NotConnected("Google gave no access token")
    return str(token)


def read_window(today: date | None = None, days: int = DAYS_PER_READ) -> tuple[date, date]:
    end = (today or date.today()) - timedelta(days=SETTLE_DAYS)
    return end - timedelta(days=days - 1), end


def rows_from(api_rows: list[dict[str, Any]], *, with_query: bool) -> list[dict[str, Any]]:
    """Google's rows ({keys: [date, page(, query)], clicks, impressions, position}) as ours."""
    out = []
    for row in api_rows or []:
        keys = row.get("keys") or []
        if len(keys) < (3 if with_query else 2):
            continue
        out.append({"day": keys[0], "page": keys[1], "query": keys[2] if with_query else "",
                    "clicks": row.get("clicks", 0), "impressions": row.get("impressions", 0),
                    "position": round(float(row.get("position") or 0), 2)})
    return out


async def fetch_rows(http: httpx.AsyncClient, token: str, site: str, start: date, end: date) -> list[dict[str, Any]]:
    url = f"{API}/sites/{quote(site, safe='')}/searchAnalytics/query"
    headers = {"Authorization": f"Bearer {token}"}
    rows: list[dict[str, Any]] = []
    for dimensions in (["date", "page"], ["date", "page", "query"]):
        start_row = 0
        while True:
            response = await http.post(url, headers=headers, json={
                "startDate": start.isoformat(), "endDate": end.isoformat(), "dimensions": dimensions,
                "rowLimit": ROW_LIMIT, "startRow": start_row, "dataState": "final"})
            if response.status_code == 403:
                raise NotConnected("The service account is not a user on the Search Console property")
            if response.status_code != 200:
                raise RuntimeError(f"Search Console answered {response.status_code}")
            batch = (response.json() or {}).get("rows") or []
            rows.extend(rows_from(batch, with_query=len(dimensions) == 3))
            if len(batch) < ROW_LIMIT:
                break
            start_row += ROW_LIMIT
    return rows


async def read_and_store(pool: Any, actor_user_id: UUID, *, today: date | None = None,
                         http: httpx.AsyncClient | None = None) -> dict[str, Any]:
    key = service_account()
    if key is None:
        return {"status": "NOT_CONNECTED"}
    start, end = read_window(today)
    site = site_url()
    own = http is None
    http = http or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        token = await access_token(http, key)
        rows = await fetch_rows(http, token, site, start, end)
    finally:
        if own:
            await http.aclose()
    written = 0
    for offset in range(0, len(rows), ROW_LIMIT):
        async with user_connection(pool, actor_user_id, f"search-console:{uuid4()}") as connection:
            written += int(await connection.fetchval("select tcg_private.record_search_console_rows($1::jsonb)",
                                                     json.dumps(rows[offset:offset + ROW_LIMIT])) or 0)
    log.info("SEARCH_CONSOLE_READ start=%s end=%s rows=%s written=%s", start, end, len(rows), written)
    return {"status": "OK", "start": start.isoformat(), "end": end.isoformat(), "rows": len(rows), "written": written}


async def run_loop(pool: Any, actor_user_id: str) -> None:
    """Daily read. Quiet (one log line) while no key is set; picks the key up without a restart."""
    await asyncio.sleep(FIRST_DELAY_SECONDS)
    said_not_connected = False
    while True:
        try:
            result = await read_and_store(pool, UUID(str(actor_user_id)))
            if result["status"] == "NOT_CONNECTED" and not said_not_connected:
                log.info("SEARCH_CONSOLE_NOT_CONNECTED no %s on the server; nothing read", KEY_SETTING)
                said_not_connected = True
        except asyncio.CancelledError:
            raise
        except NotConnected as exc:
            log.warning("SEARCH_CONSOLE_REFUSED %s", exc)
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("SEARCH_CONSOLE_READ_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_SECONDS)


router = APIRouter(prefix="/api/v1/founder/search-console", tags=["growth"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("")
async def report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                 days: Annotated[int, Query(ge=7, le=180)] = 28) -> dict[str, Any]:
    """Founders: connection state plus the near-win pages and searches the improver works from."""
    key = service_account()
    async with user_connection(request.app.state.db_pool, user.user_id, f"search-console-read:{uuid4()}",
                               readonly_snapshot=True) as connection:
        raw = await connection.fetchval("select tcg_private.search_console_report($1)", days)
    summary = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    return {"status": "CONNECTED" if key else "NOT_CONNECTED", "site": site_url(),
            "service_account": key["client_email"] if key else None, "summary": summary}


@router.post("/refresh")
async def refresh(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    """Founders: read now (after adding the key, to check it works) instead of waiting for the night."""
    if not connected():
        raise HTTPException(status_code=409, detail=f"No Search Console key on the server ({KEY_SETTING})")
    try:
        return await read_and_store(request.app.state.db_pool, user.user_id)
    except NotConnected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (httpx.HTTPError, RuntimeError) as exc:
        log.warning("SEARCH_CONSOLE_REFRESH_FAILED type=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Search Console did not answer; try again later") from exc
