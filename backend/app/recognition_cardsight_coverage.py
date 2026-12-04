"""Founder-only CardSight coverage for One Piece (plan 24-E, 4 Dec 2026).

``GET /api/v1/recognition/cardsight/one-piece-coverage`` lists CardSight's One
Piece releases (free catalog calls, no identification) against the sets the
owner's One Piece scans were kept as in the last 30 days (our own labels).
Nothing is stored. Platform admin only.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder

from .access_control import require_platform_admin
from .auth import AuthenticatedUser, require_user
from .cardsight import CardSightConfig, shared_client
from .db import user_connection

router = APIRouter(prefix="/api/v1/recognition/cardsight", tags=["recognition"])


def _connection(request: Request, user: AuthenticatedUser, **kwargs):
    return user_connection(request.app.state.db_pool, user.user_id, request.state.request_id, **kwargs)


_OP_CODE = re.compile(r"(?<![A-Z0-9])(OP|EB|ST|PRB)\s*-?\s*(\d{1,2})(?![0-9])")
OWNER_ONE_PIECE_SETS_SQL = """
select coalesce(nullif(pr.set_code,''), '') as set_code, p.set_name, count(*)::int as scans
from tcg.recognition_feedback f
join tcg.recognition_runs r on r.id = f.run_id
join tcg.catalogue_products p on p.id = f.selected_catalogue_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id = p.id
where r.system_code = 'ONE_PIECE_CARD_GAME' and r.created_at > now() - interval '30 days'
group by 1, 2 order by 3 desc limit 200"""


def _codes(text: Any) -> set[str]:
    return {f"{prefix}{int(number):02d}" for prefix, number in _OP_CODE.findall(str(text or "").upper())}


def _plain(text: Any) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold()).split())


def compare_sets(releases: list[dict[str, Any]], ours: list[dict[str, Any]]) -> dict[str, Any]:
    """Which One Piece sets the owner scanned CardSight lists, and whether it can identify them."""
    rows = []
    for set_row in ours:
        codes = _codes(set_row.get("set_code")) | _codes(set_row.get("set_name"))
        name = _plain(set_row.get("set_name"))
        found = [r for r in releases if (codes and codes & _codes(r.get("name")))
                 or (len(name) >= 4 and name in _plain(r.get("name")))]
        status = ("IDENTIFIABLE" if any(r.get("is_identifiable") for r in found)
                  else "LISTED_NOT_IDENTIFIABLE" if found else "NOT_LISTED")
        rows.append({"set_code": set_row.get("set_code") or None, "set_name": set_row.get("set_name"),
                     "scans": set_row.get("scans"), "cardsight": status,
                     "cardsight_releases": sorted({str(r.get("name")) for r in found})[:5]})
    totals: dict[str, int] = {}
    for row in rows:
        totals[row["cardsight"]] = totals.get(row["cardsight"], 0) + int(row["scans"] or 0)
    return {"sets": rows, "scans_by_status": totals}


@router.get("/one-piece-coverage")
async def cardsight_one_piece_coverage(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """Founder only. CardSight's One Piece releases (free catalog calls) against the sets the owner's
    scans were kept as in the last 30 days. No identification, nothing stored."""
    async with _connection(request, user, readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        ours = [dict(row) for row in await connection.fetch(OWNER_ONE_PIECE_SETS_SQL)]
    config = dataclasses.replace(CardSightConfig.from_env(), enabled=True)
    if not config.api_key:
        raise HTTPException(status_code=409, detail="TCG_CARDSIGHT_API_KEY is not set")
    client = shared_client()
    segments = await client.segments(config)
    segment = client.segment_ids.get("One Piece") or segments.get("One Piece")
    if not segment:
        return {"segment_found": False, "segments_found": sorted(segments), "scanned_sets": ours}
    releases: list[dict[str, Any]] = []
    async with client._http(config, 8.0) as http:
        for skip in range(0, 1000, 100):
            response = await http.get("/v1/catalog/releases", params={"segment": segment, "take": 100, "skip": skip})
            if response.status_code != 200:
                raise HTTPException(status_code=502, detail=f"CardSight releases answered HTTP {response.status_code}")
            body = response.json()
            page = body.get("releases") if isinstance(body, dict) else None
            if not isinstance(page, list):
                raise HTTPException(status_code=502, detail="CardSight releases answer was not readable")
            releases += [{"name": str(r.get("name") or "")[:200], "year": r.get("year"),
                          "is_identifiable": r.get("is_identifiable") is True}
                         for r in page if isinstance(r, dict)]
            if len(page) < 100 or len(releases) >= int(body.get("total_count") or 0):
                break
    return jsonable_encoder({
        "segment_found": True, "segment": segments.get("One Piece"),
        "cardsight_releases": len(releases),
        "cardsight_identifiable_releases": sum(1 for r in releases if r["is_identifiable"]),
        **compare_sets(releases, ours),
        "note": "CardSight catalogue names only (free calls); no identification, nothing stored.",
    })
