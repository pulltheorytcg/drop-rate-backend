"""Daily social posting, step 1: decide what today's post is about and gather its evidence.

docs/DAILY_SOCIAL_POSTING.md (design) and docs/SOCIAL_DAILY_PLAN.md (this part). Nothing here
publishes, changes stock, prices, ownership or money. The result is one marketing job (the existing
``tcg.marketing_specialist_jobs``) whose input carries the post type, the evidence and, for card
posts, the exact catalogue/inventory records to picture.

* The weekly rota gives the post type for a date (Europe/London), configurable with one setting.
* Facts about our stock and prices come from the database only; news and know-how come from the
  research agent (``social_research_agent``), marked as found on the web.
* One plan per actor and date: the job id is derived from both, so a retry returns the same job id
  and input hash. A per-plan session lock means concurrent calls make one plan and at most one paid
  research call; the others answer IN_PROGRESS.
* Signed command ``POST /api/v1/automation/commands/social/daily/plan``; 404 unless
  ``TCG_SOCIAL_DAILY_PLAN_ENABLED`` is on (default off).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from . import social_research_agent as research_agent
from .language import clean_language
from .marketing_specialists import (
    CardRef, Evidence, JobInput, MODEL, ProviderFailure, StrictModel, digest,
)
from .settings import _failsafe_boolean, get_settings

log = logging.getLogger(__name__)

LONDON = ZoneInfo('Europe/London')
POST_TYPES = ('new_in_stock', 'weekly_movers', 'chase_card_spotlight', 'release_radar',
              'collector_know_how', 'community_question', 'behind_the_scenes')
# Monday first (docs/DAILY_SOCIAL_POSTING.md, "Weekly rota (default)").
DEFAULT_ROTA = ('new_in_stock', 'collector_know_how', 'weekly_movers', 'chase_card_spotlight',
                'release_radar', 'community_question', 'behind_the_scenes')
LABELS = {
    'new_in_stock': 'New in stock', 'weekly_movers': 'Weekly movers',
    'chase_card_spotlight': 'Chase card spotlight', 'release_radar': 'Release radar',
    'collector_know_how': 'Collector know-how', 'community_question': 'Community question',
    'behind_the_scenes': 'Behind the scenes',
}
JOB_NAMESPACE = UUID('5b0f8a8e-3c1e-4b7a-9d55-2a6f0f3d7c41')
REPEAT_DAYS = 14
NEW_STOCK_DAYS = 4
MAX_CARDS = 4
PAST_DAYS_ALLOWED = 1           # a new plan may be made for yesterday (a late run) ...
FUTURE_DAYS_ALLOWED = 7         # ... up to a week ahead; any date replays an existing plan
DAILY_JOB_LIMIT = 10            # the marketing specialists' own per-actor daily job allowance
STORE_ADDRESS_SECONDS = 15.0
PLAN_SECONDS = 110.0            # inside n8n's 120 s HTTP limit
STORE = 'https://droprate.co.uk/'
STORE_HOSTS = {'droprate.co.uk', 'www.droprate.co.uk'}
# Where a reviewer can see the same weekly-movers figures (the founder's own collection screen data).
MOVERS_SOURCE = 'https://app.droprate.co.uk/api/v1/inventory/intelligence'
AUDIT_ENTITY = 'SOCIAL_DAILY_PLAN'     # added to the audit table's check by 20261225120000_social_daily_plan_audit.sql

BRAND_CONTEXT = (
    "Drop Rate (droprate.co.uk) is a UK shop and community for people who collect trading cards, comics "
    "and related collectibles; its line is 'cards, community and culture'. A community question post asks "
    "followers for their own opinion or story. It states no facts about cards, prices, stock, pull rates "
    "or dates, so it needs no other source."
)
COMMUNITY_THEMES = (
    'Which card was your first big pull, and do you still have it?',
    'Raw or graded: how do you keep your best cards, and why?',
    'Japanese or English printings: which do you collect, and what made you choose?',
    'Which set from the last few years would you open one more box of?',
    'What is the one card you have been chasing the longest?',
    'Binder, toploader or slab: show us how your collection is stored.',
    'Which artist or illustrator would make you buy a card on sight?',
    'Sealed or opened: do you keep boxes sealed or rip them?',
)


# --- rota ------------------------------------------------------------------------------------

def rota() -> tuple[str, ...]:
    """Seven post types, Monday first, from ``TCG_SOCIAL_DAILY_ROTA`` (comma separated); a malformed
    value logs a warning and the default is used."""
    raw = os.getenv('TCG_SOCIAL_DAILY_ROTA', '').strip()
    if not raw:
        return DEFAULT_ROTA
    values = tuple(part.strip().lower() for part in raw.split(','))
    if len(values) != 7 or any(value not in POST_TYPES for value in values):
        log.warning('SETTING_INVALID_FALLBACK name=TCG_SOCIAL_DAILY_ROTA fallback=default')
        return DEFAULT_ROTA
    return values


def london_today(now: datetime) -> date:
    if now.tzinfo is None:
        raise ValueError('now needs a timezone')
    return now.astimezone(LONDON).date()


def post_type_for(plan_date: date) -> str:
    return rota()[plan_date.weekday()]


def plan_job_id(actor_user_id: UUID, plan_date: date) -> UUID:
    return uuid5(JOB_NAMESPACE, f'drop-rate-social-daily-plan:{actor_user_id}:{plan_date.isoformat()}')


def enabled() -> bool:
    return _failsafe_boolean('TCG_SOCIAL_DAILY_PLAN_ENABLED', False)


# --- what was used recently ------------------------------------------------------------------

@dataclass
class Recent:
    inventory_ids: set[str] = field(default_factory=set)
    catalogue_ids: set[str] = field(default_factory=set)
    urls: set[str] = field(default_factory=set)
    topics: list[str] = field(default_factory=list)


def recent_subjects(job_inputs: list[dict]) -> Recent:
    """Cards, web sources and topics of earlier daily-plan jobs (the caller reads the last 14 days)."""
    recent = Recent()
    for value in job_inputs:
        try:
            source = JobInput.model_validate(value)
        except (ValidationError, ValueError, TypeError):
            continue
        if source.post_type is None:
            continue
        recent.topics.append(source.topic)
        for ref in source.card_refs:
            recent.catalogue_ids.add(str(ref.catalogue_id))
            if ref.inventory_id:
                recent.inventory_ids.add(str(ref.inventory_id))
        for item in source.evidence:
            if item.origin == 'web_research':
                recent.urls.add(research_agent.normalise_url(str(item.url)) or str(item.url))
    return recent


# --- evidence builders -----------------------------------------------------------------------

@dataclass
class Built:
    topic: str
    evidence: list[Evidence]
    card_refs: list[CardRef] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)


def _text(value: Any) -> str:
    return ' '.join(str(value or '').split())


def _money(minor: int) -> str:
    return f'£{minor / 100:,.2f}'


def _day(value: Any) -> str:
    return value.astimezone(LONDON).strftime('%-d %b %Y') if isinstance(value, datetime) else _text(value)


def _card_words(row: dict) -> str:
    """Exact identity words from the catalogue row: name, number, set, language, variant, grade."""
    parts = [_text(row.get('name'))]
    if _text(row.get('card_number')):
        parts.append(_text(row['card_number']))
    words = ' '.join(parts)
    extras = [_text(row.get('set_name')), clean_language(row.get('language')) or '']
    if _text(row.get('variant')):
        extras.append(_text(row['variant']))
    grade = ' '.join(x for x in (_text(row.get('grading_company')), _text(row.get('grade'))) if x)
    if grade:
        extras.append(grade)
    return words + ' (' + ', '.join(x for x in extras if x) + ')'


def stock_rejection(row: dict, *, since: datetime) -> str | None:
    """Why a stock row may not be featured as new in stock, or None when it may.

    Only facts recorded in the database count (CLAUDE.md §8, §11): a live (non-test) Shopify link
    in PUBLISHED state, not sold, the item APPROVED and for sale, the link's owner the item's owner,
    a confirmed identity, the physical language equal to the catalogue printing's language, and the
    price synced to the store equal to the item's store price. Owner boundary: only stock held by
    Drop Rate's own (FOUNDER) owners; seller-held (CONSIGNOR) stock is not featured.
    """
    if row.get('sync_state') != 'PUBLISHED' or row.get('test_mode') is not False:
        return 'NOT_PUBLISHED'
    if row.get('sold_at') is not None or row.get('status') != 'APPROVED':
        return 'SOLD_OR_UNAVAILABLE'
    if row.get('sale_intent') != 'FOR_SALE':
        return 'NOT_FOR_SALE'
    if row.get('owner_type') != 'FOUNDER' or row.get('owner_active') is not True:
        return 'NOT_DROP_RATE_STOCK'
    if not row.get('link_owner_id') or str(row.get('link_owner_id')) != str(row.get('owner_id')):
        return 'OWNER_MISMATCH'
    if row.get('identity_confirmed') is not True:
        return 'IDENTITY_UNCONFIRMED'
    physical, printing = clean_language(row.get('language')), clean_language(row.get('catalogue_language'))
    if not physical or physical != printing:
        return 'LANGUAGE_MISMATCH'
    price = row.get('synced_price_minor')
    if type(price) is not int or price <= 0 or price != row.get('store_price_minor'):
        return 'PRICE_NOT_CONFIRMED'
    linked = row.get('linked_at')
    if not isinstance(linked, datetime) or linked < since:
        return 'NOT_NEW'
    if not _text(row.get('name')) or not row.get('shopify_product_gid'):
        return 'INCOMPLETE_RECORD'
    return None


def new_in_stock(rows: list[dict], addresses: dict[str, str], recent: Recent, *, now: datetime) -> Built:
    """Our own stock that became publicly listed in the last few days, newest first."""
    since = now - timedelta(days=NEW_STOCK_DAYS)
    dropped: dict[str, int] = {}
    evidence: list[Evidence] = []
    refs: list[CardRef] = []
    seen_printings: set[str] = set()
    names: list[str] = []

    def drop(reason: str):
        dropped[reason] = dropped.get(reason, 0) + 1

    ordered = sorted(rows, key=lambda r: (r.get('linked_at') or datetime.min.replace(tzinfo=timezone.utc), str(r.get('inventory_id'))), reverse=True)
    for row in ordered:
        reason = stock_rejection(row, since=since)
        if reason:
            drop(reason)
            continue
        url = addresses.get(str(row['shopify_product_gid']))
        if not url:
            drop('NO_VERIFIED_STORE_ADDRESS')
            continue
        inventory_id, catalogue_id = str(row['inventory_id']), str(row['catalogue_id'])
        if inventory_id in recent.inventory_ids or catalogue_id in recent.catalogue_ids:
            drop('FEATURED_IN_LAST_14_DAYS')
            continue
        if catalogue_id in seen_printings:
            drop('SAME_PRINTING')
            continue
        if len(evidence) >= MAX_CARDS:
            drop('OVER_LIMIT')
            continue
        seen_printings.add(catalogue_id)
        evidence_id = f'stock{len(evidence) + 1}'
        condition = _text(row.get('condition'))
        excerpt = (f"In stock at Drop Rate: {_card_words(row)}. Listed on droprate.co.uk at "
                   f"{_money(row['synced_price_minor'])}, first listed {_day(row['linked_at'])}."
                   + (f" Condition: {condition}." if condition else '')
                   + f" Item {_text(row.get('inventory_code'))}; one copy.")
        evidence.append(Evidence(id=evidence_id, url=url, observed_at=now, excerpt=excerpt[:6000],
                                 rights='owned', origin='own_data'))
        refs.append(CardRef(catalogue_id=row['catalogue_id'], inventory_id=row['inventory_id'], evidence_id=evidence_id))
        names.append(_text(row.get('name')))
    topic = ('New in stock: ' + ', '.join(names))[:500] if names else ''
    return Built(topic, evidence, refs, dropped)


def weekly_movers(ranked: dict, summary: dict, recent: Recent, *, now: datetime) -> Built:
    """The same weekly movers the app shows (``inventory_intelligence``), with dates and price kind."""
    dropped: dict[str, int] = {}
    evidence: list[Evidence] = []
    refs: list[CardRef] = []
    names: list[str] = []
    if summary.get('status') != 'READY':
        return Built('', [], [], {'MOVERS_' + _text(summary.get('status') or 'UNAVAILABLE'): 1})
    gainers, decliners = list(ranked.get('gainers') or []), list(ranked.get('decliners') or [])
    interleaved = [row for pair in zip(gainers, decliners) for row in pair]
    interleaved += gainers[len(decliners):] + decliners[len(gainers):]
    seen: set[str] = set()
    for row in interleaved:
        catalogue_id = str(row.get('catalogue_id') or '')
        current, prior = row.get('current_market_value_minor'), row.get('prior_market_value_minor')
        kind = row.get('comparison_kind')
        if (not catalogue_id or type(current) is not int or type(prior) is not int or prior <= 0
                or kind not in {'SOLD_MARKET', 'GUIDE_ESTIMATE'}
                or not isinstance(row.get('current_at'), datetime) or not isinstance(row.get('baseline_at'), datetime)):
            dropped['INCOMPLETE_MOVER'] = dropped.get('INCOMPLETE_MOVER', 0) + 1
            continue
        if catalogue_id in recent.catalogue_ids:
            dropped['FEATURED_IN_LAST_14_DAYS'] = dropped.get('FEATURED_IN_LAST_14_DAYS', 0) + 1
            continue
        if catalogue_id in seen or len(evidence) >= MAX_CARDS:
            dropped['OVER_LIMIT'] = dropped.get('OVER_LIMIT', 0) + 1
            continue
        seen.add(catalogue_id)
        basis = ('UK completed-sales market value (sold listings)' if kind == 'SOLD_MARKET'
                 else 'Cardmarket guide estimate (an asking-price guide, not completed sales)')
        evidence_id = f'mover{len(evidence) + 1}'
        excerpt = (f"Weekly movers, {_card_words(row)}: {basis} {_money(current)} on {_day(row['current_at'])}, "
                   f"against {_money(prior)} on {_day(row['baseline_at'])} ({row.get('change_pct'):+.2f}%). "
                   f"Shown in Drop Rate's own collection figures; the card may not be for sale.")
        evidence.append(Evidence(id=evidence_id, url=MOVERS_SOURCE, observed_at=now, excerpt=excerpt[:6000],
                                 rights='owned', origin='own_data'))
        refs.append(CardRef(catalogue_id=row['catalogue_id'], evidence_id=evidence_id))
        names.append(_text(row.get('name')))
    topic = ('Weekly movers: ' + ', '.join(names))[:500] if names else ''
    return Built(topic, evidence, refs, dropped)


def community_question(plan_date: date, recent: Recent, *, now: datetime) -> Built:
    """No outside facts are needed; one honest evidence item states the brand context."""
    used = ' '.join(recent.topics)
    start = plan_date.toordinal() % len(COMMUNITY_THEMES)
    themes = COMMUNITY_THEMES[start:] + COMMUNITY_THEMES[:start]
    theme = next((t for t in themes if t not in used), themes[0])
    evidence = [Evidence(id='brand', url=STORE, observed_at=now, excerpt=BRAND_CONTEXT, rights='owned', origin='own_data')]
    return Built(f'Community question: {theme}', evidence)


# --- shop addresses (read only) ---------------------------------------------------------------

PRODUCT_ADDRESS_QUERY = """
query DropRateSocialProductAddresses($ids: [ID!]!) {
  nodes(ids: $ids) { ... on Product { id handle status onlineStoreUrl } }
}
"""


def verified_address(node: Any) -> tuple[str, str] | None:
    """(product id, public address) when Shopify says the product is ACTIVE and on the online store
    at droprate.co.uk/products/<handle>. Anything else: None (fail closed)."""
    if not isinstance(node, dict) or node.get('status') != 'ACTIVE':
        return None
    handle, online = _text(node.get('handle')), node.get('onlineStoreUrl')
    if not handle or not isinstance(online, str) or not all(c.isalnum() or c == '-' for c in handle):
        return None
    try:
        parts = urlsplit(online)
    except ValueError:
        return None
    if parts.scheme != 'https' or (parts.hostname or '').casefold() not in STORE_HOSTS \
            or parts.path.rstrip('/') != f'/products/{handle}' or parts.username or parts.password:
        return None
    return str(node.get('id') or ''), f'{STORE}products/{handle}'


async def shopify_addresses(gids: list[str]) -> dict[str, str]:
    """Public product addresses read from Shopify (read only). Missing products are left out."""
    from .catalogue_library_links import shopify_client
    client = shopify_client()
    ids = list(dict.fromkeys(g for g in gids if g))[:50]
    if client is None or not ids:
        return {}
    async with client.session():
        data = await client.graphql(query=PRODUCT_ADDRESS_QUERY, variables={'ids': ids})
    out: dict[str, str] = {}
    for node in (data or {}).get('nodes') or []:
        found = verified_address(node)
        if found and found[0] in ids:
            out[found[0]] = found[1]
    return out


# --- the plan --------------------------------------------------------------------------------

class PlanStore(Protocol):
    def plan_lock(self, plan_date: date) -> Any: ...
    async def existing_job(self, job_id: UUID) -> dict | None: ...
    async def plan_record(self, job_id: UUID) -> dict | None: ...
    async def recent_job_inputs(self) -> list[dict]: ...
    async def new_stock_rows(self, since: datetime) -> list[dict]: ...
    async def movers(self) -> tuple[dict, dict]: ...
    async def games(self) -> list[str]: ...
    async def owner_material(self, plan_date: date) -> list[Evidence]: ...
    async def record_research(self, job_id: UUID, plan_date: date, post_type: str, limit: int) -> bool: ...
    async def finish_research(self, job_id: UUID, outcome: dict) -> None: ...
    async def create_plan_job(self, job_id: UUID, value: dict, input_hash: str, record: dict) -> dict | None: ...


DEFAULT_GAMES = ['One Piece', 'Pokémon', 'Dragon Ball', 'Lorcana', 'Magic: The Gathering', 'Football cards', 'Comics']


def _result(plan_date: date, state: str, *, reason: str = '', rota_type: str = '', post_type: str = '',
            fallback: str = '', job: dict | None = None, built: Built | None = None,
            replayed: bool = False, extra: dict | None = None) -> dict:
    out = {
        'plan_date': plan_date.isoformat(), 'state': state, 'reason': reason,
        'rota_post_type': rota_type, 'post_type': post_type, 'fallback_reason': fallback,
        'job_id': str(job['id']) if job else None, 'revision': job['revision'] if job else None,
        'expected_input_sha256': job['input_sha256'] if job else None,
        'evidence_count': len(built.evidence) if built else 0,
        'card_count': len(built.card_refs) if built else 0,
        'dropped': dict(sorted((built.dropped if built else {}).items())),
        'replayed': replayed, 'publishable': False, 'published': False,
    }
    out.update(extra or {})
    return out


def _replay(plan_date: date, job: dict, record: dict | None) -> dict:
    value = job['input'] if isinstance(job['input'], dict) else json.loads(job['input'])
    post_type = value.get('post_type') or ''
    record = record or {}
    return _result(plan_date, 'PLANNED', rota_type=record.get('rota_post_type') or post_type_for(plan_date),
                   post_type=post_type, fallback=record.get('fallback_reason') or '', job=job, replayed=True,
                   extra={'evidence_count': len(value.get('evidence') or []), 'card_count': len(value.get('card_refs') or [])})


async def plan_day(store: PlanStore, *, actor_user_id: UUID, plan_date: date, now: datetime,
                   addresses: Callable[[list[str]], Awaitable[dict[str, str]]] = shopify_addresses,
                   researcher: Any = None) -> dict:
    """Build the day's plan and create its marketing job, once. Returns identifiers and status only."""
    job_id = plan_job_id(actor_user_id, plan_date)
    if (job := await store.existing_job(job_id)) is not None:
        return _replay(plan_date, job, await store.plan_record(job_id))
    async with store.plan_lock(plan_date) as acquired:
        if not acquired:
            return _result(plan_date, 'IN_PROGRESS', reason='PLAN_ALREADY_RUNNING')
        if (job := await store.existing_job(job_id)) is not None:
            return _replay(plan_date, job, await store.plan_record(job_id))
        today = london_today(now)
        rota_type = post_type_for(plan_date)
        if not today - timedelta(days=PAST_DAYS_ALLOWED) <= plan_date <= today + timedelta(days=FUTURE_DAYS_ALLOWED):
            return _result(plan_date, 'BLOCKED', reason='PLAN_DATE_OUT_OF_RANGE', rota_type=rota_type)
        recent = recent_subjects(await store.recent_job_inputs())
        post_type, fallback, built = rota_type, '', None
        research_record: dict = {}

        if post_type == 'behind_the_scenes':
            material = await store.owner_material(plan_date)
            if material:
                built = Built(f"{LABELS[post_type]}: {plan_date.strftime('%-d %B %Y')}", material[:12])
            else:
                post_type, fallback = 'community_question', 'NO_OWNER_MATERIAL_FOR_BEHIND_THE_SCENES'
        elif post_type == 'new_in_stock':
            rows = await store.new_stock_rows(now - timedelta(days=NEW_STOCK_DAYS))
            gids = [str(r['shopify_product_gid']) for r in rows
                    if r.get('shopify_product_gid') and stock_rejection(r, since=now - timedelta(days=NEW_STOCK_DAYS)) is None]
            found: dict[str, str] = {}
            if gids:
                try:
                    found = await asyncio.wait_for(addresses(gids), timeout=STORE_ADDRESS_SECONDS)
                except Exception as exc:  # any store read failure: no address is trusted
                    log.warning('SOCIAL_PLAN_STORE_ADDRESS_UNAVAILABLE error_type=%s', type(exc).__name__)
                    found = {}
            built = new_in_stock(rows, found, recent, now=now)
            if not built.evidence:
                post_type, fallback = 'community_question', 'NO_ELIGIBLE_NEW_STOCK'
        elif post_type == 'weekly_movers':
            ranked, summary = await store.movers()
            built = weekly_movers(ranked, summary, recent, now=now)
            if not built.evidence:
                post_type, fallback = 'community_question', 'NO_WEEKLY_MOVERS'
        elif post_type in research_agent.RESEARCH_POST_TYPES:
            if not research_agent.enabled():
                post_type, fallback = 'community_question', 'RESEARCH_DISABLED'
            elif researcher is None:
                return _result(plan_date, 'BLOCKED', reason='RESEARCH_CREDENTIAL_MISSING', rota_type=rota_type, post_type=post_type)
            else:
                if not await store.record_research(job_id, plan_date, post_type, research_agent.daily_limit()):
                    return _result(plan_date, 'BLOCKED', reason='RESEARCH_DAILY_LIMIT', rota_type=rota_type, post_type=post_type)
                games = (await store.games()) or DEFAULT_GAMES
                try:
                    found_research = await researcher.research(post_type, plan_date, games, avoid_topics=recent.topics,
                                                               recent_urls=recent.urls, now=now)
                except ProviderFailure as exc:
                    state = 'UNKNOWN' if exc.unknown else 'BLOCKED'
                    await store.finish_research(job_id, {'state': state, 'reason': exc.code})
                    return _result(plan_date, state, reason=exc.code, rota_type=rota_type, post_type=post_type)
                research_record = {'state': found_research.state, 'reason': found_research.reason,
                                   'sources': len(found_research.evidence), 'dropped': found_research.dropped,
                                   'search_errors': found_research.search_errors, 'usage': found_research.usage}
                await store.finish_research(job_id, research_record)
                if found_research.state != 'READY':
                    built = Built('', [], [], found_research.dropped)
                    return _result(plan_date, 'BLOCKED', reason=found_research.reason, rota_type=rota_type,
                                   post_type=post_type, built=built)
                headline = found_research.headline or plan_date.strftime('%-d %B %Y')
                built = Built(f'{LABELS[post_type]}: {headline}'[:500], found_research.evidence, [], found_research.dropped)

        if post_type == 'community_question':
            dropped = built.dropped if built else {}
            built = community_question(plan_date, recent, now=now)
            built.dropped = dropped
        source = JobInput(topic=built.topic, evidence=built.evidence, post_type=post_type, card_refs=built.card_refs)
        value = source.model_dump(mode='json')
        input_hash = digest(value)
        record = {'plan_date': plan_date.isoformat(), 'rota_post_type': rota_type, 'post_type': post_type,
                  'fallback_reason': fallback, 'evidence_count': len(built.evidence),
                  'card_count': len(built.card_refs), 'dropped': built.dropped}
        job = await store.create_plan_job(job_id, value, input_hash, record)
        if job is None:
            return _result(plan_date, 'BLOCKED', reason='MARKETING_DAILY_JOB_LIMIT', rota_type=rota_type,
                           post_type=post_type, fallback=fallback, built=built)
        if job['input_sha256'] != input_hash:
            return _replay(plan_date, job, await store.plan_record(job_id))
        return _result(plan_date, 'PLANNED', rota_type=rota_type, post_type=post_type, fallback=fallback,
                       job=job, built=built)


# --- PostgreSQL store ------------------------------------------------------------------------

NEW_STOCK_SQL = """
select i.id as inventory_id,i.catalogue_id,i.inventory_code,i.owner_id,i.status,i.sale_intent,
 i.identity_confirmed,i.language,i.condition,i.grading_company,i.grade,i.store_price_minor,
 p.language as catalogue_language,p.product_type,p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,
 o.owner_type,o.active as owner_active,
 l.owner_id as link_owner_id,l.sync_state,l.test_mode,l.sold_at,l.synced_price_minor,l.shopify_product_gid,l.linked_at
from tcg.shopify_inventory_links l
join tcg.inventory_items i on i.id=l.inventory_id
join tcg.owners o on o.id=i.owner_id
join tcg.catalogue_products p on p.id=i.catalogue_id
where l.sync_state='PUBLISHED' and not l.test_mode and l.sold_at is null and l.owner_id=i.owner_id
  and i.status='APPROVED' and i.sale_intent='FOR_SALE' and o.active and o.owner_type='FOUNDER'
  and l.linked_at >= $1
order by l.linked_at desc,i.id
limit 60
"""

GAMES_SQL = """
select btrim(p.game) as game,count(*)::int as items
from tcg.shopify_inventory_links l
join tcg.inventory_items i on i.id=l.inventory_id
join tcg.catalogue_products p on p.id=i.catalogue_id
where l.sync_state='PUBLISHED' and not l.test_mode and l.sold_at is null and nullif(btrim(p.game),'') is not null
group by 1 order by 2 desc,1 limit 10
"""

RECENT_JOBS_SQL = """
select input from tcg.marketing_specialist_jobs
where created_by=$1 and created_at >= now()-make_interval(days => $2::int) and input ? 'post_type'
order by created_at desc limit 40
"""

AUDIT_SQL = """
insert into tcg.marketplace_audit_events(owner_id,actor_user_id,action,entity_type,entity_id,old_values,new_values,notes)
values($1,$2,$3,$4,$5,null,$6::jsonb,'')
"""

RESEARCH_COUNT_SQL = """
select count(*) from tcg.marketplace_audit_events
where actor_user_id=$1 and entity_type=$2 and action='SOCIAL_RESEARCH_REQUESTED'
  and created_at >= date_trunc('day', now() at time zone 'UTC') at time zone 'UTC'
"""

PLAN_RECORD_SQL = """
select new_values from tcg.marketplace_audit_events
where actor_user_id=$1 and entity_type=$2 and entity_id=$3 and action='SOCIAL_PLAN_CREATED'
order by created_at limit 1
"""


class PostgresPlanStore:
    """Every read and write runs as the signed actor, re-checked as an active platform admin."""

    def __init__(self, pool, actor_user_id: UUID, request_id: str):
        self.pool, self.actor, self.request_id = pool, actor_user_id, request_id

    @asynccontextmanager
    async def connection(self):
        from .access_control import require_platform_admin
        from .db import user_connection
        async with user_connection(self.pool, self.actor, self.request_id) as connection:
            await require_platform_admin(connection)
            yield connection

    @asynccontextmanager
    async def plan_lock(self, plan_date: date) -> AsyncIterator[bool]:
        # A session lock on its own connection, held while the plan (and any research call) runs.
        # It is released when the connection closes, so a lost worker leaves nothing stale.
        from .db import acquire_connection
        key = f'social-daily-plan:{self.actor}:{plan_date.isoformat()}'
        async with acquire_connection(self.pool) as lock:
            acquired = await lock.fetchval('select pg_try_advisory_lock(hashtextextended($1,0))', key)
            try:
                yield bool(acquired)
            finally:
                if acquired:
                    await lock.fetchval('select pg_advisory_unlock(hashtextextended($1,0))', key)

    async def existing_job(self, job_id: UUID) -> dict | None:
        async with self.connection() as connection:
            row = await connection.fetchrow(
                'select * from tcg.marketing_specialist_jobs where id=$1 and revision=1 and created_by=$2',
                job_id, self.actor)
        return dict(row) if row else None

    async def plan_record(self, job_id: UUID) -> dict | None:
        async with self.connection() as connection:
            value = await connection.fetchval(PLAN_RECORD_SQL, self.actor, AUDIT_ENTITY, job_id)
        if isinstance(value, str):
            value = json.loads(value)
        return value if isinstance(value, dict) else None

    async def recent_job_inputs(self) -> list[dict]:
        async with self.connection() as connection:
            rows = await connection.fetch(RECENT_JOBS_SQL, self.actor, REPEAT_DAYS)
        return [row['input'] if isinstance(row['input'], dict) else json.loads(row['input']) for row in rows]

    async def new_stock_rows(self, since: datetime) -> list[dict]:
        async with self.connection() as connection:
            return [dict(row) for row in await connection.fetch(NEW_STOCK_SQL, since)]

    async def movers(self) -> tuple[dict, dict]:
        from .inventory_intelligence import rank_weekly_movers
        from .inventory_market_movers import shared_weekly_movers
        from .inventory_reference_values import reference_portfolio
        from .ownership import current_owner
        async with self.connection() as connection:
            owner = await current_owner(connection)
            shared = await reference_portfolio(connection, [owner['id']])
            movement = await shared_weekly_movers(connection, shared, window_days=7)
        return rank_weekly_movers(movement['movers'], limit=5), movement['summary']

    async def games(self) -> list[str]:
        async with self.connection() as connection:
            return [row['game'] for row in await connection.fetch(GAMES_SQL)]

    async def owner_material(self, plan_date: date) -> list[Evidence]:
        # No way for the owner to supply behind-the-scenes material exists yet (docs/SOCIAL_DAILY_PLAN.md).
        return []

    async def _audit(self, connection, action: str, job_id: UUID, values: dict) -> None:
        from .ownership import current_owner
        owner = await current_owner(connection)
        await connection.execute(AUDIT_SQL, owner['id'], self.actor, action, AUDIT_ENTITY, job_id,
                                 json.dumps(values, sort_keys=True))

    async def record_research(self, job_id: UUID, plan_date: date, post_type: str, limit: int) -> bool:
        async with self.connection() as connection:
            await connection.execute("select pg_advisory_xact_lock(hashtextextended('social-research:' || $1, 0))", str(self.actor))
            if await connection.fetchval(RESEARCH_COUNT_SQL, self.actor, AUDIT_ENTITY) >= limit:
                return False
            await self._audit(connection, 'SOCIAL_RESEARCH_REQUESTED', job_id, {
                'plan_date': plan_date.isoformat(), 'post_type': post_type, 'model': MODEL,
                'prompt_version': research_agent.PROMPT_VERSION})
            return True

    async def finish_research(self, job_id: UUID, outcome: dict) -> None:
        async with self.connection() as connection:
            await self._audit(connection, 'SOCIAL_RESEARCH_FINISHED', job_id, outcome)

    async def create_plan_job(self, job_id: UUID, value: dict, input_hash: str, record: dict) -> dict | None:
        async with self.connection() as connection:
            # The same per-actor lock and allowance as marketing job creation.
            await connection.execute("select pg_advisory_xact_lock(hashtextextended('marketing:' || $1, 0))", str(self.actor))
            old = await connection.fetchrow('select * from tcg.marketing_specialist_jobs where id=$1 and revision=1', job_id)
            if old:
                if str(old['created_by']) != str(self.actor):
                    raise HTTPException(409, 'Plan job id unavailable')
                return dict(old)
            count = await connection.fetchval(
                "select count(*) from tcg.marketing_specialist_jobs where created_by=$1 and created_at >= date_trunc('day', now() at time zone 'UTC') at time zone 'UTC'",
                self.actor)
            if count >= DAILY_JOB_LIMIT:
                return None
            row = await connection.fetchrow(
                'insert into tcg.marketing_specialist_jobs(id,revision,created_by,input,input_sha256) values($1,1,$2,$3::jsonb,$4) on conflict do nothing returning *',
                job_id, self.actor, value, input_hash)
            if not row:
                raise HTTPException(409, 'Plan job id unavailable')
            await self._audit(connection, 'SOCIAL_PLAN_CREATED', job_id, {**record, 'job_id': str(job_id)})
            return dict(row)


# --- signed command --------------------------------------------------------------------------

router = APIRouter(prefix='/social/daily', tags=['social-daily-plan'])


class PlanCommand(StrictModel):
    actor_user_id: UUID
    plan_date: date | None = None


@router.post('/plan')
async def plan_command(request: Request):
    from .marketing_specialist_api import verified
    command = await verified(request, PlanCommand)
    if not enabled():
        raise HTTPException(404, 'Not found')
    pool = request.app.state.db_pool
    if getattr(pool, 'get_max_size', lambda: 2)() < 2:
        raise HTTPException(503, 'The daily plan needs a database pool of at least two connections')
    now = datetime.now(timezone.utc)
    plan_date = command.plan_date or london_today(now)
    key = get_settings().anthropic_api_key
    researcher = research_agent.ResearchAgent(key) if key else None
    store = PostgresPlanStore(pool, command.actor_user_id, request.state.request_id)
    try:
        result = await asyncio.wait_for(
            plan_day(store, actor_user_id=command.actor_user_id, plan_date=plan_date, now=now, researcher=researcher),
            timeout=PLAN_SECONDS)
    except asyncio.TimeoutError:
        raise HTTPException(504, {'state': 'UNKNOWN', 'reason': 'PLAN_TIME_LIMIT', 'retryable': False}) from None
    return {'actor_user_id': str(command.actor_user_id), **result}
