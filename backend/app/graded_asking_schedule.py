"""Scheduled UK eBay asking lookup for graded copies of raw stock.

Feeds the "worth grading" marker (``grading_worth``). For each raw card held
as stock it asks eBay's official Browse search for PSA, then BGS and CGC,
copies of that exact printing and stores one current asking estimate per
grade in ``tcg.graded_asking_checks``.

Budget: every Browse call is reserved, and committed, in the shared daily
ledger ``tcg.reference_asking_runs`` before the request is made, so the
database's 4,500-call day covers this job and the raw asking collector
together. This job also keeps to its own daily allowance
(``TCG_GRADING_DAILY_CALLS``, default 200) and holds the collector's lock while
it runs, because the collector closes any other open run of the same actor.

It writes asking evidence only: never inventory, Store Prices, Shopify, sold
observations or Market Value. Off unless ``TCG_GRADING_CHECK_ENABLED`` is set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .database_capacity import check_database_capacity
from .ebay_official_client import EbayApiError, EbayOfficialClient
from .graded_asking import GRADERS, METHOD_VERSION, estimate_graded_asking
from .grading_worth import SYSTEMS
from . import slab_display
from .reference_asking_backfill import LOCK_NAME, MAX_DAILY, BackfillStop, search_query
from .reference_asking_estimator import _number_parts
from .reference_asking_schedule import DAILY_HEADROOM, schedule_enabled

log = logging.getLogger(__name__)

JOB = "GRADED_ASKING_V1"
CARDS_PER_PASS = 8
SEARCH_LIMIT = 200
PASS_TIMEOUT_SECONDS = 240
_FINISH = {"normal": "Normal", "holofoil": "Holo", "holo": "Holo", "reverse holofoil": "Reverse Holo",
           "reverse holo": "Reverse Holo", "foil": "Foil"}

STATE_SQL = """select
 coalesce(sum(requests),0)::integer as used_today,
 coalesce(sum(requests) filter (where report->>'job'=$1),0)::integer as graded_today
 from tcg.reference_asking_runs
 where budget_day=(clock_timestamp() at time zone 'UTC')::date"""

# Raw Near Mint (or unrecorded) single cards held as stock, least recently
# checked first, then the most valuable. From 21 Dec 2026 (slab_display.py) held
# PSA, BGS and CGC slabs are looked up too, so a slab has its own asking value.
TARGETS_SQL = """with held as (
 select i.catalogue_id,coalesce(nullif(btrim(i.language),''),p.language) as language,
  max(coalesce(i.market_value_minor,i.store_price_minor,0)) as value_hint
 from tcg.inventory_items i join tcg.catalogue_products p on p.id=i.catalogue_id
 where p.product_type='CARD' and p.game=any($1::text[])
  and coalesce(btrim(i.seal_status),'')=''
  and ((i.grading_company is null and coalesce(btrim(i.condition),'') in ('','Near Mint'))
    or ($4::boolean and upper(btrim(i.grading_company)) in ('PSA','BGS','BECKETT','CGC')))
  and i.status in ('DRAFT','INSPECTION','APPROVED')
 group by 1,2
)
select h.catalogue_id,h.language,p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity
 from held h join tcg.catalogue_products p on p.id=h.catalogue_id
 left join tcg.graded_asking_checks c on c.catalogue_id=h.catalogue_id and c.language=h.language
 where h.language in ('English','Japanese')
  and (c.checked_at is null or c.checked_at<clock_timestamp()-make_interval(days=>$2::integer))
 order by c.checked_at nulls first,h.value_hint desc,h.catalogue_id limit $3"""

# The reference card of the same printing: Pokémon by name and release,
# the Bandai games by the base (unsuffixed) collector number. Two statements
# so each is an index lookup (name index; primary key).
_REFERENCE_COLUMNS = """select r.*,s.name as set_name,
 (select count(*)::integer from tcg.reference_cards o
   where o.number_key=r.number_key and o.system_code=r.system_code
    and (r.system_code<>'POKEMON_TCG' or (o.provider,o.language,o.set_id)=(r.provider,r.language,r.set_id))
 ) as same_number_printings
 from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)"""
POKEMON_REFERENCES_SQL = _REFERENCE_COLUMNS + """
 where r.system_code='POKEMON_TCG' and r.language=$1 and lower(r.name)=lower($2)
  and r.provider='TCGdex' and lower(s.name)=lower($3)
 order by r.provider_id limit 20"""
CODED_REFERENCES_SQL = _REFERENCE_COLUMNS + """
 where r.provider=any($1::text[]) and r.system_code=$2 and r.language=$3 and r.provider_id=$4
  and r.card_number=$4
 order by r.provider limit 20"""

SAVE_SQL = """insert into tcg.graded_asking_checks(catalogue_id,language,status,method_version,checked_at,
 reference_identity,grades,rejections,same_number_printings,requests,run_id,actor_user_id)
 values($1,$2,$3,$4,$5,$6::jsonb,$7::jsonb,$8::jsonb,$9,$10,$11,$12)
 on conflict (catalogue_id,language) do update set status=excluded.status,
  method_version=excluded.method_version,checked_at=excluded.checked_at,
  reference_identity=excluded.reference_identity,grades=excluded.grades,rejections=excluded.rejections,
  same_number_printings=excluded.same_number_printings,requests=excluded.requests,
  run_id=excluded.run_id,actor_user_id=excluded.actor_user_id"""


def enabled(settings) -> bool:
    return bool(getattr(settings, "grading_check_enabled", False) and schedule_enabled(
        _with(settings, ebay_asking_schedule_enabled=True)))


class _with:
    """Settings with one attribute replaced, for reusing ``schedule_enabled``."""
    def __init__(self, base, **changes):
        self._base, self._changes = base, changes

    def __getattr__(self, name):
        changes = object.__getattribute__(self, "_changes")
        return changes[name] if name in changes else getattr(object.__getattribute__(self, "_base"), name)


def calls_allowed(used_today: int, graded_today: int, daily_calls: int) -> int:
    """Browse calls this pass may make inside both the shared day and its own allowance."""
    return max(0, min(MAX_DAILY - DAILY_HEADROOM - used_today, daily_calls - graded_today))


def set_term(set_name: object) -> str:
    """"Base Set (Unlimited)" is sold as "Base Set"; the bracket is our own label."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", str(set_name or "")).strip()


def _base_number(value: object) -> tuple[str, ...]:
    return _number_parts(str(value or "").split("/", 1)[0])


def choose_reference(card, references):
    """The one exact printing to search for, or ``(None, reason)``.

    A catalogue card whose name carries a bracketed treatment, or whose finish
    is not a plain one, is never searched as its base card.
    """
    system = SYSTEMS.get(card.get("game"))
    # "Monkey.D.Luffy (118)" only tells two cards of one name apart by number.
    name = re.sub(r"\s*\(\d{1,4}\)$", "", str(card.get("name") or "").strip())
    number = str(card.get("card_number") or "").strip()
    variant = " ".join(str(card.get("variant") or "").casefold().split())
    if not system or not name or not number:
        return None, "MISSING_CATALOGUE_IDENTITY"
    if "(" in name or "[" in name or (variant and variant not in _FINISH):
        return None, "SPECIAL_TREATMENT_NOT_SEARCHED"
    matches = [dict(row) for row in references if _base_number(row.get("card_number")) == _base_number(number)]
    if len(matches) > 1:
        return None, "SEVERAL_REFERENCE_PRINTINGS"
    if matches:
        reference = matches[0]
        evidence = reference.get("evidence")
        if isinstance(evidence, str):
            reference["evidence"] = json.loads(evidence)
        printings = int(reference.get("same_number_printings") or 1)
    elif system == "POKEMON_TCG" and set_term(card.get("set_name")):
        # No checklist row (older releases are labelled differently): the
        # catalogue's own name, number and release are the identity.
        reference = {"provider": "Drop Rate Catalogue", "system_code": system, "language": card["language"],
                     "provider_id": str(card["catalogue_id"]), "set_id": set_term(card["set_name"]),
                     "name": name, "card_number": number, "set_name": set_term(card["set_name"]),
                     "rarity": card.get("rarity")}
        printings = 1
    else:
        return None, "NO_REFERENCE_PRINTING"
    if system == "POKEMON_TCG":
        reference["finish"] = _FINISH.get(variant)
    # The parallels of this number are reported for the "check the printing"
    # warning; listings that name a parallel, alt art or promo are rejected by
    # the matcher's own treatment check.
    reference.update(reference_group_count=1, ambiguous_variant=False, same_number_printings=printings)
    return reference, None


def identity_of(card, reference, reason=None):
    identity = {key: card.get(key) for key in ("game", "name", "set_name", "card_number", "variant", "rarity")}
    if reference:
        identity["reference"] = {key: reference.get(key) for key in
                                 ("provider", "system_code", "language", "provider_id", "set_name", "finish")}
    if reason:
        identity["reason"] = reason
    return identity


class Store:
    def __init__(self, connection, actor):
        self.connection, self.actor = connection, actor

    @asynccontextmanager
    async def transaction(self):
        async with self.connection.transaction():
            await self.connection.execute("select set_config('tcg.user_id',$1,true)", str(self.actor))
            await self.connection.execute("select set_config('tcg.request_id',$1,true)", "graded-asking-" + str(uuid4()))
            await require_platform_admin(self.connection)
            yield

    async def state(self):
        async with self.transaction():
            row = await self.connection.fetchrow(STATE_SQL, JOB)
        return int(row["used_today"]), int(row["graded_today"])

    async def targets(self, refresh_days, limit):
        async with self.transaction():
            rows = await self.connection.fetch(TARGETS_SQL, sorted(SYSTEMS), refresh_days, limit,
                                               slab_display.value_enabled())
        return [dict(row) for row in rows]

    async def references(self, card):
        system = SYSTEMS[card["game"]]
        async with self.transaction():
            if system == "POKEMON_TCG":
                rows = await self.connection.fetch(
                    POKEMON_REFERENCES_SQL, card["language"], card["name"], set_term(card["set_name"]))
            else:
                providers = ["Bandai Official"] + (["Punk Records"] if system == "ONE_PIECE_CARD_GAME" else [])
                rows = await self.connection.fetch(
                    CODED_REFERENCES_SQL, providers, system, card["language"], card["card_number"])
        return [dict(row) for row in rows]

    async def open_run(self, run_id, report):
        async with self.transaction():
            state = await check_database_capacity(self.connection)
            if not state.refresh_allowed:
                raise BackfillStop(state.reason)
            await self.connection.execute(
                "insert into tcg.reference_asking_runs(id,actor_user_id,report) values($1,$2,$3::jsonb)",
                run_id, self.actor, json.dumps(report))

    async def reserve(self, run_id):
        """Charge one Browse call. Committed before the request is made."""
        async with self.transaction():
            return await self.connection.fetchval("select tcg.reserve_reference_asking_request($1)", run_id)

    async def save(self, card, status, checked_at, identity, grades, rejections, printings, requests, run_id):
        async with self.transaction():
            await self.connection.execute(
                SAVE_SQL, card["catalogue_id"], card["language"], status, METHOD_VERSION, checked_at,
                json.dumps(identity, ensure_ascii=False), json.dumps(grades, ensure_ascii=False),
                json.dumps(rejections), printings, requests, run_id, self.actor)

    async def finish(self, run_id, status, report):
        async with self.transaction():
            await self.connection.execute(
                "update tcg.reference_asking_runs set status=$2,finished_at=clock_timestamp(),report=$3::jsonb "
                "where id=$1 and status='RUNNING'", run_id, status, json.dumps(report))


async def check_card(store, client, card, run_id, budget, *, clock, sleep):
    """Look one card up. Returns ``(calls_made, outcome)``; raises EbayApiError."""
    reference, reason = choose_reference(card, await store.references(card))
    try:
        query = search_query(reference) if reference else None
    except BackfillStop as exc:
        reference, reason = None, exc.code
    if reference is None:
        await store.save(card, "PRINTING_UNSUPPORTED", clock(), identity_of(card, None, reason), {}, {reason: 1},
                         1, 0, run_id)
        return 0, "PRINTING_UNSUPPORTED"
    rows, calls, observed = [], 0, clock()
    for grader in GRADERS:
        if calls >= budget:
            break
        # Cards with no matching PSA listing are not asked about again for BGS and CGC.
        if grader != "PSA" and not any(
                grade["seller_count"] for grade in estimate_graded_asking(
                    reference, rows, observed_at=observed)["grades"].values()):
            break
        if calls:
            await sleep(1.0)
        await store.reserve(run_id)
        calls += 1
        payload = await client.search_items(query=f"{query} {grader}", limit=SEARCH_LIMIT,
                                            item_location_country="GB", fixed_price_only=True)
        found = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
        if not isinstance(found, list) or len(found) > SEARCH_LIMIT:
            raise BackfillStop("INVALID_BROWSE_SUMMARIES")
        rows.extend(found)
    if not calls:
        return 0, "NO_BUDGET"
    estimate = estimate_graded_asking(reference, rows, observed_at=observed)
    status = "CHECKED" if estimate["status"] == "CHECKED" else "PRINTING_UNSUPPORTED"
    await store.save(card, status, observed, identity_of(card, reference),
                     estimate["grades"] if status == "CHECKED" else {}, estimate["rejections"],
                     reference["same_number_printings"], calls, run_id)
    priced = any(grade["seller_count"] for grade in estimate["grades"].values())
    return calls, "PRICED" if priced else "NO_LISTINGS" if status == "CHECKED" else status


async def graded_asking_pass(pool, actor, settings, *, client=None, clock=None, sleep=asyncio.sleep):
    """One bounded pass. Returns a summary, or None when there is nothing to do."""
    if not enabled(settings):
        return None
    clock = clock or (lambda: datetime.now(timezone.utc))
    actor = UUID(str(actor))
    async with pool.acquire() as connection:
        store = Store(connection, actor)
        used_today, graded_today = await store.state()
        budget = calls_allowed(used_today, graded_today, int(settings.grading_daily_calls))
        if budget < 1:
            return None
        cards = await store.targets(int(settings.grading_refresh_days), CARDS_PER_PASS)
        if not cards:
            return None
        if not await connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", LOCK_NAME):
            return {"status": "SKIPPED", "stop_reason": "ASKING_COLLECTOR_RUNNING"}
        run_id = uuid4()
        report = {"version": 1, "job": JOB, "status": "RUNNING", "cards": 0, "requests": 0, "outcomes": {}}
        status = "COMPLETE"
        try:
            await store.open_run(run_id, report)
            if client is None:
                client = EbayOfficialClient(
                    client_id=settings.ebay_client_id, client_secret=settings.ebay_client_secret,
                    marketplace_id="EBAY_GB", timeout_seconds=20,
                    buyer_country="GB", buyer_postal_code=settings.ebay_origin_postcode)
            try:
                for card in cards:
                    if report["requests"] >= budget:
                        status, report["stop_reason"] = "INCOMPLETE", "DAILY_ALLOWANCE"
                        break
                    calls, outcome = await check_card(store, client, card, run_id, budget - report["requests"],
                                                      clock=clock, sleep=sleep)
                    report["requests"] += calls
                    report["cards"] += 1
                    report["outcomes"][outcome] = report["outcomes"].get(outcome, 0) + 1
                    await sleep(1.0)
            except EbayApiError as exc:
                status = "STOPPED"
                report.update(stop_reason="EBAY_PROVIDER_ERROR", provider_status=exc.status_code)
            except BackfillStop as exc:
                status = "STOPPED"
                report["stop_reason"] = exc.code
            except Exception as exc:  # the receipt below must still be written
                status = "FAILED"
                report.update(stop_reason="GRADED_ASKING_FAILED", error_class=type(exc).__name__)
            report["status"] = status
            await store.finish(run_id, status, report)
        finally:
            await connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", LOCK_NAME)
    log.warning("EBAY_GRADED_ASKING %s", json.dumps(report, sort_keys=True, default=str))
    return report
