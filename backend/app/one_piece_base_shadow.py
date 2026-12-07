"""One Piece base cards on eBay asking: a SHADOW run that stores nothing (lead, 7 Dec 2026).

About 77 held One Piece cards have no usable Cardmarket guide, and eBay asking never searches them:
a base printing shares its number with its parallels, so the estimator refuses it as
UNRESOLVED_PARALLEL_IDENTITY. The proposed rule (reference_asking_estimator.ONE_PIECE_BASE_RULE)
counts a listing as the base card only if its title names no parallel or special printing, no
Asia/Asian print, and passes every normal check (number, set code, language, finish, condition).

A wrong match is worse than no price, so this first runs as a shadow: after each scheduled run, up
to CARDS_PER_PASS held base cards that have parallels (25 a UTC day, none asked again within three
days) are searched with the rule on and apply=False. No price is written. Each card logs
EBAY_ASKING_ONE_PIECE_BASE_SHADOW with the would-be price, seller count, every accepted title and the
rejection counts, for the founders to read. It only spends calls the day has left outside the
asked-for hold-back. Off unless TCG_ASKING_ONE_PIECE_BASE_SHADOW is on.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .access_control import require_platform_admin
from .db import user_connection
from .ebay_budget import held_back
from .ebay_official_client import EbayOfficialClient
from .reference_asking_backfill import backfill_reference_asking
from .reference_asking_estimator import ONE_PIECE_BASE_RULE, estimate_reference_asking_price
from .reference_asking_schedule import (
    DAILY_HEADROOM, KEYS, RUN_EVERY_MINUTES, STATE_SQL, daily_cap, reserve_for, schedule_enabled,
)

log = logging.getLogger(__name__)

SETTING = "TCG_ASKING_ONE_PIECE_BASE_SHADOW"
CARDS_PER_PASS = 5
DAILY_CARDS = 25
CALLS_PER_CARD = 7
MIN_FREE_CALLS = CARDS_PER_PASS * CALLS_PER_CARD
REPEAT_AFTER = timedelta(days=3)

# Held One Piece base printings (VERIFIED '' or own-finish link, the printing the market price reads)
# whose number also has parallels in the same provider and language.
TARGETS_SQL = """select t.* from (select distinct m.source_provider as provider, m.system_code,
       m.provider_language as language, m.provider_id
 from tcg.inventory_items i
 join tcg.catalogue_products p on p.id=i.catalogue_id and p.product_type='CARD'
 join tcg.provider_catalogue_mappings m on m.catalogue_id=p.id and m.provider_entity_type='CARD_PRINTING'
  and m.match_status='VERIFIED' and m.provider_language=p.language and m.provider_variant_key in ('',p.variant)
 where i.status not in ('WITHDRAWN','SOLD') and m.system_code='ONE_PIECE_CARD_GAME'
  and m.provider_id ~ '^(OP|ST|EB|PRB)[0-9]{1,3}-[0-9]{1,4}$'
  and exists (select 1 from tcg.reference_cards o
               where (o.provider, o.system_code, o.language) = (m.source_provider, m.system_code, m.provider_language)
                 and o.provider_id like m.provider_id || '\\_%')) t
 -- Cards without a current asking price first.
 order by exists (select 1 from tcg.reference_asking_prices a
                   where (a.provider, a.system_code, a.language, a.provider_id)
                       = (t.provider, t.system_code, t.language, t.provider_id) and a.expires_at > now()),
          t.provider_id"""

# Shadow runs are this actor's runs that applied nothing; their cards are the scope's reference keys.
SHADOW_SQL = """select report#>'{scope,reference_keys}' as keys, started_at
 from tcg.reference_asking_runs
 where actor_user_id=$1 and started_at >= $2 and report->>'apply'='false'
   and jsonb_typeof(report#>'{scope,reference_keys}')='array'"""

_last_slot = {"at": None}


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def _key(row) -> tuple:
    return tuple(row[name] for name in KEYS)


def choose(targets, shadow_rows, now: datetime) -> list[list[str]]:
    """This pass's cards: not shadowed in the last three days, within today's 25."""
    day_start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    recent, today = set(), 0
    for row in shadow_rows:
        keys = row["keys"]
        keys = json.loads(keys) if isinstance(keys, str) else (keys or [])
        for key in keys:
            ident = tuple(key[name] for name in KEYS) if isinstance(key, dict) else tuple(key)
            recent.add(ident)
            if row["started_at"] >= day_start:
                today += 1
    room = min(CARDS_PER_PASS, max(0, DAILY_CARDS - today))
    out = [list(_key(row)) for row in targets if _key(row) not in recent]
    return out[:room]


def free_calls(used_today: int, cap: int, now: datetime) -> int:
    """Calls left today outside the headroom and the asked-for hold-back."""
    remaining = max(0, cap - DAILY_HEADROOM - used_today)
    return remaining - held_back(remaining, now, reserve=reserve_for(cap))


def shadow_observe(reference, details, estimate, observed):
    """One line per card: would-be price, sellers and the titles the rule accepted."""
    accepted, rejected = [], {}
    for row in details:
        single = estimate_reference_asking_price(reference, [row], observed_at=observed, now=observed)
        reason = next(iter(single["rejection_counts"]), None)
        if reason:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        price = row.get("price") if isinstance(row.get("price"), dict) else {}
        accepted.append({"title": str(row.get("title", ""))[:120], "price": price.get("value")})
    log.warning("EBAY_ASKING_ONE_PIECE_BASE_SHADOW %s", json.dumps({
        "card": "/".join(str(reference.get(name)) for name in ("language", "provider", "provider_id")),
        "name": reference.get("name"), "set": reference.get("set_name"),
        "status": estimate.get("status"), "would_be_minor": estimate.get("estimate_minor"),
        "sellers": estimate.get("seller_count"), "accepted": accepted, "rejected": rejected,
        "stored": False,
    }, ensure_ascii=False, sort_keys=True))


async def shadow_pass(pool, actor, settings, *, now=None, client=None, collect=backfill_reference_asking,
                      connection_factory=user_connection):
    """At most one pass a quarter hour. Returns the backfill report, or None when nothing ran."""
    if not enabled() or not schedule_enabled(settings):
        return None
    now = now or datetime.now(timezone.utc)
    slot = now.replace(minute=now.minute - now.minute % RUN_EVERY_MINUTES, second=0, microsecond=0)
    if _last_slot["at"] == slot:
        return None
    _last_slot["at"] = slot
    cap = daily_cap(settings)
    async with connection_factory(pool, actor, "one-piece-base-shadow-" + str(uuid4())) as connection:
        await require_platform_admin(connection)
        state = await connection.fetchrow(STATE_SQL, actor)
        if free_calls(state["used_today"], cap, now) < MIN_FREE_CALLS:
            return None
        targets = await connection.fetch(TARGETS_SQL)
        shadow_rows = await connection.fetch(SHADOW_SQL, actor, now - REPEAT_AFTER)
    cards = choose(targets, shadow_rows, now)
    if not cards:
        return None
    if client is None:
        client = EbayOfficialClient(
            client_id=settings.ebay_client_id, client_secret=settings.ebay_client_secret,
            marketplace_id="EBAY_GB", timeout_seconds=20,
            buyer_country="GB", buyer_postal_code=settings.ebay_origin_postcode)
    token = ONE_PIECE_BASE_RULE.set(True)
    try:
        report = await collect(pool, actor, client, run=True, apply=False,
                               max_queries=len(cards) * CALLS_PER_CARD, include_priced=True,
                               reference_keys=cards, postcode=settings.ebay_origin_postcode,
                               observe=shadow_observe)
    finally:
        ONE_PIECE_BASE_RULE.reset(token)
    log.warning("EBAY_ASKING_ONE_PIECE_BASE_SHADOW_RUN %s", json.dumps({
        "cards": len(cards), "requests": (report or {}).get("requests"), "status": (report or {}).get("status"),
        "stored": False}, sort_keys=True, default=str))
    return report
