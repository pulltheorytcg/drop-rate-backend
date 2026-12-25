"""Daily social plan: rota, evidence builders, repeat avoidance, idempotency, races, switch, actor."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import automation_commands, db
from app import marketing_specialist_api as marketing_api
from app import social_daily_plan as plan
from app import social_research_agent as ra
from app.marketing_specialists import Evidence, JobInput, ProviderFailure, build_context, digest

NOW = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)      # Monday 21 Dec 2026
MONDAY = date(2026, 12, 21)
ACTOR = UUID('00000000-0000-4000-8000-000000000002')
FOUNDER_OWNER = uuid4()
SELLER_OWNER = uuid4()
GID = 'gid://shopify/Product/{}'


def stock(n, **changes):
    row = {
        'inventory_id': UUID(int=1000 + n), 'catalogue_id': UUID(int=2000 + n), 'inventory_code': f'DR-{n:04d}',
        'owner_id': FOUNDER_OWNER, 'link_owner_id': FOUNDER_OWNER, 'owner_type': 'FOUNDER', 'owner_active': True,
        'status': 'APPROVED', 'sale_intent': 'FOR_SALE', 'identity_confirmed': True,
        'language': 'Japanese', 'catalogue_language': 'Japanese', 'condition': 'Near Mint',
        'grading_company': None, 'grade': None, 'store_price_minor': 1250, 'synced_price_minor': 1250,
        'product_type': 'CARD', 'game': 'One Piece', 'name': f'Monkey.D.Luffy {n}', 'set_name': 'OP-09 Emperors in the New World',
        'card_number': f'OP09-{n:03d}', 'variant': 'Parallel', 'rarity': 'SEC',
        'sync_state': 'PUBLISHED', 'test_mode': False, 'sold_at': None,
        'shopify_product_gid': GID.format(n), 'linked_at': NOW - timedelta(hours=n),
    }
    row.update(changes)
    return row


def addresses_for(rows):
    return {r['shopify_product_gid']: f"https://droprate.co.uk/products/card-{r['inventory_code'].lower()}" for r in rows}


def mover(n, pct, kind='SOLD_MARKET', **changes):
    row = {'catalogue_id': UUID(int=3000 + n), 'inventory_id': UUID(int=4000 + n), 'name': f'Charizard ex {n}',
           'card_number': f'{n:03d}/165', 'set_name': 'Scarlet & Violet 151', 'language': 'English', 'variant': '',
           'grading_company': 'PSA', 'grade': '10', 'current_market_value_minor': 10000 + int(pct * 100),
           'prior_market_value_minor': 10000, 'change_pct': pct, 'comparison_kind': kind,
           'current_at': NOW - timedelta(days=1), 'baseline_at': NOW - timedelta(days=8)}
    row.update(changes)
    return row


# --- rota --------------------------------------------------------------------------------------

def test_default_rota_across_a_week(monkeypatch):
    monkeypatch.delenv('TCG_SOCIAL_DAILY_ROTA', raising=False)
    week = [plan.post_type_for(MONDAY + timedelta(days=i)) for i in range(7)]
    assert week == ['new_in_stock', 'collector_know_how', 'weekly_movers', 'chase_card_spotlight',
                    'release_radar', 'community_question', 'behind_the_scenes']
    assert plan.post_type_for(MONDAY + timedelta(days=7)) == 'new_in_stock'


def test_rota_setting_and_invalid_value(monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_DAILY_ROTA', ','.join(['weekly_movers'] * 7))
    assert plan.post_type_for(MONDAY) == 'weekly_movers'
    monkeypatch.setenv('TCG_SOCIAL_DAILY_ROTA', 'weekly_movers,publish_now,a,b,c,d,e')
    assert plan.rota() == plan.DEFAULT_ROTA
    monkeypatch.setenv('TCG_SOCIAL_DAILY_ROTA', 'weekly_movers')
    assert plan.rota() == plan.DEFAULT_ROTA


def test_london_date_across_clock_changes():
    # Clocks go forward 01:00 UTC Sunday 28 March 2027: 23:30 UTC that day is already Monday in London.
    assert plan.london_today(datetime(2027, 3, 28, 0, 30, tzinfo=timezone.utc)) == date(2027, 3, 28)
    assert plan.london_today(datetime(2027, 3, 28, 23, 30, tzinfo=timezone.utc)) == date(2027, 3, 29)
    assert plan.post_type_for(plan.london_today(datetime(2027, 3, 28, 23, 30, tzinfo=timezone.utc))) == 'new_in_stock'
    # Clocks go back 01:00 UTC Sunday 31 October 2027 (GMT after): 23:30 UTC stays Sunday.
    assert plan.london_today(datetime(2027, 10, 30, 23, 30, tzinfo=timezone.utc)) == date(2027, 10, 31)
    assert plan.london_today(datetime(2027, 10, 31, 23, 30, tzinfo=timezone.utc)) == date(2027, 10, 31)
    with pytest.raises(ValueError):
        plan.london_today(datetime(2027, 1, 1))


def test_plan_job_id_is_per_actor_and_date():
    assert plan.plan_job_id(ACTOR, MONDAY) == plan.plan_job_id(ACTOR, MONDAY)
    assert plan.plan_job_id(ACTOR, MONDAY) != plan.plan_job_id(ACTOR, MONDAY + timedelta(days=1))
    assert plan.plan_job_id(ACTOR, MONDAY) != plan.plan_job_id(uuid4(), MONDAY)


# --- new in stock ------------------------------------------------------------------------------

@pytest.mark.parametrize('changes,reason', [
    ({'sync_state': 'DRAFT'}, 'NOT_PUBLISHED'),
    ({'test_mode': True}, 'NOT_PUBLISHED'),
    ({'sold_at': NOW}, 'SOLD_OR_UNAVAILABLE'),
    ({'status': 'SOLD'}, 'SOLD_OR_UNAVAILABLE'),
    ({'status': 'RESERVED'}, 'SOLD_OR_UNAVAILABLE'),
    ({'sale_intent': 'KEEP'}, 'NOT_FOR_SALE'),
    ({'owner_type': 'CONSIGNOR', 'owner_id': SELLER_OWNER, 'link_owner_id': SELLER_OWNER}, 'NOT_DROP_RATE_STOCK'),
    ({'owner_active': False}, 'NOT_DROP_RATE_STOCK'),
    ({'link_owner_id': SELLER_OWNER}, 'OWNER_MISMATCH'),
    ({'identity_confirmed': False}, 'IDENTITY_UNCONFIRMED'),
    ({'language': 'English'}, 'LANGUAGE_MISMATCH'),
    ({'language': None}, 'LANGUAGE_MISMATCH'),
    ({'synced_price_minor': 999}, 'PRICE_NOT_CONFIRMED'),
    ({'synced_price_minor': 0, 'store_price_minor': 0}, 'PRICE_NOT_CONFIRMED'),
    ({'linked_at': NOW - timedelta(days=10)}, 'NOT_NEW'),
])
def test_stock_rows_that_may_not_be_featured(changes, reason):
    assert plan.stock_rejection(stock(1, **changes), since=NOW - timedelta(days=4)) == reason


def test_new_in_stock_uses_only_published_available_own_stock():
    rows = [stock(1), stock(2, sold_at=NOW), stock(3, sync_state='DRAFT'),
            stock(4, owner_type='CONSIGNOR', owner_id=SELLER_OWNER, link_owner_id=SELLER_OWNER),
            stock(5, language='English'), stock(6, catalogue_id=UUID(int=2001)), stock(7), stock(8)]
    found = addresses_for(rows)
    del found[GID.format(8)]          # the shop did not confirm this one's public address
    built = plan.new_in_stock(rows, found, plan.Recent(), now=NOW)
    assert [str(e.url) for e in built.evidence] == ['https://droprate.co.uk/products/card-dr-0001',
                                                    'https://droprate.co.uk/products/card-dr-0007']
    assert [e.id for e in built.evidence] == ['stock1', 'stock2']
    assert all(e.rights == 'owned' and e.origin == 'own_data' for e in built.evidence)
    first = built.evidence[0].excerpt
    assert 'Monkey.D.Luffy 1 OP09-001 (OP-09 Emperors in the New World, Japanese, Parallel)' in first
    assert '£12.50' in first and 'DR-0001' in first
    assert [(str(r.inventory_id), r.evidence_id) for r in built.card_refs] == [
        (str(UUID(int=1001)), 'stock1'), (str(UUID(int=1007)), 'stock2')]
    assert built.dropped == {'SOLD_OR_UNAVAILABLE': 1, 'NOT_PUBLISHED': 1, 'NOT_DROP_RATE_STOCK': 1,
                             'LANGUAGE_MISMATCH': 1, 'SAME_PRINTING': 1, 'NO_VERIFIED_STORE_ADDRESS': 1}
    assert built.topic == 'New in stock: Monkey.D.Luffy 1, Monkey.D.Luffy 7'


def test_new_in_stock_graded_words_and_limit():
    rows = [stock(n, grading_company='PSA', grade='10') for n in range(1, 7)]
    built = plan.new_in_stock(rows, addresses_for(rows), plan.Recent(), now=NOW)
    assert len(built.evidence) == plan.MAX_CARDS and built.dropped == {'OVER_LIMIT': 2}
    assert 'PSA 10' in built.evidence[0].excerpt


def test_new_in_stock_avoids_cards_featured_in_last_14_days():
    rows = [stock(1), stock(2), stock(3)]
    recent = plan.Recent(inventory_ids={str(UUID(int=1001))}, catalogue_ids={str(UUID(int=2002))})
    built = plan.new_in_stock(rows, addresses_for(rows), recent, now=NOW)
    assert [str(r.catalogue_id) for r in built.card_refs] == [str(UUID(int=2003))]
    assert built.dropped == {'FEATURED_IN_LAST_14_DAYS': 2}


@pytest.mark.parametrize('node,ok', [
    ({'id': GID.format(1), 'handle': 'luffy-op09', 'status': 'ACTIVE', 'onlineStoreUrl': 'https://droprate.co.uk/products/luffy-op09'}, True),
    ({'id': GID.format(1), 'handle': 'luffy-op09', 'status': 'ACTIVE', 'onlineStoreUrl': 'https://www.droprate.co.uk/products/luffy-op09'}, True),
    ({'id': GID.format(1), 'handle': 'luffy-op09', 'status': 'DRAFT', 'onlineStoreUrl': 'https://droprate.co.uk/products/luffy-op09'}, False),
    ({'id': GID.format(1), 'handle': 'luffy-op09', 'status': 'ACTIVE', 'onlineStoreUrl': None}, False),
    ({'id': GID.format(1), 'handle': 'luffy-op09', 'status': 'ACTIVE', 'onlineStoreUrl': 'http://droprate.co.uk/products/luffy-op09'}, False),
    ({'id': GID.format(1), 'handle': 'luffy-op09', 'status': 'ACTIVE', 'onlineStoreUrl': 'https://evil.example.com/products/luffy-op09'}, False),
    ({'id': GID.format(1), 'handle': 'luffy-op09', 'status': 'ACTIVE', 'onlineStoreUrl': 'https://droprate.co.uk/products/other'}, False),
    ({'id': GID.format(1), 'handle': '../x', 'status': 'ACTIVE', 'onlineStoreUrl': 'https://droprate.co.uk/products/../x'}, False),
    (None, False),
])
def test_store_address_is_verified_or_dropped(node, ok):
    found = plan.verified_address(node)
    assert (found == (GID.format(1), 'https://droprate.co.uk/products/luffy-op09')) is ok


# --- weekly movers -----------------------------------------------------------------------------

def test_weekly_movers_carry_dates_and_price_kind():
    ranked = {'gainers': [mover(1, 12.5), mover(2, 4.0, kind='GUIDE_ESTIMATE')], 'decliners': [mover(3, -8.25)]}
    built = plan.weekly_movers(ranked, {'status': 'READY'}, plan.Recent(), now=NOW)
    assert [e.id for e in built.evidence] == ['mover1', 'mover2', 'mover3']
    sold, decline, guide = (e.excerpt for e in built.evidence)
    assert 'UK completed-sales market value' in sold and '£112.50 on 20 Dec 2026' in sold
    assert 'against £100.00 on 13 Dec 2026 (+12.50%)' in sold and 'PSA 10' in sold
    assert '(-8.25%)' in decline
    assert 'Cardmarket guide estimate (an asking-price guide, not completed sales)' in guide
    assert all(e.rights == 'owned' and e.origin == 'own_data' and str(e.url) == plan.MOVERS_SOURCE for e in built.evidence)
    assert all(r.inventory_id is None for r in built.card_refs)


def test_weekly_movers_never_invent_a_figure():
    ranked = {'gainers': [mover(1, 5.0, prior_market_value_minor=None), mover(2, 5.0, comparison_kind='CATALOGUE_ONLY'),
                          mover(3, 5.0, current_at='yesterday'), mover(4, 5.0)], 'decliners': []}
    built = plan.weekly_movers(ranked, {'status': 'READY'}, plan.Recent(catalogue_ids={str(UUID(int=3004))}), now=NOW)
    assert built.evidence == [] and built.dropped == {'INCOMPLETE_MOVER': 3, 'FEATURED_IN_LAST_14_DAYS': 1}
    waiting = plan.weekly_movers({'gainers': [mover(1, 5.0)], 'decliners': []}, {'status': 'WAITING_FOR_HISTORY'}, plan.Recent(), now=NOW)
    assert waiting.evidence == [] and waiting.dropped == {'MOVERS_WAITING_FOR_HISTORY': 1}


def test_community_question_is_honest_and_rotates():
    built = plan.community_question(date(2026, 12, 26), plan.Recent(), now=NOW)
    [item] = built.evidence
    assert item.id == 'brand' and str(item.url) == 'https://droprate.co.uk/' and item.rights == 'owned'
    assert 'states no facts about cards, prices, stock' in item.excerpt
    again = plan.community_question(date(2026, 12, 26), plan.Recent(topics=[built.topic]), now=NOW)
    assert again.topic != built.topic


def test_recent_subjects_read_only_daily_plan_jobs():
    planned = JobInput(topic='Release radar: OP15', post_type='release_radar', evidence=[
        Evidence(id='web1', url='https://en.onepiece-cardgame.com/a', observed_at=NOW, excerpt='x', origin='web_research')]).model_dump(mode='json')
    card = JobInput(topic='New in stock: Luffy', post_type='new_in_stock', evidence=[
        Evidence(id='stock1', url='https://droprate.co.uk/products/a', observed_at=NOW, excerpt='x', rights='owned', origin='own_data')],
        card_refs=[{'catalogue_id': UUID(int=2001), 'inventory_id': UUID(int=1001), 'evidence_id': 'stock1'}]).model_dump(mode='json')
    other = JobInput(topic='Manual marketing job').model_dump(mode='json')
    recent = plan.recent_subjects([planned, card, other, {'broken': True}])
    assert recent.topics == ['Release radar: OP15', 'New in stock: Luffy']
    assert recent.urls == {'https://en.onepiece-cardgame.com/a'}
    assert recent.catalogue_ids == {str(UUID(int=2001))} and recent.inventory_ids == {str(UUID(int=1001))}


# --- the plan, with an in-memory store ---------------------------------------------------------

class MemoryStore:
    """Test double. Production is PostgresPlanStore (session advisory lock, PostgreSQL rows)."""

    def __init__(self, *, rows=(), movers=None, recent=(), job_limit_reached=False, research_limit=3):
        self.jobs, self.records, self.audit = {}, {}, []
        self.rows, self.recent = list(rows), list(recent)
        self.mover_data = movers or ({'gainers': [], 'decliners': []}, {'status': 'NO_CHANGE'})
        self.job_limit_reached, self.research_limit = job_limit_reached, research_limit
        self.locks: set = set()

    @asynccontextmanager
    async def plan_lock(self, plan_date):
        if plan_date in self.locks:
            yield False
            return
        self.locks.add(plan_date)
        try:
            yield True
        finally:
            self.locks.discard(plan_date)

    async def existing_job(self, job_id):
        await asyncio.sleep(0)
        return deepcopy(self.jobs.get(job_id))

    async def plan_record(self, job_id):
        return deepcopy(self.records.get(job_id))

    async def recent_job_inputs(self):
        return deepcopy(self.recent)

    async def new_stock_rows(self, since):
        await asyncio.sleep(0.01)
        return deepcopy(self.rows)

    async def movers(self):
        return deepcopy(self.mover_data)

    async def games(self):
        return ['One Piece', 'Pokémon']

    async def owner_material(self, plan_date):
        return []

    async def record_research(self, job_id, plan_date, post_type, limit):
        count = sum(1 for a in self.audit if a[0] == 'SOCIAL_RESEARCH_REQUESTED')
        if count >= min(limit, self.research_limit):
            return False
        self.audit.append(('SOCIAL_RESEARCH_REQUESTED', job_id, post_type))
        return True

    async def finish_research(self, job_id, outcome):
        self.audit.append(('SOCIAL_RESEARCH_FINISHED', job_id, outcome))

    async def create_plan_job(self, job_id, value, input_hash, record):
        if job_id in self.jobs:
            return deepcopy(self.jobs[job_id])
        if self.job_limit_reached:
            return None
        self.jobs[job_id] = {'id': job_id, 'revision': 1, 'created_by': ACTOR, 'input': value, 'input_sha256': input_hash}
        self.records[job_id] = record
        self.audit.append(('SOCIAL_PLAN_CREATED', job_id, record))
        return deepcopy(self.jobs[job_id])


class FakeResearcher:
    def __init__(self, result=None, error=None):
        self.calls, self.result, self.error = [], result, error

    async def research(self, post_type, plan_date, games, *, avoid_topics=(), recent_urls=frozenset(), now=None):
        self.calls.append((post_type, plan_date, list(games), list(avoid_topics), set(recent_urls)))
        await asyncio.sleep(0.01)
        if self.error:
            raise self.error
        return self.result or ra.ResearchResult('READY', '', 'OP15 dated for February', [
            Evidence(id='web1', url='https://en.onepiece-cardgame.com/topics/op15.php', observed_at=NOW,
                     excerpt='The page says OP15 releases in February.', origin='web_research')])


async def no_addresses(gids):
    raise AssertionError('no store read expected')


def run_plan(store, plan_date=MONDAY, **kw):
    kw.setdefault('addresses', no_addresses)
    return plan.plan_day(store, actor_user_id=ACTOR, plan_date=plan_date, now=NOW, **kw)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ('TCG_SOCIAL_DAILY_ROTA', 'TCG_SOCIAL_RESEARCH_ENABLED', 'TCG_SOCIAL_DAILY_PLAN_ENABLED',
                 'TCG_SOCIAL_RESEARCH_ALLOWED_DOMAINS', 'TCG_SOCIAL_RESEARCH_BLOCKED_DOMAINS'):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
async def test_new_in_stock_plan_creates_one_job_with_card_refs():
    rows = [stock(1), stock(2)]
    calls = []

    async def addresses(gids):
        calls.append(gids)
        return addresses_for(rows)

    store = MemoryStore(rows=rows)
    result = await run_plan(store, addresses=addresses)
    assert result['state'] == 'PLANNED' and result['post_type'] == result['rota_post_type'] == 'new_in_stock'
    assert result['job_id'] == str(plan.plan_job_id(ACTOR, MONDAY)) and result['card_count'] == 2
    assert result['publishable'] is result['published'] is False and not result['replayed']
    job = store.jobs[UUID(result['job_id'])]
    source = JobInput.model_validate(job['input'])
    assert digest(source.model_dump(mode='json')) == result['expected_input_sha256'] == job['input_sha256']
    assert source.post_type == 'new_in_stock' and len(source.card_refs) == 2
    assert calls == [[GID.format(1), GID.format(2)]]
    context = build_context('copywriting', source, {})
    assert context['post_type'] == 'new_in_stock' and len(context['card_refs']) == 2
    assert context['evidence'][0]['origin'] == 'own_data'
    assert set(result) >= {'job_id', 'expected_input_sha256', 'state', 'post_type'} and 'evidence' not in result


@pytest.mark.asyncio
async def test_retry_returns_same_job_and_hash_even_when_data_changed():
    rows = [stock(1)]
    store = MemoryStore(rows=rows)

    async def addresses(gids):
        return addresses_for(store.rows)

    first = await run_plan(store, addresses=addresses)
    store.rows = [stock(1), stock(2)]
    again = await run_plan(store, addresses=no_addresses)
    assert again['replayed'] and again['job_id'] == first['job_id']
    assert again['expected_input_sha256'] == first['expected_input_sha256'] and again['card_count'] == 1
    assert len(store.jobs) == 1 and sum(a[0] == 'SOCIAL_PLAN_CREATED' for a in store.audit) == 1


@pytest.mark.asyncio
async def test_eight_way_race_makes_one_plan():
    rows = [stock(1)]
    store = MemoryStore(rows=rows)

    async def addresses(gids):
        await asyncio.sleep(0.02)
        return addresses_for(rows)

    results = await asyncio.gather(*(run_plan(store, addresses=addresses) for _ in range(8)))
    planned = [r for r in results if r['state'] == 'PLANNED']
    assert len(store.jobs) == 1 and planned
    assert {r['job_id'] for r in planned} == {str(plan.plan_job_id(ACTOR, MONDAY))}
    assert sum(not r['replayed'] for r in planned) == 1
    assert {r['state'] for r in results} <= {'PLANNED', 'IN_PROGRESS'}
    final = await run_plan(store)
    assert final['replayed'] and final['expected_input_sha256'] == planned[0]['expected_input_sha256']


@pytest.mark.asyncio
async def test_eight_way_race_makes_at_most_one_research_call(monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_RESEARCH_ENABLED', 'true')
    store, researcher = MemoryStore(), FakeResearcher()
    thursday = MONDAY + timedelta(days=3)
    results = await asyncio.gather(*(run_plan(store, thursday, researcher=researcher) for _ in range(8)))
    assert len(researcher.calls) == 1 and len(store.jobs) == 1
    assert sum(r['state'] == 'PLANNED' and not r['replayed'] for r in results) == 1


@pytest.mark.asyncio
async def test_no_new_stock_falls_back_to_community_question_and_says_so():
    store = MemoryStore(rows=[stock(1, sold_at=NOW)])
    result = await run_plan(store)
    assert result['state'] == 'PLANNED' and result['post_type'] == 'community_question'
    assert result['rota_post_type'] == 'new_in_stock' and result['fallback_reason'] == 'NO_ELIGIBLE_NEW_STOCK'
    assert result['dropped'] == {'SOLD_OR_UNAVAILABLE': 1}
    replay = await run_plan(store)
    assert replay['fallback_reason'] == 'NO_ELIGIBLE_NEW_STOCK' and replay['rota_post_type'] == 'new_in_stock'


@pytest.mark.asyncio
async def test_store_read_failure_trusts_no_address():
    async def broken(gids):
        raise RuntimeError('PRIVATE shop error')

    result = await run_plan(MemoryStore(rows=[stock(1)]), addresses=broken)
    assert result['post_type'] == 'community_question' and result['dropped'] == {'NO_VERIFIED_STORE_ADDRESS': 1}
    assert 'PRIVATE' not in json.dumps(result)


@pytest.mark.asyncio
async def test_weekly_movers_plan():
    ranked = {'gainers': [mover(1, 12.5)], 'decliners': [mover(2, -3.0)]}
    store = MemoryStore(movers=(ranked, {'status': 'READY'}))
    result = await run_plan(store, MONDAY + timedelta(days=2))
    assert result['post_type'] == 'weekly_movers' and result['card_count'] == 2
    empty = await run_plan(MemoryStore(), MONDAY + timedelta(days=2))
    assert empty['post_type'] == 'community_question' and empty['fallback_reason'] == 'NO_WEEKLY_MOVERS'


@pytest.mark.asyncio
async def test_behind_the_scenes_without_material_is_community_question():
    result = await run_plan(MemoryStore(), MONDAY + timedelta(days=6))
    assert result['rota_post_type'] == 'behind_the_scenes' and result['post_type'] == 'community_question'
    assert result['fallback_reason'] == 'NO_OWNER_MATERIAL_FOR_BEHIND_THE_SCENES'


@pytest.mark.asyncio
async def test_research_day_with_research_switched_off():
    researcher = FakeResearcher()
    result = await run_plan(MemoryStore(), MONDAY + timedelta(days=1), researcher=researcher)
    assert result['post_type'] == 'community_question' and result['fallback_reason'] == 'RESEARCH_DISABLED'
    assert not researcher.calls


@pytest.mark.asyncio
async def test_research_plan_marks_web_origin_and_passes_recent_topics(monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_RESEARCH_ENABLED', 'true')
    earlier = JobInput(topic='Release radar: OP14', post_type='release_radar', evidence=[
        Evidence(id='web1', url='https://news.example.org/op14', observed_at=NOW, excerpt='x', origin='web_research')]).model_dump(mode='json')
    store, researcher = MemoryStore(recent=[earlier]), FakeResearcher()
    result = await run_plan(store, MONDAY + timedelta(days=4), researcher=researcher)
    assert result['state'] == 'PLANNED' and result['post_type'] == 'release_radar'
    [(post_type, day, games, avoid, urls)] = researcher.calls
    assert post_type == 'release_radar' and games == ['One Piece', 'Pokémon']
    assert avoid == ['Release radar: OP14'] and urls == {'https://news.example.org/op14'}
    source = JobInput.model_validate(store.jobs[UUID(result['job_id'])]['input'])
    assert source.topic == 'Release radar: OP15 dated for February'
    assert all(e.origin == 'web_research' for e in source.evidence) and source.card_refs == []
    assert [a[0] for a in store.audit] == ['SOCIAL_RESEARCH_REQUESTED', 'SOCIAL_RESEARCH_FINISHED', 'SOCIAL_PLAN_CREATED']


@pytest.mark.asyncio
@pytest.mark.parametrize('error,state', [(ProviderFailure('MODEL_HTTP_503', True), 'UNKNOWN'),
                                         (ProviderFailure('MODEL_REFUSAL'), 'BLOCKED')])
async def test_research_failure_is_recorded_and_creates_no_job(monkeypatch, error, state):
    monkeypatch.setenv('TCG_SOCIAL_RESEARCH_ENABLED', 'true')
    store = MemoryStore()
    result = await run_plan(store, MONDAY + timedelta(days=3), researcher=FakeResearcher(error=error))
    assert result['state'] == state and result['reason'] == error.code and result['job_id'] is None
    assert not store.jobs and store.audit[-1] == ('SOCIAL_RESEARCH_FINISHED', plan.plan_job_id(ACTOR, MONDAY + timedelta(days=3)),
                                                  {'state': state, 'reason': error.code})


@pytest.mark.asyncio
async def test_zero_research_sources_blocks_the_plan(monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_RESEARCH_ENABLED', 'true')
    store = MemoryStore()
    blocked = ra.ResearchResult('BLOCKED', 'NO_VERIFIED_SOURCES', '', [], {'URL_NOT_RETURNED_BY_SEARCH': 3})
    result = await run_plan(store, MONDAY + timedelta(days=3), researcher=FakeResearcher(blocked))
    assert result['state'] == 'BLOCKED' and result['reason'] == 'NO_VERIFIED_SOURCES'
    assert result['dropped'] == {'URL_NOT_RETURNED_BY_SEARCH': 3} and not store.jobs


@pytest.mark.asyncio
async def test_research_daily_limit_and_missing_credential(monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_RESEARCH_ENABLED', 'true')
    store, researcher = MemoryStore(research_limit=0), FakeResearcher()
    result = await run_plan(store, MONDAY + timedelta(days=3), researcher=researcher)
    assert result['state'] == 'BLOCKED' and result['reason'] == 'RESEARCH_DAILY_LIMIT' and not researcher.calls
    missing = await run_plan(MemoryStore(), MONDAY + timedelta(days=3), researcher=None)
    assert missing['state'] == 'BLOCKED' and missing['reason'] == 'RESEARCH_CREDENTIAL_MISSING'


@pytest.mark.asyncio
async def test_marketing_job_allowance_and_date_range():
    full = await run_plan(MemoryStore(job_limit_reached=True), MONDAY + timedelta(days=5))
    assert full['state'] == 'BLOCKED' and full['reason'] == 'MARKETING_DAILY_JOB_LIMIT' and full['job_id'] is None
    far = await run_plan(MemoryStore(), MONDAY + timedelta(days=30))
    assert far['state'] == 'BLOCKED' and far['reason'] == 'PLAN_DATE_OUT_OF_RANGE'
    old = await run_plan(MemoryStore(), MONDAY - timedelta(days=3))
    assert old['reason'] == 'PLAN_DATE_OUT_OF_RANGE'


@pytest.mark.asyncio
async def test_existing_plan_replays_for_any_date():
    store = MemoryStore()
    saturday = MONDAY + timedelta(days=5)
    first = await run_plan(store, saturday)
    later = await plan.plan_day(store, actor_user_id=ACTOR, plan_date=saturday, now=NOW + timedelta(days=20),
                                addresses=no_addresses)
    assert later['replayed'] and later['job_id'] == first['job_id']


# --- JobInput extension ------------------------------------------------------------------------

def test_old_job_input_keeps_its_hash():
    stored = {'topic': 't', 'evidence': [{'id': 'e1', 'url': 'https://example.org/a', 'observed_at': '2026-10-04T01:00:00Z',
                                          'excerpt': 'x', 'rights': 'reference_only'}], 'metrics': []}
    assert JobInput.model_validate(stored).model_dump(mode='json') == stored
    assert 'post_type' not in build_context('copywriting', JobInput.model_validate(stored), {})


@pytest.mark.parametrize('bad', [
    {'post_type': 'publish_now'},
    {'card_refs': [{'catalogue_id': str(UUID(int=1)), 'evidence_id': 'missing'}]},
    {'card_refs': [{'catalogue_id': str(UUID(int=1)), 'evidence_id': 'e1'}] * 2},
    {'card_refs': [{'catalogue_id': 'not-a-uuid', 'evidence_id': 'e1'}]},
])
def test_job_input_extension_rejects_bad_values(bad):
    value = {'topic': 't', 'evidence': [{'id': 'e1', 'url': 'https://example.org/a', 'observed_at': '2026-10-04T01:00:00Z',
                                         'excerpt': 'x', 'origin': 'own_data'}], **bad}
    with pytest.raises(ValueError):
        JobInput.model_validate(value)


def test_evidence_origin_values_match_the_shared_contract():
    from typing import get_args
    from app import marketing_specialists as m
    from app.social_posts import POST_TYPES, EvidenceRef
    assert set(get_args(m.Origin)) == set(get_args(EvidenceRef.model_fields['origin'].annotation))
    assert set(get_args(m.PostType)) == set(POST_TYPES) == set(plan.POST_TYPES)


# --- signed command ----------------------------------------------------------------------------

SECRET = 'test-only-social-plan-command-signature-123456'


def headers(body):
    timestamp = str(int(time.time()))
    signature = 'sha256=' + hmac.new(SECRET.encode(), timestamp.encode() + b'.' + body, hashlib.sha256).hexdigest()
    return {'Content-Type': 'application/json', 'X-Drop-Rate-Timestamp': timestamp, 'X-Drop-Rate-Signature': signature}


@pytest.fixture
def client(monkeypatch):
    settings = SimpleNamespace(automation_command_secret=SECRET, anthropic_api_key=None)
    monkeypatch.setattr(automation_commands, 'get_settings', lambda: settings)
    monkeypatch.setattr(plan, 'get_settings', lambda: settings)
    app = FastAPI()

    class Pool:
        def get_max_size(self):
            return 4

    app.state.db_pool = Pool()

    @app.middleware('http')
    async def request_id(request, call_next):
        request.state.request_id = '00000000-0000-4000-8000-000000000099'
        return await call_next(request)

    app.include_router(automation_commands.router)
    with TestClient(app) as test_client:
        yield test_client


def post(client, payload, signed=True):
    body = json.dumps(payload).encode()
    return client.post('/api/v1/automation/commands/social/daily/plan', content=body, headers=headers(body) if signed else {})


def test_unsigned_command_is_refused_before_anything(client):
    assert post(client, {'actor_user_id': str(ACTOR)}, signed=False).status_code == 401


def test_switch_off_answers_not_found(client):
    assert post(client, {'actor_user_id': str(ACTOR)}).status_code == 404


def test_bad_command_shapes_rejected(client, monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_DAILY_PLAN_ENABLED', 'true')
    for payload in ({}, {'actor_user_id': 'x'}, {'actor_user_id': str(ACTOR), 'publish': True},
                    {'actor_user_id': str(ACTOR), 'plan_date': 'tomorrow'}):
        assert post(client, payload).status_code == 422


def _fake_database(monkeypatch, role, owner_type, founder_authorized):
    class Connection:
        async def fetch(self, *_args):
            return [{'user_id': ACTOR, 'owner_id': ACTOR, 'role': role, 'display_name': 'Fixture',
                     'owner_type': owner_type, 'founder_slot': 1 if owner_type == 'FOUNDER' else None,
                     'founder_authorized': founder_authorized}]

        async def fetchrow(self, *_args):
            return None

        async def fetchval(self, *_args):
            return True

    @asynccontextmanager
    async def connection(*_args, **_kw):
        yield Connection()

    monkeypatch.setattr(db, 'user_connection', connection)
    monkeypatch.setattr(db, 'acquire_connection', connection)
    return Connection


def test_wrong_actor_is_forbidden(client, monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_DAILY_PLAN_ENABLED', 'true')
    _fake_database(monkeypatch, 'OWNER', 'CONSIGNOR', False)
    assert post(client, {'actor_user_id': str(ACTOR)}).status_code == 403


def test_signed_admin_reaches_the_plan_and_gets_identifiers_only(client, monkeypatch):
    monkeypatch.setenv('TCG_SOCIAL_DAILY_PLAN_ENABLED', 'true')
    _fake_database(monkeypatch, 'PLATFORM_ADMIN', 'FOUNDER', True)
    seen = {}

    async def fake_plan(store, *, actor_user_id, plan_date, now, researcher):
        seen.update(actor=actor_user_id, date=plan_date, researcher=researcher, store=type(store).__name__)
        return plan._result(plan_date, 'BLOCKED', reason='PLAN_DATE_OUT_OF_RANGE')

    monkeypatch.setattr(plan, 'plan_day', fake_plan)
    response = post(client, {'actor_user_id': str(ACTOR), 'plan_date': '2026-12-21'})
    assert response.status_code == 200
    body = response.json()
    assert body['state'] == 'BLOCKED' and body['published'] is False and body['actor_user_id'] == str(ACTOR)
    assert seen == {'actor': ACTOR, 'date': MONDAY, 'researcher': None, 'store': 'PostgresPlanStore'}
    response = post(client, {'actor_user_id': str(ACTOR)})
    assert seen['date'] == plan.london_today(datetime.now(timezone.utc))


def test_plan_time_limit_is_inside_n8n_limit():
    assert plan.PLAN_SECONDS < 120 and ra.TOTAL_SECONDS + 10 < plan.PLAN_SECONDS


def test_store_sql_is_scoped_and_read_only_where_it_should_be():
    for sql in (plan.NEW_STOCK_SQL, plan.GAMES_SQL, plan.RECENT_JOBS_SQL, plan.RESEARCH_COUNT_SQL, plan.PLAN_RECORD_SQL):
        assert not any(word in sql.lower() for word in ('insert ', 'update ', 'delete '))
    assert "o.owner_type='FOUNDER'" in plan.NEW_STOCK_SQL and 'not l.test_mode' in plan.NEW_STOCK_SQL
    assert 'l.sold_at is null' in plan.NEW_STOCK_SQL and "i.status='APPROVED'" in plan.NEW_STOCK_SQL
