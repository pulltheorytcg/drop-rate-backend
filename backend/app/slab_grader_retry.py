"""No silent dead end for a slab's grader photo (owner direction, 5 Dec 2026).

Every active slab without a ready grader listing photo gets a recorded outcome with its reason
(source_record.grader_photo_check). PSA and ACE slabs are looked up again automatically once a day for
7 days from their first check: free, and inside each grader's limits (PSA: one look-up per slab per day,
at most 2 calls with its images call, a run stops calling PSA at its first rate-limit answer). A matching
record saves the grader photo exactly as at add (slab_official_photo). Beckett (BGS/BVG/BCCG), TAG and CGC
offer no source we may read automatically (their terms forbid it, 5 Dec research): they are recorded as
MANUAL_ONLY and never retried; their listing needs the seller's own front and back slab photos.

The founders get one Action Required, "Slabs that need a grader photo: N", with the reasons, for slabs
that have neither a grader listing photo nor the seller's own front and back photos. It is resolved when
none are left. Runs inside the hourly Shopify maintenance pass as the system admin. Never raises.
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

log = logging.getLogger(__name__)

AUTOMATIC_GRADERS = ("PSA", "ACE")
MANUAL_GRADERS = ("BGS", "BVG", "BCCG", "CGC", "TAG")
RETRY_DAYS = 7
RETRY_SPACING = timedelta(hours=20)
MAX_LOOKUPS_PER_RUN = 20
ALERT_CODE = "SLABS_NEED_GRADER_PHOTO"
ALERT_DEDUPE = "slab-grader-photos:open"

SLABS_SQL = """
select i.id, i.inventory_code, upper(btrim(i.grading_company)) as grader,
       regexp_replace(btrim(coalesce(i.certificate_number, '')), '[[:space:]-]+', '', 'g') as certificate,
       i.grade, i.created_at, p.name, p.card_number,
       i.source_record -> 'grader_photo_check' as check_state,
       exists (select 1 from tcg.media_assets m
                where m.inventory_id = i.id and m.scope = 'INVENTORY_ITEM' and m.side = 'FRONT'
                  and m.source_type = 'OFFICIAL_PROVIDER' and m.capture_context = 'GRADED_SLAB'
                  and m.rights_tier = 'STOREFRONT_ALLOWED' and m.approval_status = 'APPROVED'
                  and m.source_status = 'ACTIVE' and m.revoked_at is null) as has_grader_photo,
       (select count(distinct m.side) from tcg.media_assets m
         where m.inventory_id = i.id and m.owner_id = i.owner_id and m.scope = 'INVENTORY_ITEM'
           and m.side in ('FRONT', 'BACK') and m.capture_context = 'GRADED_SLAB'
           and m.rights_tier = 'FIRST_PARTY_CAPTURE' and m.approval_status = 'APPROVED'
           and m.source_status = 'ACTIVE' and m.revoked_at is null) = 2 as has_own_photos
from tcg.inventory_items i
join tcg.catalogue_products p on p.id = i.catalogue_id
where p.product_type = 'CARD'
  and nullif(btrim(i.grading_company), '') is not null
  and i.status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')
order by i.created_at, i.id
limit 500
"""
RECORD_SQL = """
update tcg.inventory_items
   set source_record = coalesce(source_record, '{}'::jsonb) || jsonb_build_object('grader_photo_check', $2::jsonb)
 where id = $1
"""

REASONS = {
    "MATCH": "grader photo found",
    "MATCH_NO_IMAGE": "the grader's record has no photo",
    "NO_RECORD": "the grader has no record for this certificate",
    "RECORD_IS_ANOTHER_CARD": "the certificate belongs to a different card",
    "NOT_CHECKED_NO_PSA_TOKEN": "PSA look-ups are not set up",
    "NO_CERTIFICATE": "no certificate number",
    "PSA_AUTH_FAILED": "PSA refused the API token",
    "PSA_RATE_LIMITED": "PSA's daily limit was reached",
    "PSA_INVALID_REQUEST": "PSA says the request is invalid",
    "PSA_UNAVAILABLE": "PSA was unavailable",
    "PSA_INVALID_RESPONSE": "PSA's answer could not be read",
    "MANUAL_ONLY": "this grader can only be checked by hand (Beckett, TAG, CGC)",
    "SAVE_FAILED": "the grader photo could not be saved",
    "OTHER_GRADER": "this grader is not supported",
}


def _when(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def retry_due(row: dict[str, Any], now: datetime) -> bool:
    """A PSA/ACE slab is looked up at most once per 20 hours, for 7 days from its first check."""
    if row["grader"] not in AUTOMATIC_GRADERS or row["has_grader_photo"] or len(row["certificate"] or "") < 6:
        return False
    state = row.get("check_state") or {}
    if isinstance(state, str):
        state = json.loads(state)
    first, last = _when(state.get("first_at")), _when(state.get("last_at"))
    if first is None:
        return True
    if state.get("outcome") == "MATCH" or now - first > timedelta(days=RETRY_DAYS):
        return False
    return last is None or now - last >= RETRY_SPACING


def static_outcome(row: dict[str, Any]) -> str | None:
    """The outcome of a slab that is never looked up automatically, or None."""
    if row["has_grader_photo"]:
        return None
    if row["grader"] in MANUAL_GRADERS:
        return "MANUAL_ONLY"
    if row["grader"] not in AUTOMATIC_GRADERS:
        return "OTHER_GRADER"
    if len(row["certificate"] or "") < 6:
        return "NO_CERTIFICATE"
    return None


def next_state(previous: dict[str, Any] | None, outcome: str, now: datetime, *, looked_up: bool) -> dict[str, Any]:
    previous = previous or {}
    attempts = int(previous.get("attempts") or 0) + (1 if looked_up else 0)
    return {"outcome": outcome, "reason": REASONS.get(outcome, outcome.replace("_", " ").lower()),
            "attempts": attempts, "first_at": previous.get("first_at") or now.isoformat(),
            "last_at": now.isoformat() if looked_up else previous.get("last_at"),
            "retry_until": ((_when(previous.get("first_at")) or now) + timedelta(days=RETRY_DAYS)).isoformat()}


def alert_text(counts: Counter) -> tuple[str, str]:
    total = sum(counts.values())
    reasons = "; ".join(f"{REASONS.get(code, code)}: {n}" for code, n in counts.most_common())
    return (f"Slabs that need a grader photo: {total}",
            f"These slabs have no grader listing photo and no front and back photos of their own: {reasons}. "
            "PSA and ACE slabs are checked again automatically once a day for 7 days.")


async def run_retry(pool: Any, actor: UUID, *, now: datetime | None = None, settings: Any = None) -> dict[str, Any]:
    """Look due slabs up again, record every outcome, and keep the founders' alert current. Never raises."""
    from .access_control import require_platform_admin  # noqa: PLC0415
    from .action_required import resolve_action_required, upsert_action_required  # noqa: PLC0415
    from .channel_alerts import _admin_owner  # noqa: PLC0415
    from .db import user_connection  # noqa: PLC0415
    from .grading_certificates import lookup_certificate_by_number  # noqa: PLC0415
    from .settings import get_settings  # noqa: PLC0415
    from .slab_grader_backfill import outcome as lookup_outcome  # noqa: PLC0415
    from .slab_official_photo import photo_rows, prepare_listing_photo, save_grader_photos  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)
    request_id = f"slab-grader-retry:{now:%Y%m%dT%H%M}"
    report: dict[str, Any] = {"checked": 0, "looked_up": 0, "saved": 0, "needing": 0, "psa_stopped": False}
    try:
        settings = settings or get_settings()
        psa_configured = bool(getattr(settings, "psa_public_api_token", None))
        async with user_connection(pool, actor, request_id) as connection:
            await require_platform_admin(connection)
            rows = [dict(row) for row in await connection.fetch(SLABS_SQL)]
        report["checked"] = len(rows)
        lookups = 0
        for row in rows:
            state = row.get("check_state") or {}
            if isinstance(state, str):
                state = json.loads(state)
            fixed = static_outcome(row)
            if fixed is not None:
                if state.get("outcome") != fixed:
                    async with user_connection(pool, actor, request_id) as connection:
                        await connection.execute(RECORD_SQL, row["id"], json.dumps(next_state(state, fixed, now, looked_up=False)))
                row["outcome"] = fixed
                continue
            if not retry_due(row, now) or lookups >= MAX_LOOKUPS_PER_RUN:
                row["outcome"] = state.get("outcome") or ("MATCH" if row["has_grader_photo"] else "WAITING")
                continue
            if row["grader"] == "PSA" and report["psa_stopped"]:
                row["outcome"] = state.get("outcome") or "PSA_RATE_LIMITED"
                continue
            lookups += 1
            failures: list[str] = []
            record, agrees = None, False
            if row["grader"] == "ACE" or psa_configured:
                try:
                    record, agrees, _ = await lookup_certificate_by_number(
                        row["certificate"], card_number=str(row["card_number"] or ""), card_name=str(row["name"] or ""),
                        grader=row["grader"], settings=settings, failures=failures)
                except ValueError:
                    record, agrees = None, False
            result = lookup_outcome(record, agrees, [], row["grader"], psa_configured, failures)
            if result == "PSA_RATE_LIMITED":
                report["psa_stopped"] = True
            if result == "MATCH" and photo_rows(record, card_name=str(row["name"] or ""),
                                                card_number=str(row["card_number"] or ""), grade=str(row["grade"] or "")):
                errors: list[str] = []
                async with user_connection(pool, actor, request_id) as connection:
                    media_ids = await save_grader_photos(
                        connection, inventory_id=row["id"], record=record, card_name=str(row["name"] or ""),
                        card_number=str(row["card_number"] or ""), grade=str(row["grade"] or ""), errors=errors)
                for media_id in media_ids:
                    await prepare_listing_photo(pool, media_id=media_id, actor_user_id=actor, request_id=request_id)
                if media_ids:
                    report["saved"] += 1
                    row["has_grader_photo"] = True
                else:
                    result = "SAVE_FAILED"
            async with user_connection(pool, actor, request_id) as connection:
                await connection.execute(RECORD_SQL, row["id"], json.dumps(next_state(state, result, now, looked_up=True)))
            log.warning("SLAB_GRADER_RETRY grader=%s cert=%s card=%r outcome=%s attempt=%s",
                     row["grader"], row["certificate"], str(row["name"] or ""), result, int(state.get("attempts") or 0) + 1)
            row["outcome"] = result
        report["looked_up"] = lookups
        needing = Counter(row["outcome"] for row in rows
                          if not row["has_grader_photo"] and not row["has_own_photos"])
        report["needing"] = sum(needing.values())
        report["reasons"] = dict(needing)
        async with user_connection(pool, actor, request_id) as connection:
            owner_id = await _admin_owner(connection)
            if owner_id is not None:
                if needing:
                    title, detail = alert_text(needing)
                    await upsert_action_required(
                        connection, owner_id=owner_id, category="MEDIA", code=ALERT_CODE, entity_type="OWNER",
                        entity_id=uuid5(NAMESPACE_URL, f"slab-grader-photos:{owner_id}"), dedupe_key=ALERT_DEDUPE,
                        title=title, detail=detail, severity="MEDIUM",
                        recommended_action=("Founders page > Slab grader photos shows each slab's reason. Beckett, TAG "
                                            "and CGC slabs need the seller's own front and back slab photos."),
                        metadata={"total": report["needing"], "reasons": dict(needing)})
                else:
                    await resolve_action_required(connection, owner_id=owner_id, dedupe_key=ALERT_DEDUPE,
                                                  actor_user_id=actor)
    except Exception as exc:  # noqa: BLE001 - never interrupts the Shopify pass
        log.warning("SLAB_GRADER_RETRY_FAILED type=%s", type(exc).__name__)
        report["failed"] = type(exc).__name__
    return report
