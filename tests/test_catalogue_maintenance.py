from contextlib import asynccontextmanager
import hashlib
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from app.shopify_client import ShopifyApiError, ShopifyMediaScopeRequired

from app import catalogue_maintenance as jobs
from app import catalogue_browser as browser
from app.reference_sealed import sealed_reference,sealed_feed,category_type,expansion_system


NOW=datetime(2026,10,9,14,tzinfo=timezone.utc)


def test_daily_schedule_uses_london_time_and_recovers_without_restart_storm():
    assert jobs.daily_slot(NOW)==datetime(2026,10,9,2,tzinfo=timezone.utc)
    assert jobs.daily_slot(datetime(2026,12,1,14,tzinfo=timezone.utc)).hour==3
    assert jobs.daily_slot(datetime(2026,10,9,1,tzinfo=timezone.utc)).day==8
    assert jobs.due(None,NOW)
    assert not jobs.due({'status':'COMPLETE','started_at':NOW-timedelta(hours=1)},NOW)
    assert jobs.due({'status':'COMPLETE','started_at':NOW-timedelta(days=1)},NOW)
    assert jobs.due({'status':'INCOMPLETE','started_at':NOW-timedelta(hours=2)},NOW)
    assert not jobs.due({'status':'RUNNING','started_at':NOW-timedelta(minutes=10)},NOW)
    recent={'status':'INCOMPLETE','started_at':NOW,'report':{'importer_revision':1}}
    assert jobs.due(recent,NOW,revision=2)
    assert not jobs.due(dict(recent,report={'importer_revision':2}),NOW,revision=2)


def test_opt_in_one_piece_recovery_is_once_only_and_backs_off_failed_attempts():
    assert jobs.one_piece_recovery_due(None,NOW)
    assert not jobs.one_piece_recovery_due(
        {'status':'COMPLETE','started_at':NOW-timedelta(days=8)},NOW)
    for status in ('RUNNING','INCOMPLETE','FAILED'):
        assert not jobs.one_piece_recovery_due({'status':status,'started_at':NOW},NOW)
        assert jobs.one_piece_recovery_due(
            {'status':status,'started_at':NOW-timedelta(hours=2)},NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize('result,expected', [
    ({'checked':9000,'priced':3768,'official_base_priced':33,'provider_failures':0},'COMPLETE'),
    ({'checked':0,'priced':0,'provider_failures':1},'INCOMPLETE'),
])
async def test_one_time_reference_refresh_preserves_receipts_and_uses_only_cardmarket(monkeypatch,result,expected):
    receipts=[];calls=[];actor=uuid4()
    async def receipt(*args):
        receipts.append(args)
        return uuid4()
    async def refresh(*args,**kwargs):
        calls.append((args,kwargs))
        return result
    monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'refresh_one_piece_prices',refresh)
    assert await jobs.run_one_piece_base_recovery(object(),actor)==expected
    assert len(calls)==1 and calls[0][0][1]==actor
    assert calls[0][1]=={'official_base_only':True}
    assert receipts[0][2]==jobs.ONE_PIECE_BASE_RECOVERY_JOB
    assert receipts[0][3]=='RUNNING'
    assert receipts[1][3]==expected
    report=receipts[1][4]
    assert report['scope']=='REFERENCE_ONLY'
    assert report['inventory_writes']==report['store_price_writes']==0
    assert report['one_piece']==result
    assert len(receipts[1])==6  # update the original receipt, not another run


def test_live_prefixed_categories_exclude_accessories_and_separate_fusion_world():
    game={'name':'Pokémon','id':5}
    assert category_type('Pokémon Booster Box',game)=='BOOSTER_BOX'
    assert category_type('Pokémon Booster',game)=='BOOSTER_PACK'
    assert category_type('Pokémon Box Set',game)=='COLLECTION'
    for label in ('Pokémon Deck Boxes','Pokémon Complete Set','Pokémon Singles','Pokémon Empty Boxes & Storage'):
        assert category_type(label,game) is None
    assert category_type('One Piece Bundles & Sets',{'name':'One Piece'})=='COLLECTION'
    masters='DRAGON_BALL_SUPER_MASTERS'
    assert expansion_system(masters,{'name':'Fusion World: Awakened Pulse'})=='DRAGON_BALL_SUPER_FUSION_WORLD'
    assert expansion_system(masters,{'name':'Awakened Pulse','code':'FB01'})=='DRAGON_BALL_SUPER_FUSION_WORLD'
    assert expansion_system(masters,{'name':'Galactic Battle','code':'BT01'})==masters


@pytest.mark.parametrize('failure',['none','source','detail','interrupted','exception','missing_receipt'])
def test_catalogue_pagination_continues_without_treating_provider_failures_as_progress(failure):
    report={'more_due_at_start':True,'provider_failures':0,
            **{name:{'provider_failures':0} for name in ('pokemon_catalogue','one_piece','dragon_ball')}}
    if failure=='source':report['one_piece']['provider_failures']=1
    if failure=='detail':report['provider_failures']=1
    if failure=='interrupted':report['reason']='INTERRUPTED'
    if failure=='exception':report['reason']='ValueError'
    if failure=='missing_receipt':report.pop('dragon_ball')
    run={'status':'INCOMPLETE','started_at':NOW,'report':report}
    assert jobs.due(run,NOW)==(failure=='none')
    assert jobs.due(run,NOW+timedelta(hours=2))


def test_sealed_references_do_not_assume_language_price_or_canonical_approval():
    blueprint={'id':12,'category_id':9,'expansion_id':10,'name':'Booster box','image_url':'https://cardtrader.com/uploads/blueprints/image/12/preview_box.jpg',
               'editable_properties':[{'name':'pokemon_language','default_value':'en'}]}
    row=sealed_reference(blueprint,{'id':10},'POKEMON_TCG',{'9':'BOOSTER_BOX'})
    assert row['language']=='Unknown' and row['product_type']=='BOOSTER_BOX'
    assert row['evidence']['exact_product_verified'] is False
    assert row['image_url'].endswith('/box.jpg')
    assert 'market_value_minor' not in row
    assert sealed_reference(dict(blueprint,category_id=1),{'id':10},'POKEMON_TCG',{'9':'BOOSTER_BOX'}) is None
    assert sealed_reference(dict(blueprint,expansion_id=11),{'id':10},'POKEMON_TCG',{'9':'BOOSTER_BOX'}) is None
    assert sealed_reference(dict(blueprint,image_url='https://evil.test/x.jpg'),{'id':10},'POKEMON_TCG',{'9':'BOOSTER_BOX'})['image_url'] is None


def test_unknown_sealed_language_requires_customer_choice_and_stays_unconfirmed():
    item=dict(product_type='SEALED',game='Pokemon',name='Sealed box',set_name='Set',card_number=None,provider_id='12',language='Unknown')
    payload=browser.BrowseIntake(key='s:ref',confirmed=True,seal_status='SEALED')
    with pytest.raises(HTTPException,match='Choose the physical'):browser.intake_payload(item,payload)
    result=browser.intake_payload(item,payload.model_copy(update={'language':'Japanese'}))
    assert result.new_catalogue.product_type=='SEALED' and result.new_catalogue.language=='Japanese'
    assert result.identity_confirmed is False and result.seal_status=='SEALED'
    with pytest.raises(HTTPException):browser.intake_payload(dict(item,language='English'),payload.model_copy(update={'language':'Japanese'}))


def test_inflight_card_intake_retry_keeps_its_existing_idempotency_digest():
    payload=browser.BrowseIntake(key='r:printing',condition='Near Mint',confirmed=True)
    old_body='{"key":"r:printing","condition":"Near Mint","seal_status":null,"confirmed":true}'
    assert hashlib.sha256(old_body.encode()).hexdigest() in browser.browse_note(payload)


@pytest.mark.asyncio
async def test_cardtrader_feed_preserves_game_scope_and_excludes_single_cards(monkeypatch):
    async def no_sleep(_):pass
    monkeypatch.setattr(jobs.asyncio,'sleep',no_sleep)
    class Client:
        async def list_games(self):return [{'id':1,'name':'Pokémon'},{'id':2,'name':'Other'}]
        async def list_categories(self,game_id):return [{'id':9,'game_id':1,'name':'Pokémon Booster Box'},{'id':8,'game_id':1,'name':'Pokémon Singles'}]
        async def list_expansions(self):return [{'id':10,'game_id':1,'name':'Set','released_at':'2025-01-01'},{'id':11,'game_id':2,'name':'Wrong'}]
        async def list_blueprints(self,expansion_id):
            assert expansion_id==10
            return [{'id':12,'category_id':9,'name':'Booster box'},{'id':13,'category_id':8,'name':'Card'}]
    rows=[r async for r in sealed_feed(Client())]
    assert len(rows)==1 and len(rows[0][1])==1
    assert rows[0][0]['release_date']=='2025-01-01' and rows[0][0]['language']=='Unknown'


class Connection:
    def __init__(self,candidates=()):self.candidates=candidates;self.calls=[]
    async def fetchval(self,sql,*args):
        self.calls.append((sql,args))
        if 'pg_try_advisory_lock' in sql:return True
        if 'max(started_at)' in sql:return None
        return uuid4()
    async def fetch(self,sql,*args):return self.candidates
    async def execute(self,sql,*args):self.calls.append((sql,args))
    def is_closed(self):return False


class Pool:
    def __init__(self,connection):self.connection=connection
    @asynccontextmanager
    async def acquire(self):yield self.connection


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [HTTPException(422,'Media review required'), ShopifyApiError('Collection assignment rejected'), ShopifyMediaScopeRequired()])
async def test_automatic_sync_uses_exact_existing_pipeline_and_records_blockers(monkeypatch, failure):
    actor=uuid4();item=dict(id=uuid4(),owner_id=uuid4(),version=7)
    conn=Connection([item]);pool=Pool(conn);published=[];receipts=[]
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(connection):return {}
    async def publish(connection,**kwargs):
        published.append(kwargs);raise failure
    async def prices(*args,**kwargs):return dict(candidate_count=0,synced_count=0,failed_count=0)
    async def receipt(*args):receipts.append(args);return uuid4()
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'publish_inventory_to_shopify',publish);monkeypatch.setattr(jobs,'reconcile_shopify_product_prices',prices)
    monkeypatch.setattr(jobs,'receipt',receipt)
    settings=SimpleNamespace(shopify_publish_enabled=True,shopify_seller_sync_enabled=True,catalogue_maintenance_actor_user_id=str(actor))
    await jobs.shopify_pass(pool,settings)
    assert published[0]['inventory_id']==item['id'] and published[0]['owner_id']==item['owner_id']
    assert published[0]['expected_version']==7 and published[0]['test_mode'] is False
    if isinstance(failure, ShopifyMediaScopeRequired):
        assert any(r[3]=='INCOMPLETE' and r[4].get('result')=='PERMISSION_REQUIRED'
                   and r[4].get('required_scope')=='write_files' for r in receipts)
    elif isinstance(failure, HTTPException):
        assert any(r[3]=='INCOMPLETE' and r[4].get('http_status')==422 for r in receipts)
    else:
        assert any(r[3]=='FAILED' and r[4].get('reason')=='ShopifyApiError' for r in receipts)
    heartbeat = next(r for r in receipts if r[4].get('heartbeat'))
    assert heartbeat[3] == 'INCOMPLETE'
    assert heartbeat[4]['publication_failures'] + heartbeat[4]['publication_incomplete'] == 1
    assert any("set_config('tcg.user_id','',false)" in sql for sql,_ in conn.calls)
    assert any('pg_advisory_unlock' in sql for sql,_ in conn.calls)
    published.clear();settings.shopify_publish_enabled=False
    await jobs.shopify_pass(pool,settings);assert not published


@pytest.mark.asyncio
async def test_automatic_sync_records_and_logs_the_real_refusal_reason(monkeypatch, caplog):
    # 3 Dec 2026: Pikachu 58 failed every pass with a bare "502"; the receipt
    # and log now carry our own message, blockers and reason code.
    actor=uuid4();item=dict(id=uuid4(),owner_id=uuid4(),version=12)
    conn=Connection([item]);pool=Pool(conn);receipts=[]
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(connection):return {}
    async def publish(connection,**kwargs):
        raise HTTPException(502,{'message':'Shopify draft did not match the Drop Rate product plan. Product remains unpublished.',
                                 'blockers':['remote media']})
    async def prices(*args,**kwargs):return dict(candidate_count=0,synced_count=0,failed_count=0)
    async def receipt(*args):receipts.append(args);return uuid4()
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'publish_inventory_to_shopify',publish);monkeypatch.setattr(jobs,'reconcile_shopify_product_prices',prices)
    monkeypatch.setattr(jobs,'receipt',receipt)
    settings=SimpleNamespace(shopify_publish_enabled=True,shopify_seller_sync_enabled=True,catalogue_maintenance_actor_user_id=str(actor))
    with caplog.at_level('WARNING'):
        await jobs.shopify_pass(pool,settings)
    failed=next(r for r in receipts if r[3]=='FAILED')
    assert failed[4]['http_status']==502 and 'blockers: remote media' in failed[4]['reason']
    assert 'did not match' in failed[4]['reason']
    assert any('SHOPIFY_SYNC_NOT_LISTED' in r.getMessage() and 'remote media' in r.getMessage() for r in caplog.records)
    coded=jobs.publication_failure_reason({'message':'x','reason_code':'POOL_PRICE_MISMATCH','seller_reason':'y'})
    assert coded=={'reason':'x','reason_code':'POOL_PRICE_MISMATCH'}
    assert len(jobs.publication_failure_reason('z'*900)['reason'])==300


@pytest.mark.asyncio
async def test_automatic_sync_prepares_the_stock_picture_for_every_candidate(monkeypatch):
    # 3 Dec 2026: Pikachu's stock picture failed at Sell (a Shopify error), and
    # the background pass never retried it, so the card could never list.
    # 4 Dec 2026: imported cards (no Sell) never got a stock picture at all;
    # the maintenance actor prepares theirs.
    actor,seller=uuid4(),uuid4()
    sold=dict(id=uuid4(),owner_id=uuid4(),version=4,sell_actor=str(seller))
    other=dict(id=uuid4(),owner_id=uuid4(),version=2,sell_actor=None)
    conn=Connection([sold,other]);pool=Pool(conn);order=[]
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(connection):return {}
    async def picture(connection,**kwargs):order.append(('picture',kwargs));return {'state':'READY'}
    async def publish(connection,**kwargs):order.append(('publish',kwargs['inventory_id']));return {'status':'PUBLISHED'}
    async def prices(*args,**kwargs):return dict(candidate_count=0,synced_count=0,failed_count=0)
    async def receipt(*args):return uuid4()
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'ensure_stock_image',picture);monkeypatch.setattr(jobs,'publish_inventory_to_shopify',publish)
    monkeypatch.setattr(jobs,'reconcile_shopify_product_prices',prices);monkeypatch.setattr(jobs,'receipt',receipt)
    settings=SimpleNamespace(shopify_publish_enabled=True,shopify_seller_sync_enabled=True,catalogue_maintenance_actor_user_id=str(actor))
    await jobs.shopify_pass(pool,settings)
    assert order==[('picture',{'inventory_id':sold['id'],'owner_id':sold['owner_id'],'user_id':seller}),
                   ('publish',sold['id']),
                   ('picture',{'inventory_id':other['id'],'owner_id':other['owner_id'],'user_id':actor}),
                   ('publish',other['id'])]
    assert jobs._uuid_or('not-a-uuid',actor)==actor
    assert jobs._uuid_or(None,actor)==actor


@pytest.mark.asyncio
async def test_card_sold_with_no_shop_picture_is_listed_by_a_later_pass_once_the_picture_exists(monkeypatch):
    # 14 Dec 2026, "Sell when ready": the card is approved and for sale with no stock picture. Each pass asks for
    # the picture again; while there is none the publisher refuses and the card is a recorded skip, and the pass
    # after the picture exists lists it. Nobody presses anything.
    actor,seller=uuid4(),uuid4()
    card=dict(id=uuid4(),owner_id=uuid4(),version=4,sell_actor=str(seller))
    conn=Connection([card]);pool=Pool(conn);receipts=[];has_picture=[False];asked=[]
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(connection):return {}
    async def picture(connection,**kwargs):
        asked.append(kwargs);return {'state':'READY' if has_picture[0] else 'NONE'}
    async def publish(connection,**kwargs):
        if not has_picture[0]:
            raise HTTPException(422,{'message':'Inventory is not eligible for Shopify publication',
                                     'missing':['exact storefront-allowed canonical front image']})
        return {'status':'PUBLISHED'}
    async def prices(*args,**kwargs):return dict(candidate_count=0,synced_count=0,failed_count=0)
    async def audit(*args,**kwargs):return {}
    async def receipt(*args):receipts.append(args);return uuid4()
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'ensure_stock_image',picture);monkeypatch.setattr(jobs,'publish_inventory_to_shopify',publish)
    monkeypatch.setattr(jobs,'reconcile_shopify_product_prices',prices);monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'audit_published_graded_media',audit)
    settings=SimpleNamespace(shopify_publish_enabled=True,shopify_seller_sync_enabled=True,catalogue_maintenance_actor_user_id=str(actor))
    done=lambda:[r for r in receipts if r[4].get('inventory_id')==str(card['id']) and r[3]!='RUNNING']
    await jobs.shopify_pass(pool,settings)
    assert done()[-1][3]=='COMPLETE' and done()[-1][4]['result']=='NEEDS_REVIEW'
    has_picture[0]=True
    await jobs.shopify_pass(pool,settings)
    assert done()[-1][3]=='COMPLETE' and done()[-1][4]['result']=='PUBLISHED'
    assert asked==[{'inventory_id':card['id'],'owner_id':card['owner_id'],'user_id':seller}]*2
    # Looked at again within hours, not minutes, and never dropped: the candidate query's own rule.
    assert "i.status='APPROVED' and i.sale_intent='FOR_SALE'" in jobs.SHOPIFY_CANDIDATES
    assert "else interval '6 hours' end" in jobs.SHOPIFY_CANDIDATES


@pytest.mark.asyncio
async def test_daily_price_warm_stops_on_provider_failure_and_reuses_fx(monkeypatch):
    conn=Connection([{'key':'r:'+str(i).zfill(32)} for i in range(201)]);pool=Pool(conn)
    @asynccontextmanager
    async def user_connection(*args):yield conn
    receipts=[];requests=[]
    async def receipt(*args):receipts.append(args);return uuid4()
    async def refresh(*args,**kwargs):
        requests.append((args,kwargs));return [{'key':k,'market_value_minor':None,'provider_refresh_failed':True} for k in args[3]]
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'refresh_reference_prices',refresh)
    async def one_piece(*args,**kwargs):return {'checked':1,'priced':1,'provider_failures':0}
    monkeypatch.setattr(jobs,'refresh_one_piece_prices',one_piece)
    monkeypatch.setattr(jobs,'refresh_dragon_ball_prices',one_piece)
    monkeypatch.setattr(jobs,'refresh_pokemon_catalogue_prices',one_piece)
    async def no_sleep(*args):return None
    monkeypatch.setattr(jobs.asyncio,'sleep',no_sleep)
    await jobs.warm_prices(pool,uuid4(),200)
    # Three whole batches failing in a row is an outage: the run stops there,
    # and the two batches set aside before it are not asked again.
    assert len(requests)==jobs.FAILED_BATCHES_FOR_OUTAGE==3 and all(len(r[0][3])==40 for r in requests)
    assert requests[0][1]['fx_provider'] is not None
    report=receipts[-1][4]
    assert receipts[-1][3]=='INCOMPLETE' and report['reason']=='PROVIDER_UNAVAILABLE'
    assert report['provider_failures']==120 and report['failed_batches_set_aside']==2


def test_price_queue_cannot_be_blocked_by_cards_that_never_resolve():
    """28 Nov 2026: unpriceable and failing cards hid 15,825 cards behind them."""
    from app.reference_applicability import DIGITAL_REFERENCE_SQL, POCKET_RELEASES
    sql=' '.join(jobs.PRICE_WARM_QUEUE_SQL.split())
    # Digital TCG Pocket releases have no market; all fifteen are left out.
    assert 'and not '+' '.join(DIGITAL_REFERENCE_SQL.split()) in sql
    assert all(f"('{set_id}','" in sql for set_id in POCKET_RELEASES)
    # A card is not requested again before its own retry time.
    assert 'and (p.retry_after is null or p.retry_after<=now())' in sql
    # Cards tried without a result follow every card not yet tried.
    assert sql.endswith('order by (p.retry_after is not null),p.retry_after, p.checked_at nulls first,'
                        's.release_date desc nulls last,r.provider_id limit $1')
    # Which cards are due, and the scope, are unchanged.
    assert ("(p.checked_at is null or p.checked_at<$2 or p.refresh_revision<$3 or "
            "(p.expires_at<=now() and p.expires_at<=p.checked_at+interval '5 minutes'))") in sql
    assert "r.provider='TCGdex' and r.system_code='POKEMON_TCG' and r.language in ('English','Japanese')" in sql
    assert '(s.release_date is null or s.release_date<=current_date)' in sql
    assert sql.count('$1')==1 and sql.count('$2')==1 and sql.count('$3')==1


@pytest.mark.asyncio
async def test_price_warm_uses_the_shared_queue_and_keeps_its_limit(monkeypatch):
    seen=[]
    class Queue(Connection):
        async def fetch(self,sql,*args):
            seen.append((sql,args));return self.candidates
    conn=Queue([{'key':'r:'+str(i).zfill(32)} for i in range(81)]);pool=Pool(conn)
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def receipt(*args):return uuid4()
    async def refresh(*args,**kwargs):
        return [{'market_value_minor':100,'provider_refresh_failed':False} for _ in args[3]]
    async def stage(*args,**kwargs):return {'checked':1,'priced':1,'provider_failures':0}
    async def no_sleep(*args):return None
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'refresh_reference_prices',refresh)
    monkeypatch.setattr(jobs.asyncio,'sleep',no_sleep)
    for name in ('refresh_one_piece_prices','refresh_dragon_ball_prices','refresh_pokemon_catalogue_prices'):
        monkeypatch.setattr(jobs,name,stage)
    await jobs.warm_prices(pool,uuid4(),80)
    queue=[args for sql,args in seen if sql==jobs.PRICE_WARM_QUEUE_SQL]
    assert len(queue)==1
    limit,slot,revision=queue[0]
    assert limit==81 and revision==jobs.REVISION
    # Daily, not weekly: each TCGdex quote expires 24 h after it is checked.
    # The weekly slot hid every Japanese Pokemon price from 1 Dec 2026.
    assert slot==jobs.daily_slot(datetime.now(timezone.utc)) and slot.tzinfo is not None


def test_price_queue_slot_is_never_older_than_a_quote_lifetime():
    """A card checked after the last slot must be due again before its quote expires."""
    from app.reference_market import refresh_reference_prices
    import inspect
    # The quote lifetime the queue must keep up with (priced: 24 h).
    assert 'timedelta(hours=6 if empty else 24)' in inspect.getsource(refresh_reference_prices)
    # Mon 30 Nov 2026 10:00 UTC was the run that priced every Japanese card;
    # on Wed 2 Dec the queue must already ask for them again.
    checked=datetime(2026,11,30,10,tzinfo=timezone.utc)
    later=datetime(2026,12,2,12,tzinfo=timezone.utc)
    assert jobs.weekly_price_slot(later)<checked, 'the old weekly slot left them out'
    assert checked<jobs.daily_slot(later), 'the daily slot requeues them'
    for hour in range(0,24*8):
        now=checked+timedelta(hours=hour)
        assert now-jobs.daily_slot(now)<timedelta(hours=24)


@pytest.mark.asyncio
async def test_sealed_only_refresh_updates_the_coverage_receipt(monkeypatch):
    now=datetime.now(timezone.utc);events=[]
    class DailyConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)}) for s in jobs.SOURCES]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION-1,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION,
                       'CATALOGUE_COVERAGE':1}
            return [dict(job=j,status='COMPLETE',
                         started_at=(jobs.weekly_price_slot(now)-timedelta(seconds=1)
                                     if j=='SEALED_REFERENCE_PRICES' else now),
                         report={'importer_revision':r}) for j,r in revisions.items()]
    conn=DailyConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    async def sealed(*args):events.append('sealed')
    async def coverage(*args):events.append('coverage')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'refresh_sealed_prices',sealed)
    monkeypatch.setattr(jobs,'record_coverage',coverage)
    async def safe_capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419, 'off')
    monkeypatch.setattr(jobs,'check_database_capacity',safe_capacity)
    await jobs.daily_pass(Pool(conn),SimpleNamespace(catalogue_maintenance_actor_user_id=str(uuid4())))
    assert events==['sealed','coverage']


@pytest.mark.asyncio
async def test_opt_in_official_base_recovery_runs_once_under_daily_lock(monkeypatch):
    now=datetime.now(timezone.utc);events=[];state={'completed':False}
    class DailyConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,
                             report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)})
                        for s in jobs.SOURCES]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,
                       'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,
                       'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION,
                       'CATALOGUE_COVERAGE':1}
            result=[dict(job=j,status='COMPLETE',started_at=now,
                         report={'importer_revision':rev}) for j,rev in revisions.items()]
            if state['completed']:
                result.append(dict(job=jobs.ONE_PIECE_BASE_RECOVERY_JOB,
                                   status='COMPLETE',started_at=now,report={'importer_revision':1}))
            return result
    conn=DailyConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    async def recovery(*args):events.append('recovery');return 'COMPLETE'
    async def coverage(*args):events.append('coverage')
    async def capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419,'off')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'run_one_piece_base_recovery',recovery)
    monkeypatch.setattr(jobs,'record_coverage',coverage)
    monkeypatch.setattr(jobs,'check_database_capacity',capacity)
    settings=SimpleNamespace(catalogue_maintenance_actor_user_id=str(uuid4()),
                             one_piece_base_recovery_enabled=True)
    await jobs.daily_pass(Pool(conn),settings)
    assert events==['recovery','coverage']
    assert any('pg_try_advisory_lock' in sql for sql,_ in conn.calls)
    assert any('pg_advisory_unlock' in sql for sql,_ in conn.calls)
    state['completed']=True
    await jobs.daily_pass(Pool(conn),settings)
    assert events==['recovery','coverage']
    state['completed']=False
    settings.one_piece_base_recovery_enabled=False
    await jobs.daily_pass(Pool(conn),settings)
    assert events==['recovery','coverage']


@pytest.mark.asyncio
async def test_pokewallet_free_job_once_hourly_then_switches_from_trial_to_apply(monkeypatch):
    now=datetime.now(timezone.utc)
    state={'prior':None,'calls':[],'receipts':[]}
    class DailyConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,
                             report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)})
                        for s in jobs.SOURCES]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,
                       'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,
                       'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION,
                       'CATALOGUE_COVERAGE':1}
            result=[dict(job=j,status='COMPLETE',started_at=now,
                         report={'importer_revision':r}) for j,r in revisions.items()]
            if state['prior']:
                result.append(dict(job='POKEWALLET_PRICES',status='COMPLETE',
                                   started_at=now,report=state['prior']))
            return result
    conn=DailyConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    async def refresh(*args,**kwargs):
        state['calls'].append(kwargs)
        return {'requests':3,'eligible_quotes':12,'writes_attempted':0,'cursor':'Japanese:-88'}
    async def receipt(*args):state['receipts'].append(args)
    async def safe_capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419,'off')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'refresh_pokewallet_one_piece',refresh)
    monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'check_database_capacity',safe_capacity)
    settings=SimpleNamespace(catalogue_maintenance_actor_user_id=str(uuid4()),
        pokewallet_enabled=True,pokewallet_one_piece_enabled=True,pokewallet_api_key='pk_live_hidden',pokewallet_pricing_apply_enabled=False,
        pokewallet_pricing_request_limit=60)
    await jobs.daily_pass(Pool(conn),settings)
    assert len(state['calls'])==1 and state['calls'][0]['dry_run'] is True
    assert state['calls'][0]['request_limit']==jobs.ONE_PIECE_HOURLY_REQUEST_BUDGET
    assert any(r[2]=='POKEWALLET_PRICES' and r[3]=='COMPLETE' for r in state['receipts'])
    state['prior']={'importer_revision':jobs.POKEWALLET_JOB_REVISION*10,'cursor':'Japanese:-88'}
    await jobs.daily_pass(Pool(conn),settings)
    assert len(state['calls'])==1  # never spend free quota every five minutes
    settings.pokewallet_pricing_apply_enabled=True
    await jobs.daily_pass(Pool(conn),settings)
    assert len(state['calls'])==2
    assert state['calls'][-1]['dry_run'] is False
    assert state['calls'][-1]['previous_cursor']=='Japanese:-88'


def test_unapplied_positive_trial_replays_from_before_the_dry_run():
    at=datetime.now(timezone.utc)
    rows=[{'started_at':at,'report':{'dry_run':False,'writes_attempted':0,
               'cursor':'Japanese:-58','eligible_quotes':0}},
          {'started_at':at,'report':{'dry_run':True,'eligible_quotes':66,
               'cursor':'Japanese:-8','writes_attempted':0}},
          {'started_at':at,'report':{'dry_run':True,'eligible_quotes':1,
               'cursor':'English:24305'}}]
    replay=jobs.unapplied_trial_cursor(rows)
    assert replay['cursor']=='English:24305'
    assert replay['replayed_trial_started_at']==at.isoformat()
    assert jobs.unapplied_trial_cursor([{**rows[0],
        'report':{**rows[0]['report'],'writes_attempted':23}},*rows[1:]]) is None
    assert jobs.unapplied_trial_cursor([{**rows[0],
        'report':{**rows[0]['report'],'replayed_trial_started_at':at.isoformat()}},*rows[1:]]) is None


def test_unapplied_positive_trial_direct_apply_uses_recorded_input_cursor():
    at=datetime.now(timezone.utc)
    trial={'started_at':at,'report':{'dry_run':True,'writes_attempted':0,
        'eligible_quotes':65,'input_cursor':'BT27', 'cursor':'BT7-04'}}
    replay=jobs.unapplied_trial_cursor([trial])
    assert replay=={'cursor':'BT27','replayed_trial_started_at':at.isoformat()}
    assert jobs.unapplied_trial_cursor([{**trial,'report':{
        **trial['report'],'eligible_quotes':0}}]) is None
    assert jobs.unapplied_trial_cursor([{**trial,'report':{
        **trial['report'],'input_cursor':None}}])['cursor'] is None
    assert jobs.unapplied_trial_cursor([{**trial,'report':{
        'dry_run':True,'eligible_quotes':65,'cursor':'BT7-04'}}]) is None


@pytest.mark.asyncio
async def test_apply_mode_uses_successful_trials_input_cursor(monkeypatch):
    now=datetime.now(timezone.utc)
    state={'called':[],'receipt':[]}
    class TrialConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,
                    report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)}) for s in jobs.SOURCES]
            if 'order by started_at desc limit 8' in sql:
                return [{'started_at':now,'report':{'dry_run':False,'writes_attempted':0,
                            'cursor':'Japanese:-58','eligible_quotes':0}},
                        {'started_at':now,'report':{'dry_run':True,'eligible_quotes':66,
                            'cursor':'Japanese:-8'}},
                        {'started_at':now,'report':{'dry_run':True,'eligible_quotes':1,
                            'cursor':'English:24305'}}]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,
                       'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,
                       'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION}
            return [dict(job=j,status='COMPLETE',started_at=now,
                         report={'importer_revision':r}) for j,r in revisions.items()]+[
                         dict(job='CATALOGUE_COVERAGE',status='COMPLETE',started_at=now,report={}),
                         dict(job='POKEWALLET_PRICES',status='COMPLETE',started_at=now,
                              report={'dry_run':False,'writes_attempted':0,'cursor':'Japanese:-58',
                                      'importer_revision':41})]
    conn=TrialConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    async def refresh(*args,**kwargs):
        state['called'].append(kwargs)
        return {'writes_attempted':23,'eligible_quotes':23,'cursor':'English:3189'}
    async def receipt(*args):state['receipt'].append(args)
    async def capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419,'off')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'refresh_pokewallet_one_piece',refresh)
    monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'check_database_capacity',capacity)
    monkeypatch.setattr(jobs,'record_coverage',authorized)
    await jobs.daily_pass(Pool(conn),SimpleNamespace(catalogue_maintenance_actor_user_id=str(uuid4()),
        pokewallet_enabled=True,pokewallet_one_piece_enabled=True,pokewallet_api_key='pk_live_secret_fixture',pokewallet_pricing_apply_enabled=True,
        pokewallet_pricing_request_limit=15))
    assert len(state['called'])==1
    assert state['called'][0]['previous_cursor']=='English:24305'
    assert state['called'][0]['request_limit']==jobs.ONE_PIECE_HOURLY_REQUEST_BUDGET
    assert state['receipt'][-1][-1]['replayed_trial_started_at']==now.isoformat()


def test_cardtrader_replays_failed_window_once_on_matching_revision_change():
    prior={'importer_revision':41, 'dry_run':False, 'input_cursor':'BT7-00',
           'cursor':'FB05-05', 'eligible_quotes':0, 'writes_applied':0}
    assert jobs.cardtrader_resume_cursor(prior,51,apply_enabled=True)=='BT7-00'
    assert jobs.cardtrader_resume_cursor({**prior,'importer_revision':51},51,
                                         apply_enabled=True)=='FB05-05'
    assert jobs.cardtrader_resume_cursor({**prior,'importer_revision':50,
                                          'dry_run':True},51,
                                         apply_enabled=True)=='BT7-00'
    assert jobs.cardtrader_resume_cursor({},51,apply_enabled=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge,expected",[
    # The known-invalid Radiant Collection alone no longer fails the run.
    ({'provider_failures':0,'status':'COMPLETE_WITH_KNOWN_INVALID',
      'known_invalid_releases':[{'release':'g1:rc'}]},'COMPLETE'),
    # A genuinely new provider failure still does.
    ({'provider_failures':1,'status':'PARTIAL','invalid_releases':['sv11'],
      'known_invalid_releases':[{'release':'g1:rc'}]},'INCOMPLETE'),
])
async def test_reference_run_status_follows_genuine_failures_only(monkeypatch,bridge,expected):
    conn=Connection([]);pool=Pool(conn)
    @asynccontextmanager
    async def user_connection(*args):yield conn
    receipts=[]
    async def receipt(*args):receipts.append(args);return uuid4()
    async def stage(*args,**kwargs):return {'checked':1,'priced':1,'provider_failures':0}
    async def pokemon(*args,**kwargs):
        return {'checked':1,'priced':1,'provider_failures':bridge['provider_failures'],
                'cardtrader_bridge':bridge}
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'refresh_one_piece_prices',stage)
    monkeypatch.setattr(jobs,'refresh_dragon_ball_prices',stage)
    monkeypatch.setattr(jobs,'refresh_pokemon_catalogue_prices',pokemon)
    await jobs.warm_prices(pool,uuid4(),80)
    assert receipts[-1][3]==expected


@pytest.mark.asyncio
@pytest.mark.parametrize('detail', [
    {'message':'Inventory is not eligible for Shopify publication','missing':['store price']},
    {'message':'Shopify product is not launch-complete. No remote product was created or published.',
     'blockers':['exact storefront-allowed canonical front image'],'product_plan':{}},
])
async def test_automatic_sync_records_item_needing_review_as_skip_not_incomplete_run(monkeypatch, detail):
    # 3 Dec 2026: four approved items with no approved picture (and one comic
    # with no comic shipping profile) turned every 6-hourly retry INCOMPLETE.
    actor=uuid4();item=dict(id=uuid4(),owner_id=uuid4(),version=2)
    conn=Connection([item]);pool=Pool(conn);receipts=[]
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(connection):return {}
    async def publish(connection,**kwargs):raise HTTPException(422,detail)
    async def prices(*args,**kwargs):return dict(candidate_count=0,synced_count=0,failed_count=0)
    async def audit(*args,**kwargs):return {}
    async def receipt(*args):receipts.append(args);return uuid4()
    monkeypatch.setattr(jobs,'user_connection',user_connection);monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'publish_inventory_to_shopify',publish);monkeypatch.setattr(jobs,'reconcile_shopify_product_prices',prices)
    monkeypatch.setattr(jobs,'audit_published_graded_media',audit)
    monkeypatch.setattr(jobs,'receipt',receipt)
    settings=SimpleNamespace(shopify_publish_enabled=True,shopify_seller_sync_enabled=True,catalogue_maintenance_actor_user_id=str(actor))
    await jobs.shopify_pass(pool,settings)
    item_receipt=next(r for r in receipts if r[4].get('inventory_id')==str(item['id']) and r[3]!='RUNNING')
    assert item_receipt[3]=='COMPLETE'
    assert item_receipt[4]['result']=='NEEDS_REVIEW' and item_receipt[4]['http_status']==422
    assert item_receipt[4]['blockers']==(detail.get('missing') or detail.get('blockers'))
    assert item_receipt[4]['reason'].startswith(detail['message'])
    heartbeat=next(r for r in receipts if r[4].get('heartbeat'))
    assert heartbeat[3]=='COMPLETE'
    assert heartbeat[4]['publication_needs_review']==1
    assert heartbeat[4]['publication_incomplete']==0 and heartbeat[4]['publication_failures']==0


def test_only_structured_publication_422_counts_as_needs_review():
    assert jobs.publication_review_blockers(HTTPException(422,'Media review required')) is None
    assert jobs.publication_review_blockers(HTTPException(409,{'missing':['x']})) is None
    assert jobs.publication_review_blockers(HTTPException(422,{'missing':[]})) is None
    assert jobs.publication_review_blockers(HTTPException(422,{'blockers':['a','b']}))==['a','b']


@pytest.mark.asyncio
async def test_pokewallet_is_never_called_unless_its_master_switch_is_on(monkeypatch):
    # Owner decision 4 Dec 2026: prices come from eBay then Cardmarket only. With
    # the default settings no PokeWallet job runs or writes a receipt, even with
    # the key and every per-job switch set.
    now=datetime.now(timezone.utc)
    calls=[];receipts=[]
    class DailyConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,
                             report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)})
                        for s in jobs.SOURCES]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,
                       'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,
                       'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION,
                       'CATALOGUE_COVERAGE':1}
            return [dict(job=j,status='COMPLETE',started_at=now,report={'importer_revision':r})
                    for j,r in revisions.items()]
    conn=DailyConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    def tracked(name):
        async def refresh(*args,**kwargs):
            calls.append(name)
            return {'requests':1,'eligible_quotes':0,'writes_attempted':0,'cursor':None}
        return refresh
    async def receipt(*args):receipts.append(args)
    async def safe_capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419,'off')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'refresh_pokewallet_one_piece',tracked('one_piece'))
    monkeypatch.setattr(jobs,'refresh_pokewallet_dragon_ball',tracked('dragon_ball'))
    monkeypatch.setattr(jobs,'refresh_pokewallet_pokemon',tracked('pokemon'))
    monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'check_database_capacity',safe_capacity)
    everything_on=dict(catalogue_maintenance_actor_user_id=str(uuid4()),
        pokewallet_api_key='pk_live_hidden',pokewallet_one_piece_enabled=True,
        pokewallet_pricing_apply_enabled=True,
        pokewallet_pricing_request_limit=60,pokewallet_dragon_ball_enabled=True,
        pokewallet_dragon_ball_apply_enabled=True,pokewallet_dragon_ball_request_limit=35,
        pokewallet_pokemon_enabled=True,pokewallet_pokemon_apply_enabled=True)
    for settings in (SimpleNamespace(**everything_on),                          # switch absent
                     SimpleNamespace(**everything_on,pokewallet_enabled=False)):  # switch off
        await jobs.daily_pass(Pool(conn),settings)
    assert calls==[]
    assert not any(str(r[2]).startswith('POKEWALLET') for r in receipts)
    # The real settings default the master switch to off.
    from app.settings import Settings
    assert Settings.__dataclass_fields__['pokewallet_enabled'].default is False if hasattr(
        Settings,'__dataclass_fields__') else Settings.model_fields['pokewallet_enabled'].default is False


@pytest.mark.asyncio
@pytest.mark.parametrize("one_piece,dragon_ball,expected",[
    (False,True,['dragon_ball']),   # 24 Dec 2026: bring back the Dragon Ball feed only
    (True,False,['one_piece']),
    (False,False,[]),
    (None,True,['dragon_ball']),    # One Piece switch absent: off
])
async def test_master_switch_runs_only_the_pokewallet_jobs_whose_own_switch_is_on(
        monkeypatch,one_piece,dragon_ball,expected):
    now=datetime.now(timezone.utc)
    calls=[];receipts=[]
    class DailyConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,
                             report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)})
                        for s in jobs.SOURCES]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,
                       'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,
                       'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION,
                       'CATALOGUE_COVERAGE':1}
            return [dict(job=j,status='COMPLETE',started_at=now,report={'importer_revision':r})
                    for j,r in revisions.items()]
    conn=DailyConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    def tracked(name):
        async def refresh(*args,**kwargs):
            calls.append(name)
            return {'requests':1,'eligible_quotes':0,'writes_attempted':0,'cursor':None}
        return refresh
    async def receipt(*args):receipts.append(args)
    async def safe_capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419,'off')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'refresh_pokewallet_one_piece',tracked('one_piece'))
    monkeypatch.setattr(jobs,'refresh_pokewallet_dragon_ball',tracked('dragon_ball'))
    monkeypatch.setattr(jobs,'refresh_pokewallet_pokemon',tracked('pokemon'))
    monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'check_database_capacity',safe_capacity)
    values=dict(catalogue_maintenance_actor_user_id=str(uuid4()),pokewallet_enabled=True,
        pokewallet_api_key='pk_live_hidden',pokewallet_pricing_apply_enabled=True,
        pokewallet_pricing_request_limit=60,pokewallet_dragon_ball_enabled=dragon_ball,
        pokewallet_dragon_ball_apply_enabled=True,pokewallet_dragon_ball_request_limit=35,
        pokewallet_pokemon_enabled=False)
    if one_piece is not None:
        values['pokewallet_one_piece_enabled']=one_piece
    await jobs.daily_pass(Pool(conn),SimpleNamespace(**values))
    assert calls==expected
    written={r[2] for r in receipts if str(r[2]).startswith('POKEWALLET')}
    assert written=={{'one_piece':'POKEWALLET_PRICES','dragon_ball':'POKEWALLET_DBS_PRICES'}[c] for c in expected}
    if 'dragon_ball' in expected:
        dbs_receipt=next(r for r in receipts if r[2]=='POKEWALLET_DBS_PRICES')
        assert dbs_receipt[4]['importer_revision']==jobs.POKEWALLET_DBS_JOB_REVISION*10+1


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_only",[True,False,None])
async def test_dragon_ball_refresh_only_switch_reaches_the_job_and_its_revision(monkeypatch,refresh_only):
    now=datetime.now(timezone.utc)
    calls=[];receipts=[]
    class DailyConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,
                             report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)})
                        for s in jobs.SOURCES]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,
                       'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,
                       'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION,
                       'CATALOGUE_COVERAGE':1}
            return [dict(job=j,status='COMPLETE',started_at=now,report={'importer_revision':r})
                    for j,r in revisions.items()]
    conn=DailyConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    async def refresh(*args,**kwargs):
        calls.append(kwargs)
        return {'requests':1,'eligible_quotes':0,'writes_attempted':0,'cursor':None}
    async def receipt(*args):receipts.append(args)
    async def safe_capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419,'off')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'refresh_pokewallet_dragon_ball',refresh)
    monkeypatch.setattr(jobs,'receipt',receipt)
    monkeypatch.setattr(jobs,'check_database_capacity',safe_capacity)
    values=dict(catalogue_maintenance_actor_user_id=str(uuid4()),pokewallet_enabled=True,
        pokewallet_api_key='pk_live_hidden',pokewallet_dragon_ball_enabled=True,
        pokewallet_dragon_ball_apply_enabled=True,pokewallet_dragon_ball_request_limit=35)
    if refresh_only is not None:
        values['pokewallet_dragon_ball_refresh_only_enabled']=refresh_only
    await jobs.daily_pass(Pool(conn),SimpleNamespace(**values))
    assert len(calls)==1 and calls[0]['refresh_only'] is bool(refresh_only)
    assert calls[0]['dry_run'] is False
    assert calls[0]['request_limit']==jobs.DBS_HOURLY_REQUEST_BUDGET
    rev=next(r for r in receipts if r[2]=='POKEWALLET_DBS_PRICES')[4]['importer_revision']
    assert rev==jobs.POKEWALLET_DBS_JOB_REVISION*10+1+(1000 if refresh_only else 0)


def test_one_piece_pokewallet_switch_defaults_off():
    from pathlib import Path
    from app.settings import Settings
    fields=getattr(Settings,'__dataclass_fields__',None)
    default=(fields['pokewallet_one_piece_enabled'].default if fields
             else Settings.model_fields['pokewallet_one_piece_enabled'].default)
    assert default is False
    default=(fields['pokewallet_dragon_ball_refresh_only_enabled'].default if fields
             else Settings.model_fields['pokewallet_dragon_ball_refresh_only_enabled'].default)
    assert default is False
    root=Path(__file__).resolve().parents[1]
    assert '"TCG_POKEWALLET_DBS_REFRESH_ONLY_ENABLED", False)' in (
        root/'backend/app/settings.py').read_text(encoding='utf-8')
    assert '_boolean("TCG_POKEWALLET_ONE_PIECE_ENABLED", False)' in (
        root/'backend/app/settings.py').read_text(encoding='utf-8')


def test_every_pokewallet_entry_point_checks_the_master_switch():
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    for name in ('refresh_fusion_special_prices.py','refresh_op16_prices.py'):
        assert 'if not settings.pokewallet_enabled:' in (root/'backend/scripts'/name).read_text(encoding='utf-8')
    assert 'POKEWALLET_DISABLED' in (root/'backend/scripts/pokewallet_jp_source_probe.py').read_text(encoding='utf-8')
    assert '_boolean("TCG_POKEWALLET_ENABLED", False)' in (root/'backend/app/settings.py').read_text(encoding='utf-8')


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ok", "raises"])
async def test_tcgcsv_picture_fill_never_stops_the_daily_pass(monkeypatch, outcome):
    now=datetime.now(timezone.utc);events=[]
    class DailyConnection(Connection):
        async def fetch(self,sql,*args):
            if 'reference_sync_runs' in sql:
                return [dict(source=s,status='COMPLETE',started_at=now,report={'importer_revision':jobs.SOURCE_REVISIONS.get(s,1)}) for s in jobs.SOURCES]
            revisions={'REFERENCE_PRICES':jobs.REFERENCE_JOB_REVISION,'SEALED_REFERENCE_PRICES':jobs.SEALED_MARKET_REVISION-1,
                       'CATALOGUE_VALUES':jobs.CATALOGUE_VALUE_REVISION,'CARDMARKET_VALUES':jobs.CARDMARKET_VALUE_REVISION,
                       'CATALOGUE_COVERAGE':1}
            return [dict(job=j,status='COMPLETE',
                         started_at=(jobs.weekly_price_slot(now)-timedelta(seconds=1)
                                     if j=='SEALED_REFERENCE_PRICES' else now),
                         report={'importer_revision':r}) for j,r in revisions.items()]
    conn=DailyConnection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    async def fill(pool,actor):
        events.append('pictures')
        if outcome=='raises':raise RuntimeError('picture fill broke')
    async def sealed(*args):events.append('sealed')
    async def coverage(*args):events.append('coverage')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'tcgcsv_pokemon_daily_fill',fill)
    monkeypatch.setattr(jobs,'refresh_sealed_prices',sealed)
    monkeypatch.setattr(jobs,'record_coverage',coverage)
    async def safe_capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419, 'off')
    monkeypatch.setattr(jobs,'check_database_capacity',safe_capacity)
    await jobs.daily_pass(Pool(conn),SimpleNamespace(catalogue_maintenance_actor_user_id=str(uuid4())))
    assert events==['pictures','sealed','coverage']


@pytest.mark.asyncio
async def test_operator_bulk_hold_stops_the_daily_pass_before_the_picture_fill(monkeypatch):
    called=[]
    conn=Connection()
    @asynccontextmanager
    async def user_connection(*args):yield conn
    async def authorized(*args):pass
    async def fill(*args):called.append('pictures')
    monkeypatch.setattr(jobs,'user_connection',user_connection)
    monkeypatch.setattr(jobs,'require_platform_admin',authorized)
    monkeypatch.setattr(jobs,'tcgcsv_pokemon_daily_fill',fill)
    monkeypatch.setenv('DROP_RATE_CATALOGUE_BULK_HOLD','true')
    async def held_capacity(_):
        from app.database_capacity import assess_capacity
        return assess_capacity(321_334_419, 'off')
    monkeypatch.setattr(jobs,'check_database_capacity',held_capacity)
    await jobs.daily_pass(Pool(conn),SimpleNamespace(catalogue_maintenance_actor_user_id=str(uuid4())))
    assert called==[]
