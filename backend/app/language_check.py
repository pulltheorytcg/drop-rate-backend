"""Language check at listing (proposal of 11 Dec 2026, Plans/language-check-at-listing-20261211.md; built 12 Dec
behind TCG_LANGUAGE_CHECK_ENABLED, default OFF, for Fable's review before it blocks anything).

Why: five Korean Ninja Spinner cards were listed as Japanese. The Korean block reads only the recorded language,
while 30 of our own scans had read them as Korean at 0.99. This compares the recorded language with what our own
reads saw for the same copy or the same catalogue card (the seller's own scans: the copy's scan and any scan whose
top match is that card).

At Sell (quick_sell.sell, every Sell path):
  * a Korean read (confidence >= 0.9) on a copy recorded otherwise: refused with the Korean message, until a
    founder records "checked: not Korean" (POST /api/v1/founder/language-check/{inventory_id}/clear);
  * Pokemon, English read vs Japanese recorded (or the reverse), confidence >= 0.9: Sell asks once: "Our scan
    read this card as English. Is it Japanese?" The seller confirms with language_confirmed=true, recorded in
    source_record.language_check {by, at, read, kept}. Never blocks after that.
  * One Piece and other games: English/Japanese reads are NOT used (the reader's language read there is unreliable).
  * no read, or confidence < 0.9: nothing changes.
Off: nothing here runs and Sell is exactly as before.

GET /api/v1/founder/language-check/report: read only, the founder's visible copies for sale whose reads differ.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user
from .db import user_connection

SWITCH = "TCG_LANGUAGE_CHECK_ENABLED"
MIN_CONFIDENCE = 0.9
KOREAN = "korean"
POKEMON_GAMES = {"pokemon", "pokémon", "pokemon tcg", "pokemon_tcg"}
ASKED_PAIRS = {("english", "japanese"), ("japanese", "english")}
KOREAN_MESSAGE = ("Our scans read this card as Korean. Korean cards can be kept in your collection but not sold on "
                  "Drop Rate yet. If it isn't Korean, ask Drop Rate to check it.")

# The languages the owner's own scans read for this copy (its scan) or this catalogue card (scans whose top match
# it is), with the best confidence of each. RLS keeps it to the owner's own scans.
READS_SQL = """
select lower(btrim(r.ai_observation->>'language')) as language,
       max(nullif(r.ai_observation->>'language_confidence','')::float8) as confidence,
       count(*)::int as scans
  from tcg.recognition_runs r
 where r.owner_id = $1
   and (r.id = $2 or r.top_catalogue_id = $3)
   and coalesce(btrim(r.ai_observation->>'language'), '') not in ('', 'Unknown', 'unknown')
 group by 1
"""

REPORT_SQL = """
select i.id, i.inventory_code, i.owner_id, coalesce(i.language, p.language) as recorded, p.game, p.name,
       p.card_number, i.status, i.sale_intent, i.source_record->'language_check' as checked,
       (select jsonb_agg(jsonb_build_object('language', x.language, 'confidence', x.confidence, 'scans', x.scans))
          from (select lower(btrim(r.ai_observation->>'language')) as language,
                       max(nullif(r.ai_observation->>'language_confidence','')::float8) as confidence,
                       count(*)::int as scans
                  from tcg.recognition_runs r
                 where r.owner_id = i.owner_id
                   and (r.id::text = i.source_record->>'recognition_run_id' or r.top_catalogue_id = i.catalogue_id)
                   and coalesce(btrim(r.ai_observation->>'language'), '') not in ('', 'Unknown', 'unknown')
                 group by 1) x) as reads
  from tcg.inventory_items i
  join tcg.catalogue_products p on p.id = i.catalogue_id
 where i.sale_intent = 'FOR_SALE' and p.product_type = 'CARD'
 order by i.updated_at desc
 limit 2000
"""

CLEAR_SQL = """
update tcg.inventory_items
   set source_record = coalesce(source_record, '{}'::jsonb) || jsonb_build_object('language_check', $3::jsonb),
       version = version + 1, updated_at = clock_timestamp()
 where id = $1 and version = $2
returning id, version
"""


def enabled() -> bool:
    return (os.getenv(SWITCH) or "").strip().casefold() in {"1", "true", "yes", "on"}


def _norm(value: Any) -> str:
    return str(value or "").strip().casefold()


def _checked(source_record: Any) -> dict:
    if isinstance(source_record, str):
        try:
            source_record = json.loads(source_record)
        except ValueError:
            return {}
    value = (source_record or {}).get("language_check") if isinstance(source_record, dict) else None
    return value if isinstance(value, dict) else {}


def verdict(*, recorded: Any, game: Any, reads: list[dict], checked: dict | None = None) -> dict[str, Any]:
    """Pure. {"result": OK | KOREAN | ASK, "read": language read, "confidence": ...}."""
    recorded_n, checked = _norm(recorded), checked or {}
    strong = [r for r in reads if isinstance(r.get("confidence"), (int, float)) and r["confidence"] >= MIN_CONFIDENCE
              and _norm(r.get("language"))]
    korean = [r for r in strong if _norm(r["language"]) == KOREAN]
    if korean and recorded_n != KOREAN and _norm(checked.get("kept")) != recorded_n:
        return {"result": "KOREAN", "read": "Korean", "confidence": max(r["confidence"] for r in korean)}
    if _norm(game) in POKEMON_GAMES:
        for r in sorted(strong, key=lambda r: -r["confidence"]):
            pair = (_norm(r["language"]), recorded_n)
            if pair in ASKED_PAIRS and _norm(checked.get("kept")) != recorded_n:
                return {"result": "ASK", "read": str(r["language"]).strip().title(), "confidence": r["confidence"]}
    return {"result": "OK", "read": None, "confidence": None}


async def sell_check(connection: Any, item: dict[str, Any], locked: dict[str, Any], *,
                     language_confirmed: bool | None, user_id: UUID) -> dict | None:
    """Called by quick_sell.sell when switched on. Raises 422 to block or ask; returns the language_check record
    to store when the seller confirmed a Pokemon English/Japanese difference; None when nothing to record."""
    source = locked.get("source_record") or {}
    if isinstance(source, str):
        source = json.loads(source)
    run_id = source.get("recognition_run_id") if isinstance(source, dict) else None
    try:
        run_uuid = UUID(str(run_id)) if run_id else None
    except ValueError:
        run_uuid = None
    rows = [dict(r) for r in await connection.fetch(READS_SQL, locked["owner_id"], run_uuid, item.get("catalogue_id"))]
    answer = verdict(recorded=item.get("language"), game=item.get("game"), reads=rows, checked=_checked(source))
    if answer["result"] == "KOREAN":
        raise HTTPException(422, {"state": "BLOCKED", "reasons": [KOREAN_MESSAGE], "needs": "language_check"})
    if answer["result"] == "ASK":
        recorded = str(item.get("language") or "").strip()
        if not language_confirmed:
            raise HTTPException(422, {"state": "BLOCKED", "needs": "language_confirm", "read": answer["read"],
                                      "reasons": [f"Our scan read this card as {answer['read']}. Is it {recorded}? "
                                                  "Confirm the language to sell it."]})
        return {"by": str(user_id), "at": datetime.now(timezone.utc).isoformat(), "read": answer["read"],
                "kept": recorded, "role": "SELLER"}
    return None


router = APIRouter(tags=["language-check"])


class ClearRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, strict=True)
    kept: str = Field(min_length=2, max_length=40)


@router.get("/api/v1/founder/language-check/report")
async def report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    from .access_control import require_platform_admin  # noqa: PLC0415
    async with user_connection(request.app.state.db_pool, user.user_id, "language-check-report",
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(REPORT_SQL)]
    items = []
    for row in rows:
        reads = row.get("reads") or []
        if isinstance(reads, str):
            reads = json.loads(reads)
        checked = row.get("checked") or {}
        if isinstance(checked, str):
            checked = json.loads(checked)
        answer = verdict(recorded=row["recorded"], game=row["game"], reads=reads, checked=checked)
        if answer["result"] != "OK":
            items.append({"inventory_id": str(row["id"]), "inventory_code": row["inventory_code"],
                          "owner_id": str(row["owner_id"]), "name": row["name"], "card_number": row["card_number"],
                          "game": row["game"], "recorded": row["recorded"], "result": answer["result"],
                          "read": answer["read"], "confidence": answer["confidence"], "status": row["status"]})
    return {"mode": "READ_ONLY", "switched_on": enabled(), "count": len(items), "items": items,
            "note": "Covers the scans this founder login can read (its own owners). Nothing was changed."}


@router.post("/api/v1/founder/language-check/{inventory_id}/clear")
async def clear(inventory_id: UUID, payload: ClearRequest, request: Request,
                user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    """A founder records "checked: the recorded language is right" so the check stops asking for this copy."""
    from .access_control import require_platform_admin  # noqa: PLC0415
    if not enabled():
        raise HTTPException(404, "The language check is switched off")
    record = {"by": str(user.user_id), "at": datetime.now(timezone.utc).isoformat(), "kept": payload.kept.strip(),
              "role": "FOUNDER"}
    async with user_connection(request.app.state.db_pool, user.user_id, "language-check-clear") as connection:
        await require_platform_admin(connection)
        row = await connection.fetchrow(CLEAR_SQL, inventory_id, payload.version, json.dumps(record))
    if row is None:
        raise HTTPException(409, "This card changed or was not found. Refresh and try again.")
    return {"inventory_id": str(row["id"]), "version": row["version"], "language_check": record}
