"""Real catalogue query, publication selection and migration/RLS integration.

Refuses remote/nonempty databases. All records are disposable fixtures.
"""
import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID,uuid4

import asyncpg

from app.catalogue_browser import GAMES_SQL,SETS_SQL,product_query
from app.catalogue_maintenance import SHOPIFY_CANDIDATES
from app.db import DATABASE_WRITE_READY_SQL, _init_connection
from app.reference_sealed import save_sealed_set


async def main():
    dsn=os.environ['CATALOGUE_TEST_DSN'];url=urlsplit(dsn)
    assert url.hostname in {'localhost','127.0.0.1'} and url.path=='/catalogue_test'
    db=await asyncpg.connect(dsn);await _init_connection(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute('''create schema tcg;create role tcg_api nologin nobypassrls;create role anon;create role authenticated;
          create role service_role;create role tcg_auditor;
          create function tcg.current_user_id() returns uuid language sql stable as $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
          create function tcg.is_platform_admin() returns boolean language sql stable as $$select tcg.current_user_id()='00000000-0000-0000-0000-000000000001'::uuid$$;
          create table tcg.collectible_systems(code text primary key);
          insert into tcg.collectible_systems values('POKEMON_TCG');
          create table tcg.reference_sets(provider text,system_code text,language text,set_id text,name text,release_date date,
            declared_card_count int,source_url text,refreshed_at timestamptz,primary key(provider,system_code,language,set_id));
          create table tcg.reference_cards(provider text,system_code text,language text,provider_id text,set_id text,name text,
            card_number text,number_key text,finish text,rarity text,image_url text,source_url text,evidence jsonb,refreshed_at timestamptz,
            primary key(provider,system_code,language,provider_id));
          create table tcg.provider_catalogue_mappings(source_provider text,system_code text,provider_language text,provider_id text,
            catalogue_id uuid,provider_entity_type text,provider_variant_key text,match_status text);
          create table tcg.catalogue_products(id uuid,product_type text,game text,name text,set_name text,card_number text,variant text,rarity text,language text);
          -- The real profile schema includes review status; catalogue queries
          -- use it to keep unreviewed Sports/Figures out of reference discovery.
          create table tcg.catalogue_product_profiles(catalogue_id uuid,system_code text,set_code text,release_date date,collectible_type text,
            identity_status text not null default 'LEGACY_UNREVIEWED'
              check(identity_status in ('LEGACY_UNREVIEWED','STRUCTURED','VERIFIED','NEEDS_REVIEW')));
          create table tcg.inventory_items(id uuid,owner_id uuid,catalogue_id uuid,status text,sale_intent text,version int,market_value_minor bigint,
            inventory_code text,store_price_minor bigint,updated_at timestamptz default now(),source_record jsonb);
          create table tcg.owners(id uuid,active boolean);
          create table tcg.shopify_inventory_links(id uuid,inventory_id uuid,test_mode boolean,sync_state text,owner_id uuid,
            version int,listing_key text,shopify_product_gid text,shopify_variant_gid text,synced_price_minor bigint,
            last_synced_at timestamptz,reserved_order_reference text,reserved_line_reference text);
          create table tcg.audit_events(actor text,request_id text,action text,entity_type text,entity_id uuid,old_values jsonb,new_values jsonb);
          create table tcg.media_assets(catalogue_id uuid,shopify_cdn_url text,public_source_url text,scope text,side text,media_kind text,
            approval_status text,rights_status text,rights_tier text,source_status text,revoked_at timestamptz,approved_at timestamptz,created_at timestamptz,id uuid,
            media_language text,media_variant text);
          -- Minimal R2 metadata fixture for the live catalogue join. The
          -- production migration adds its foreign key, rights RLS and audit
          -- trigger against the full (non-fixture) media_assets schema.
          create table tcg.media_object_mirrors(id uuid,media_asset_id uuid,source_url text,object_key text);
          create function tcg.catalogue_reference_value_v2(uuid,text) returns table(market_value_minor bigint,basis_condition text,pricing_updated_at timestamptz,valuation_source text)
            language sql stable as $$select null::bigint,null::text,null::timestamptz,null::text where false$$;
          grant usage on schema tcg to tcg_api;grant select,insert,update on all tables in schema tcg to tcg_api;
        ''')
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261008182234_reference_market_prices.sql').read_text())
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261112121000_reference_refresh_backoff.sql').read_text())
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261009144903_catalogue_daily_maintenance.sql').read_text())
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261009183154_catalogue_market_evidence.sql').read_text())
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261010120815_database_wide_reference_guides.sql').read_text())
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261014122734_reference_history_fx_refresh_guard.sql').read_text())
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261014152708_reference_history_archive_registry.sql').read_text())
        await db.execute((Path(__file__).parents[1]/'database/migrations/20260930124000_shopify_price_reconciliation.sql').read_text())
        # Catalogue search now joins this additive exact-print cache. Exercise
        # the real migration in the disposable integration DB, including RLS.
        await db.execute((Path(__file__).parents[1]/'database/migrations/20261025232125_r2_reference_image_cache.sql').read_text())
        # Coverage and the browser's optional asking tier share the real cache
        # schema. Keep this disposable fixture aligned before executing either
        # query, including while deployment has not assigned a migration number.
        root=Path(__file__).parents[1]
        asking_migrations=sorted((root/'database/migrations').glob('*_reference_asking_prices.sql'))
        assert len(asking_migrations)<=1,'Ambiguous asking-price migration'
        asking_schema=asking_migrations[0] if asking_migrations else root/'database/proposals/reference_asking_prices.sql'
        await db.execute(asking_schema.read_text(encoding='utf-8'))
        assert await db.fetchval("select relrowsecurity and relforcerowsecurity from pg_class where oid='tcg.reference_asking_prices'::regclass")
        assert not await db.fetchval("select has_table_privilege('authenticated','tcg.reference_asking_prices','select')")
        assert await db.fetchval("select relrowsecurity and relforcerowsecurity from pg_class where oid='tcg.reference_image_mirrors'::regclass")
        assert not await db.fetchval("select has_table_privilege('anon','tcg.reference_image_mirrors','select')")
        assert not await db.fetchval("select has_table_privilege('authenticated','tcg.reference_image_mirrors','insert')")
        actor=UUID('00000000-0000-0000-0000-000000000001');owner=uuid4()
        await db.execute("set role tcg_api")
        await db.execute("select set_config('tcg.user_id',$1,false)",str(actor))
        record=dict(provider='CardTrader',system_code='POKEMON_TCG',language='Unknown',set_id='10',name='Set',source_url='https://api.cardtrader.com/fixture')
        product=dict(record,provider_id='12',name='Booster box',product_type='BOOSTER_BOX',image_url='https://cardtrader.com/uploads/blueprints/image/12/box.jpg',evidence={'retrieval_only':True})
        await save_sealed_set(db,record,[product]);await save_sealed_set(db,record,[product])
        assert await db.fetchval('select count(*) from tcg.reference_sealed_products')==1
        assert await db.fetchval('select count(*) from tcg.catalogue_products')==0
        sql,args=product_query(owner_id=owner,product_type='SEALED')
        rows=await db.fetch(sql,*args)
        assert len(rows)==1 and rows[0]['key'].startswith('s:') and rows[0]['source_kind']=='SEALED_REFERENCE'
        assert rows[0]['owned_quantity']==0 and rows[0]['market_value_minor'] is None
        sql,args=product_query(owner_id=owner,product_type='CARD');assert not await db.fetch(sql,*args)
        sql,args=product_query(owner_id=owner,product_type='SEALED',language='English');assert not await db.fetch(sql,*args)
        sets=await db.fetch(SETS_SQL,owner,['POKEMON_TCG'],'Unknown','',41,0)
        assert len(sets)==1 and 'image_url' not in sets[0] and sets[0]['indexed_count']==1
        assert (await db.fetch(GAMES_SQL,owner))[0]['products']==1
        # Compare the new literal predicates with the original all-terms
        # contract on real PostgreSQL, including Unicode and SQL metacharacters.
        await db.execute('begin')
        await db.execute("insert into tcg.reference_sets(provider,system_code,language,set_id,name) values('Test','POKEMON_TCG','English','literal','Literal Test Set')")
        for number,name,rarity in [('011/094','Charmander','Normal'),('012/094',"Farfetch'd %_",'Foil'),('013/094','Évoli','Rare')]:
            await db.execute("insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity) values('Test','POKEMON_TCG','English',$1,'literal',$2,$1,$3)",number,name,rarity)
        import re
        for search in ['Charmander 011/094','charMANDER Normal',"Farfetch'd %_",'Évoli Rare','no such card',"% OR true --"]:
            for order in ['newest','name','value_desc']:
                query,args=product_query(owner_id=owner,q=search,category='TCG',product_type='CARD',sort=order)
                term_index=next(i for i,v in enumerate(args,1) if v==search.split())
                parameter=f'${term_index}'
                haystack="lower(concat_ws(' ',e.name,e.set_name,e.card_number,e.game,e.variant,e.language,e.rarity))"
                new_predicate='('+' and '.join(f"strpos({haystack},lower(({parameter}::text[])[{i}]))>0" for i in range(1,len(search.split())+1))+')'
                assert new_predicate in query
                original=f"not exists (select 1 from unnest({parameter}::text[]) term where strpos({haystack},lower(term))=0)"
                before=await db.fetch(query.replace(new_predicate,original),*args)
                after=await db.fetch(query,*args)
                assert before==after, 'Literal search changed identities, order, values or ownership'
                if search=='Charmander 011/094':assert len(after)==1 and after[0]['name']=='Charmander'
        # Plan 17 WP-A: a plain printed number is an identity lookup bounded
        # inside the reference CTE (number_key, or the legacy comparison for
        # rows without one), not a whole-catalogue text search.
        from app import catalogue_r2_live
        for search,expected in [('011/094',['Charmander']),('011',['Charmander']),('012/094',["Farfetch'd %_"]),('099/094',[])]:
            for order in ['newest','name','value_desc']:
                query,args=product_query(owner_id=owner,q=search,category='TCG',product_type='CARD',sort=order)
                assert catalogue_r2_live.COLLECTOR_NUMBER_FILTER in query
                names=[row['name'] for row in await db.fetch(query,*args)]
                assert set(expected)<=set(names) and (expected or not names),(search,order,names)
                assert all(name in ('Charmander',"Farfetch'd %_") or search=='011' for name in names),(search,order,names)
        # A name search bounded inside the reference CTE returns the same page.
        for search in ['Charmander','charMANDER Normal',"Farfetch'd %_",'Évoli Rare','no such card']:
            for order in ['newest','name','value_desc']:
                query,args=product_query(owner_id=owner,q=search,category='TCG',product_type='CARD',sort=order)
                bounded,bounded_args=product_query(owner_id=owner,q=search,category='TCG',product_type='CARD',
                    sort=order,bound_reference_text=True)
                assert catalogue_r2_live.TEXT_REFERENCE_FILTER in bounded
                assert await db.fetch(query,*args)==await db.fetch(bounded,*bounded_args),(search,order)
        await db.execute('rollback')
        from app.sealed_market import WRITE_SQL
        from app.catalogue_coverage import COVERAGE_SQL
        from datetime import datetime,timedelta,timezone
        now=datetime.now(timezone.utc)
        quote={'source':'CARDMARKET_BULK','price_gbp_minor':1000,'observed_at':now.isoformat()}
        args=('CardTrader','POKEMON_TCG','Unknown','12',[quote],1000,1000,now,now,now+timedelta(days=1))
        sealed_args=args
        await db.execute(WRITE_SQL,*args);await db.execute(WRITE_SQL,*args)
        assert await db.fetchval('select count(*) from tcg.reference_market_history')==1,'Identical retry duplicated history'
        sql,params=product_query(owner_id=owner,product_type='SEALED')
        priced=(await db.fetch(sql,*params))[0]
        assert priced['market_value_minor']==1000 and priced['market_value_source']=='CARDMARKET_BULK'
        assert 'mixed-language' in priced['basis_condition']
        coverage=(await db.fetch(COVERAGE_SQL))[0]
        assert coverage['status']=='MIXED_LANGUAGE_GUIDE' and coverage['asking_estimates']==0
        # Scoreboard count: a guide of one pound or more, and not a penny less.
        assert coverage['priced_at_100_minor_or_more']==1
        await db.execute('begin')
        await db.execute('update tcg.reference_sealed_market_prices set market_value_minor=99,market_value_high_minor=99')
        below=(await db.fetch(COVERAGE_SQL))[0]
        assert below['status']=='MIXED_LANGUAGE_GUIDE' and below['priced_at_100_minor_or_more']==0
        await db.execute('rollback')
        assert (await db.fetch(COVERAGE_SQL))[0]==coverage,'The one-pound check changed stored evidence'
        older=list(args);older[5]=older[6]=500;older[8]=now-timedelta(days=1)
        await db.execute(WRITE_SQL,*older)
        assert await db.fetchval('select market_value_minor from tcg.reference_sealed_market_prices')==1000
        assert await db.fetchval('select count(*) from tcg.reference_market_history')==1
        try:
            await db.execute('delete from tcg.reference_market_history')
            raise AssertionError('API deleted immutable public price history')
        except asyncpg.InsufficientPrivilegeError:pass
        await db.execute("insert into tcg.reference_cards(provider,system_code,language,provider_id) values('TCGdex','POKEMON_TCG','Japanese','fixture')")
        from app.reference_market import WRITE_SQL as CARD_PRICE_SQL
        support=[{'source':'TCGDEX_TCGPLAYER','original_minor':42,'original_currency':'USD','observed_at':now.isoformat()}]
        await db.execute(CARD_PRICE_SQL,'TCGdex','POKEMON_TCG','Japanese','fixture',support,None,None,now,now,now+timedelta(days=1))
        assert await db.fetchval('select market_value_minor from tcg.reference_market_prices') is None
        assert await db.fetchval('select count(*) from tcg.reference_market_history')==2
        # Failed refreshes retain complete source evidence even when the web
        # response filters it as old. Exercise the real upsert and history trigger
        # under the restricted app role; roll fixtures back to isolate counts.
        from app.reference_market import FAILED_REFRESH_SQL
        await db.execute('begin')
        failure_identity = ('TCGdex', 'POKEMON_TCG', 'English', 'failed-refresh')
        await db.execute("""insert into tcg.reference_sets(provider,system_code,language,set_id,name)
          values('TCGdex','POKEMON_TCG','English','outage','Outage Test Set');
          insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number)
          values('TCGdex','POKEMON_TCG','English','failed-refresh','outage','Outage test card','001'),
                ('TCGdex','POKEMON_TCG','English','first-failure','outage','No prior evidence','002')""")
        source_date = now-timedelta(days=8)
        old_quote = {'source':'TCGDEX_CARDMARKET', 'price_gbp_minor':1000,
                     'original_minor':1000, 'original_currency':'EUR', 'fx_rate_to_gbp':'1',
                     'fx_source':'ECB_EURO_REFERENCE_RATES', 'observed_at':source_date.isoformat(),
                     'reference_language':'English'}
        original_args = (*failure_identity, [old_quote], 1000, 1000, source_date,
                         now-timedelta(hours=1), now-timedelta(minutes=1))
        await db.execute(CARD_PRICE_SQL, *original_args)
        await db.execute("update tcg.reference_market_prices set refresh_revision=2 where provider_id='failed-refresh'")
        read_failure = "select * from tcg.reference_market_prices where provider_id='failed-refresh'"
        original = dict(await db.fetchrow(read_failure))
        history_count = await db.fetchval('select count(*) from tcg.reference_market_history')
        retry_args = (*failure_identity, now, now+timedelta(minutes=5))
        await db.execute(FAILED_REFRESH_SQL, *retry_args)
        await db.execute(FAILED_REFRESH_SQL, *retry_args)
        retained = dict(await db.fetchrow(read_failure))
        assert {k:v for k,v in retained.items() if k!='retry_after'} == {
            k:v for k,v in original.items() if k!='retry_after'}, 'Outage erased original pricing evidence'
        assert retained['checked_at']==original['checked_at'] and retained['expires_at']==original['expires_at']
        assert retained['retry_after']==now+timedelta(minutes=5)
        assert await db.fetchval('select count(*) from tcg.reference_market_history') == history_count, 'Retry metadata created price history'
        from app.catalogue_price_history import add_reference_history
        pending = dict(zip(('provider','system_code','language','provider_id'), failure_identity),
                       key='r:outage', source_kind='REFERENCE', market_value_minor=None, market_refresh_needed=True)
        displayed = (await add_reference_history(db, [pending], now=now))[0]
        assert displayed['market_value_minor'] is None and displayed['market_refresh_needed'] is True
        assert displayed['shared_price']['status'] == 'STALE'
        assert displayed['shared_price']['last_known_minor'] == 1000
        assert displayed['shared_price']['checked_at'] == source_date
        # A first failure creates a bounded retry entry without fabricating a value.
        first_args = (*failure_identity[:3], 'first-failure', now, now+timedelta(minutes=5))
        await db.execute(FAILED_REFRESH_SQL, *first_args)
        first = await db.fetchrow("select * from tcg.reference_market_prices where provider_id='first-failure'")
        assert first['quotes'] == [] and first['market_value_minor'] is None and first['pricing_updated_at'] is None
        assert first['expires_at'] == now+timedelta(minutes=5) and first['refresh_revision'] == 3
        # A completed empty response remains negative evidence and clears the cache.
        checked = now+timedelta(minutes=1)
        await db.execute(CARD_PRICE_SQL, *failure_identity, [], None, None, None, checked, checked+timedelta(hours=6))
        cleared = dict(await db.fetchrow(read_failure))
        assert cleared['quotes'] == [] and cleared['market_value_minor'] is None
        # Fresh evidence replaces the old guide; a delayed failure cannot change
        # either its values or the successful refresh's longer cache interval.
        checked = now+timedelta(minutes=2)
        new_quote = dict(old_quote, observed_at=now.isoformat(), price_gbp_minor=1500, original_minor=1500)
        await db.execute(CARD_PRICE_SQL, *failure_identity, [new_quote], 1500, 1500, now, checked, checked+timedelta(days=1))
        fresh = dict(await db.fetchrow(read_failure))
        await db.execute(FAILED_REFRESH_SQL, *retry_args)
        assert dict(await db.fetchrow(read_failure)) == fresh, 'Delayed failure rewrote newer success'
        assert await db.fetchval('select count(*) from tcg.inventory_items') == 0
        await db.execute('rollback')
        # The per-card price queue in real PostgreSQL. On 28 Nov 2026 cards with
        # no quote at the source, and one digital set whose requests all fail,
        # sat at the front of every run and 15,825 cards behind them were never
        # reached. Order and exclusions are checked here against real rows.
        import hashlib
        from app.catalogue_maintenance import PRICE_WARM_QUEUE_SQL
        await db.execute('begin')
        await db.execute("""insert into tcg.reference_sets(provider,system_code,language,set_id,name,release_date) values
          ('TCGdex','POKEMON_TCG','English','queue','Queue Test Set',null),
          ('TCGdex','POKEMON_TCG','English','B1','Mega Rising',current_date-30),
          ('TCGdex','POKEMON_TCG','Japanese','B1','Mega Rising',null),
          ('TCGdex','POKEMON_TCG','English','future','Unreleased Set',current_date+1)""")
        queue_cards = [
            # provider_id, language, set, checked days ago (None = never), retry_after offset
            ('q-never', 'English', 'queue', None, None),
            ('q-old-a', 'English', 'queue', 10, None),
            ('q-old-b', 'English', 'queue', 9, None),
            ('q-fresh', 'English', 'queue', 0, None),                         # checked this week
            ('q-empty-backoff', 'English', 'queue', 10, timedelta(hours=6)),  # no quote; retry later
            ('q-failed-earlier', 'English', 'queue', 12, -timedelta(hours=2)),
            ('q-failed-recent', 'English', 'queue', 11, -timedelta(minutes=10)),
            ('B1-150', 'English', 'B1', 12, -timedelta(hours=1)),             # digital Pocket card
            ('z-jp-b1', 'Japanese', 'B1', None, None),   # same ID and title, another locale: physical
            ('q-future', 'English', 'future', None, None),
        ]
        for provider_id, language, set_id, checked_days, retry in queue_cards:
            await db.execute("""insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number)
              values('TCGdex','POKEMON_TCG',$1,$2,$3,'Queue card','001')""", language, provider_id, set_id)
            if checked_days is not None:
                checked = now-timedelta(days=checked_days)
                await db.execute(CARD_PRICE_SQL, 'TCGdex', 'POKEMON_TCG', language, provider_id, [], None, None,
                                 None, checked, checked+timedelta(hours=6))
                await db.execute("""update tcg.reference_market_prices set retry_after=$2
                  where provider='TCGdex' and system_code='POKEMON_TCG' and provider_id=$1""",
                                 provider_id, None if retry is None else now+retry)
        def queue_key(provider_id, language='English'):
            return 'r:'+hashlib.md5('\x1f'.join(('TCGdex','POKEMON_TCG',language,provider_id)).encode()).hexdigest()
        slot = now-timedelta(days=3)
        queued = [row['key'] for row in await db.fetch(PRICE_WARM_QUEUE_SQL, 100, slot, 3)]
        mine = {queue_key(c[0], c[1]):c[0] for c in queue_cards}
        assert [mine[key] for key in queued if key in mine] == [
            'q-never', 'z-jp-b1',                     # never checked
            'q-old-a', 'q-old-b',                     # not tried since, oldest check first
            'q-failed-earlier', 'q-failed-recent',    # tried without a result: after everything else
        ], [mine.get(key) for key in queued]
        # Excluded: this week's check, a retry still in backoff, the digital
        # Pocket release, and an unreleased set.
        assert not {'q-fresh', 'q-empty-backoff', 'B1-150', 'q-future'}.intersection(
            mine[key] for key in queued if key in mine)
        # The limit is applied after ordering, so a short run still starts
        # with cards that have not been tried.
        first_two = [row['key'] for row in await db.fetch(PRICE_WARM_QUEUE_SQL, 2, slot, 3)]
        assert all(mine.get(key) in {'q-never', 'z-jp-b1', 'fixture', None} for key in first_two), first_two
        assert not {mine.get(key) for key in first_two}.intersection({'q-failed-earlier', 'q-failed-recent'})
        # Once the retry time passes, a card with no quote is queued again, last.
        await db.execute("update tcg.reference_market_prices set retry_after=$1 where provider_id='q-empty-backoff'",
                         now-timedelta(minutes=1))
        requeued = [mine[key] for key in [row['key'] for row in await db.fetch(PRICE_WARM_QUEUE_SQL, 100, slot, 3)] if key in mine]
        assert requeued[-1] == 'q-empty-backoff' and requeued[:4] == ['q-never', 'z-jp-b1', 'q-old-a', 'q-old-b']
        await db.execute('rollback')
        # Execute the three free-source readers against dated positive caches.
        # A value that expired is eligible for an independently verified guide;
        # reading it must not advance the old evidence date or create history.
        from app import pokewallet_one_piece_market as free_op
        from app import pokewallet_dragon_ball_market as free_dbs
        from app import pokewallet_pokemon_market as free_pokemon
        await db.execute('begin')
        await db.execute("""insert into tcg.collectible_systems values
          ('ONE_PIECE_CARD_GAME'),('DRAGON_BALL_SUPER_FUSION_WORLD')""")
        fixtures = [
            (free_op, ('Bandai Official','ONE_PIECE_CARD_GAME','English','OP01-001'),
             '569101', 'BOOSTER PACK -ROMANCE DAWN- [OP-01]', 'Roronoa Zoro', 'OP01-001', 'L'),
            (free_dbs, ('Bandai Official','DRAGON_BALL_SUPER_FUSION_WORLD','English','583001:FB01-001'),
             '583001', 'BOOSTER PACK -AWAKENED PULSE- [FB01]', 'Son Goku', 'FB01-001', 'Leader'),
            (free_pokemon, ('TCGdex','POKEMON_TCG','Japanese','SV11B-001'),
             'SV11B', 'ブラックボルト', 'ピカチュウ', '001/086', 'Common'),
        ]
        for adapter, identity, set_id, set_name, name, number, rarity in fixtures:
            await db.execute("""insert into tcg.reference_sets(provider,system_code,language,set_id,name)
              values($1,$2,$3,$4,$5)""", *identity[:3], set_id, set_name)
            await db.execute("""insert into tcg.reference_cards
              (provider,system_code,language,provider_id,set_id,name,card_number,rarity)
              values($1,$2,$3,$4,$5,$6,$7,$8)""", *identity, set_id, name, number, rarity)
            source_date = now-timedelta(days=8)
            quote = {'source':'TCGDEX_CARDMARKET','price_gbp_minor':100,
                     'observed_at':source_date.isoformat(),'reference_language':identity[2]}
            await db.execute(CARD_PRICE_SQL, *identity, [quote], 100, 100, source_date,
                             now-timedelta(hours=1), now-timedelta(minutes=1))
            history_count = await db.fetchval('select count(*) from tcg.reference_market_history')
            candidates = [dict(r) for r in await db.fetch(adapter.READ_SQL)
                          if r['provider_id'] == identity[3] and r['system_code'] == identity[1]]
            assert len(candidates) == 1 and candidates[0]['has_detail_value'] is False
            if adapter is free_op:
                assert adapter.collect_reference_groups(candidates, now)
            elif adapter is free_dbs:
                assert any(adapter.wanted_groups(candidates, now).values())
            else:
                assert adapter.reference_groups(candidates, now)
            assert await db.fetchval("""select pricing_updated_at from tcg.reference_market_prices
              where provider=$1 and system_code=$2 and language=$3 and provider_id=$4""", *identity) == source_date
            assert await db.fetchval('select count(*) from tcg.reference_market_history') == history_count
            current_quote = dict(quote, observed_at=now.isoformat())
            await db.execute(CARD_PRICE_SQL, *identity, [current_quote], 100, 100, now,
                             now, now+timedelta(days=1))
            current = [dict(r) for r in await db.fetch(adapter.READ_SQL)
                       if r['provider_id'] == identity[3] and r['system_code'] == identity[1]]
            assert current[0]['has_detail_value'] is True
            if adapter is free_op:
                assert not adapter.collect_reference_groups(current, now)
            elif adapter is free_dbs:
                assert not adapter.wanted_groups(current, now)
            else:
                assert not adapter.reference_groups(current, now)
        await db.execute('rollback')
        # Replay the phone search against real Postgres. A set name containing
        # EB04 must not make OP14-007 appear for the exact query EB04 007.
        await db.execute("insert into tcg.collectible_systems values('ONE_PIECE_CARD_GAME')")
        await db.execute('''insert into tcg.reference_sets(provider,system_code,language,set_id,name,release_date)
          values('Bandai Official','ONE_PIECE_CARD_GAME','English','569117','The World’s Strongest Warriors [OP-17]','2020-01-01'),
          ('Bandai Official','ONE_PIECE_CARD_GAME','English','569114','The Azure Sea [OP14-EB04]','2020-01-01'),
          ('Bandai Official','ONE_PIECE_CARD_GAME','Japanese','550204','Egghead Crisis [EB04]','2020-01-01');
          insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity)
          values('Bandai Official','ONE_PIECE_CARD_GAME','English','EB04-007_p2','569117','Roronoa Zoro','EB04-007','SP CARD'),
          ('Bandai Official','ONE_PIECE_CARD_GAME','English','OP14-007','569114','Jewelry Bonney','OP14-007','C'),
          ('Bandai Official','ONE_PIECE_CARD_GAME','Japanese','EB04-007','550204','ロロノア・ゾロ','EB04-007','SR');''')
        from app.one_piece_market import WRITE_SQL as ONE_PIECE_PRICE_SQL
        identity={'name':'Roronoa Zoro','set_id':'569117','card_number':'EB04-007','set_name':'The World’s Strongest Warriors [OP-17]'}
        quote={'source':'CARDMARKET_BULK_SINGLES','price_gbp_minor':28105,'observed_at':now.isoformat(),'reference_identity':identity}
        one_piece_args=('Bandai Official','ONE_PIECE_CARD_GAME','English','EB04-007_p2',[quote],28105,28105,now,now,now+timedelta(days=1),*identity.values())
        await db.execute(ONE_PIECE_PRICE_SQL,*one_piece_args)
        await db.execute(ONE_PIECE_PRICE_SQL,*one_piece_args)
        assert await db.fetchval('select count(*) from tcg.reference_market_history')==3,'Guide retry duplicated history'
        assert await db.fetchval('select count(*) from tcg.inventory_items')==0,'Reference quote created physical stock'
        for query in ('EB04-007','Eb04 007','eb04007','EB-04-007','EB04\u2009007','Zoro SP'):
            for sort in ('newest','name','number','value_desc','value_asc'):
                sql,args=product_query(owner_id=owner,q=query,system_code='ONE_PIECE_CARD_GAME',language='English',sort=sort)
                found=await db.fetch(sql,*args)
                assert [row['provider_id'] for row in found]==['EB04-007_p2'],(query,sort,found)
                assert found[0]['market_value_minor']==28105 and found[0]['market_value_source']=='CARDMARKET_BULK_SINGLES'
                assert found[0]['owned_quantity']==0 and 'mixed-language' in found[0]['basis_condition']
        sql,args=product_query(owner_id=owner,q='EB04 007')
        assert {r['language'] for r in await db.fetch(sql,*args)}=={'English','Japanese'}
        await db.execute("update tcg.reference_cards set name='Changed identity' where provider_id='EB04-007_p2'")
        sql,args=product_query(owner_id=owner,q='EB04 007',language='English')
        assert (await db.fetch(sql,*args))[0]['market_value_minor'] is None,'Stale identity exposed the old guide'
        coverage=[r for r in await db.fetch(COVERAGE_SQL)
                  if r['system_code']=='ONE_PIECE_CARD_GAME' and r['language']=='English']
        assert sum(r['products'] for r in coverage)==2,'Identity changes removed references from coverage'
        assert not any(r['status']=='MIXED_LANGUAGE_GUIDE' for r in coverage),'Coverage counted a guide the browser rejects'
        changed=list(one_piece_args);changed[5]=changed[6]=99999;changed[8]=now+timedelta(seconds=1)
        await db.execute(ONE_PIECE_PRICE_SQL,*changed)
        assert await db.fetchval("select market_value_minor from tcg.reference_market_prices where provider_id='EB04-007_p2'")==28105,'Identity race replaced cached evidence'
        await db.execute("update tcg.reference_cards set name='Roronoa Zoro' where provider_id='EB04-007_p2'")
        # Rarity is an identity field for the Masters bridge. A correction
        # must immediately hide the old guide and block an in-flight write.
        await db.execute('begin')
        await db.execute("insert into tcg.collectible_systems values('DRAGON_BALL_SUPER_MASTERS')")
        await db.execute("""insert into tcg.reference_sets(provider,system_code,language,set_id,name)
          values('Bandai Official','DRAGON_BALL_SUPER_MASTERS','English','428024','Z07 Booster -BEYOND GENERATIONS-');
          insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity)
          values('Bandai Official','DRAGON_BALL_SUPER_MASTERS','English','428024:BT24-013_PR.png',
            '428024','SS2 Vegeta, Charging Rage','BT24-013_PR','Special Rare[SPR]')""")
        master_identity=dict(name='SS2 Vegeta, Charging Rage',set_id='428024',
                             card_number='BT24-013_PR',set_name='Z07 Booster -BEYOND GENERATIONS-')
        master_quote=dict(quote,reference_identity=master_identity,reference_rarity='Special Rare[SPR]',
                          match_basis='CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID')
        master_args=('Bandai Official','DRAGON_BALL_SUPER_MASTERS','English','428024:BT24-013_PR.png',
                     [master_quote],28105,28105,now,now,now+timedelta(days=1),*master_identity.values())
        await db.execute(ONE_PIECE_PRICE_SQL,*master_args)
        for search in ('BT24 013','BT24-013','bt24013','SS2 Vegeta'):
            for sort in ('newest','value_desc'):
                sql,args=product_query(owner_id=owner,system_code='DRAGON_BALL_SUPER_MASTERS',q=search,sort=sort)
                found=await db.fetch(sql,*args)
                assert len(found)==1 and found[0]['provider_id']=='428024:BT24-013_PR.png'
                assert found[0]['market_value_minor']==28105
        sql,args=product_query(owner_id=owner,system_code='DRAGON_BALL_SUPER_MASTERS',q='BT24 014')
        assert not await db.fetch(sql,*args),'Printed-number search leaked another number'
        sql,args=product_query(owner_id=owner,system_code='DRAGON_BALL_SUPER_MASTERS',q='BT24 013')
        await db.execute("update tcg.reference_cards set rarity='Super Rare[SR]' where provider_id='428024:BT24-013_PR.png'")
        assert (await db.fetch(sql,*args))[0]['market_value_minor'] is None,'Changed rarity inherited old guide'
        assert not any(r['status']=='MIXED_LANGUAGE_GUIDE' for r in await db.fetch(COVERAGE_SQL)
                       if r['system_code']=='DRAGON_BALL_SUPER_MASTERS')
        changed=list(master_args);changed[5]=changed[6]=99999;changed[8]=now+timedelta(seconds=1)
        await db.execute(ONE_PIECE_PRICE_SQL,*changed)
        assert await db.fetchval("select market_value_minor from tcg.reference_market_prices where provider_id='428024:BT24-013_PR.png'")==28105
        await db.execute('rollback')
        await db.execute("insert into tcg.owners values($1,true)",owner)
        ids=[uuid4() for _ in range(6)]
        for i,(status,intent) in enumerate([('APPROVED','FOR_SALE'),('DRAFT','FOR_SALE'),('APPROVED','PERSONAL_COLLECTION'),('SOLD','FOR_SALE'),('APPROVED','FOR_SALE'),('APPROVED','FOR_SALE')]):
            await db.execute('insert into tcg.inventory_items(id,owner_id,status,sale_intent,version) values($1,$2,$3,$4,1)',ids[i],owner,status,intent)
        await db.execute("insert into tcg.shopify_inventory_links(id,inventory_id,test_mode,sync_state) values($1,$2,false,'PUBLISHED'),($3,$4,true,'DRAFT')",uuid4(),ids[4],uuid4(),ids[5])
        assert [r['id'] for r in await db.fetch(SHOPIFY_CANDIDATES)]==[ids[0]]
        await db.execute("insert into tcg.catalogue_job_runs(job,actor_user_id,status,report) values('SHOPIFY_SYNC',$1,'INCOMPLETE',$2::jsonb)",actor,{'inventory_id':str(ids[0]),'version':1})
        assert not await db.fetch(SHOPIFY_CANDIDATES),'Blocked version did not back off'
        await db.execute('update tcg.inventory_items set version=2 where id=$1',ids[0])
        assert len(await db.fetch(SHOPIFY_CANDIDATES))==1,'Corrected inventory was not retried'
        # 3 Dec 2026: a copy taken off Shopify (ARCHIVED link) and put up for Sell
        # again is retried, never one archived after its last Sell. A copy whose
        # old link belongs to a shared (pooled) listing is retried too: the
        # publisher puts it back on that listing (shopify_pool_rejoin.py).
        resold,stale,pooled=(uuid4() for _ in range(3))
        # Inside a transaction rolled back below: the fixture role may not
        # delete, and later checks count every inventory row.
        scratch=db.transaction();await scratch.start()
        sold_at=lambda minutes:{'quick_sell':{'at':(datetime.now(timezone.utc)-timedelta(minutes=minutes)).isoformat(),'actor_user_id':str(actor)}}
        for item,sell_record,key,synced in ((resold,sold_at(1),'catalogue:a',datetime.now(timezone.utc)-timedelta(days=3)),
                                       (stale,sold_at(60),'catalogue:b',datetime.now(timezone.utc)-timedelta(minutes=5)),
                                       (pooled,sold_at(1),'shopify-pool:c',datetime.now(timezone.utc)-timedelta(days=3))):
            await db.execute("insert into tcg.inventory_items(id,owner_id,status,sale_intent,version,source_record) values($1,$2,'APPROVED','FOR_SALE',1,$3::jsonb)",item,owner,sell_record)
            await db.execute("insert into tcg.shopify_inventory_links(id,inventory_id,test_mode,sync_state,listing_key,last_synced_at) values($1,$2,false,'ARCHIVED',$3,$4)",uuid4(),item,key,synced)
        found={r['id']:r for r in await db.fetch(SHOPIFY_CANDIDATES)}
        assert resold in found and stale not in found and pooled in found,found
        assert found[resold]['sell_actor']==str(actor)
        await scratch.rollback()
        assert not await db.fetchval('select count(*) from tcg.inventory_items where id = any($1::uuid[])',[resold,stale,pooled])
        await db.execute("update tcg.inventory_items set store_price_minor=1500,inventory_code='fixture' where id=$1",ids[4])
        link=await db.fetchval("update tcg.shopify_inventory_links set owner_id=$2,version=1,listing_key='single:fixture',synced_price_minor=1000 where inventory_id=$1 returning id",ids[4],owner)
        candidates=await db.fetchval('select tcg.shopify_price_sync_candidates(25)')
        assert len(candidates)==1 and candidates[0]['inventory_id']==str(ids[4])
        args=(link,owner,1,ids[4],2,1500,'fixture')
        assert (await db.fetchval('select tcg.finalize_shopify_price_sync($1,$2,$3,$4,$5,$6,$7)',*args))['status']=='RETRY_REQUIRED'
        assert await db.fetchval('select count(*) from tcg.audit_events')==0
        args=(link,owner,1,ids[4],1,1500,'fixture')
        assert (await db.fetchval('select tcg.finalize_shopify_price_sync($1,$2,$3,$4,$5,$6,$7)',*args))['status']=='SYNCED'
        assert not await db.fetchval('select tcg.shopify_price_sync_candidates(25)')
        assert await db.fetchval("select count(*) from tcg.audit_events where action='SHOPIFY_PRICE_SYNCED'")==1
        assert await db.fetchval('select store_price_minor from tcg.inventory_items where id=$1',ids[4])==1500
        # 14 Dec 2026: one listing at a time (a seller's price change is sent in the request that saves it).
        await db.execute('reset role')
        single=(Path(__file__).parents[1]/'database/migrations/20261214160000_shopify_price_single_listing.sql').read_text()
        await db.execute(single);await db.execute(single)
        for function in ('tcg.shopify_price_sync_candidate(uuid)','tcg.record_shopify_price_written(uuid,uuid,uuid,text,bigint,text)'):
            assert await db.fetchval("select has_function_privilege('tcg_api',$1,'execute')",function)
            for role in ('anon','authenticated','service_role','tcg_auditor'):
                assert not await db.fetchval("select has_function_privilege($1,$2,'execute')",role,function)
        await db.execute("set role tcg_api")
        one=await db.fetchval('select tcg.shopify_price_sync_candidate($1)',ids[4])
        assert one['link_id']==str(link) and one['sync_state']=='PUBLISHED' and not one['pooled'] and not one['reserved']
        assert one['store_price_minor']==1500==one['synced_price_minor'] and not one['eligible']
        assert await db.fetchval('select tcg.shopify_price_sync_candidate($1)',uuid4()) is None
        await db.execute("update tcg.inventory_items set store_price_minor=1700,version=version+1 where id=$1",ids[4])
        one=await db.fetchval('select tcg.shopify_price_sync_candidate($1)',ids[4])
        batch=await db.fetchval('select tcg.shopify_price_sync_candidates(25)')
        assert one['eligible'] and len(batch)==1
        assert all(one[key]==batch[0][key] for key in batch[0]),'One-listing read disagrees with the batch'
        variant=await db.fetchval('select shopify_variant_gid from tcg.shopify_inventory_links where id=$1',link)
        written='select tcg.record_shopify_price_written($1,$2,$3,$4,$5,$6)'
        # Shopify was given the saved price, or what the link already records: nothing to mark.
        assert (await db.fetchval(written,link,owner,ids[4],variant,1700,'fixture'))['status']=='CURRENT'
        assert (await db.fetchval(written,link,owner,ids[4],variant,1500,'fixture'))['status']=='CURRENT'
        assert (await db.fetchval(written,link,owner,ids[4],'gid://shopify/ProductVariant/other',1200,'fixture'))['status']=='IGNORED'
        assert (await db.fetchval(written,link,uuid4(),ids[4],variant,1200,'fixture'))['status']=='IGNORED'
        assert await db.fetchval('select synced_price_minor from tcg.shopify_inventory_links where id=$1',link)==1500
        # An older price reached Shopify after a newer one was recorded: the link says what Shopify holds.
        await db.execute("update tcg.shopify_inventory_links set synced_price_minor=1700 where id=$1",link)
        assert not await db.fetchval('select tcg.shopify_price_sync_candidates(25)')
        before=await db.fetchval('select version from tcg.shopify_inventory_links where id=$1',link)
        assert (await db.fetchval(written,link,owner,ids[4],variant,1200,'fixture'))['status']=='RECORDED'
        assert await db.fetchrow('select synced_price_minor,version from tcg.shopify_inventory_links where id=$1',link)==(1200,before+1)
        assert await db.fetchval("select count(*) from tcg.audit_events where action='SHOPIFY_PRICE_WRITE_RECORDED'")==1
        again=await db.fetchval('select tcg.shopify_price_sync_candidates(25)')
        assert len(again)==1 and again[0]['store_price_minor']==1700,'The current price is not sent again'
        assert await db.fetchval('select store_price_minor from tcg.inventory_items where id=$1',ids[4])==1700
        await db.execute("update tcg.shopify_inventory_links set listing_key='shopify-pool:fixture' where id=$1",link)
        one=await db.fetchval('select tcg.shopify_price_sync_candidate($1)',ids[4])
        assert one['pooled'] and not one['eligible']
        assert (await db.fetchval(written,link,owner,ids[4],variant,1300,'fixture'))['status']=='IGNORED'
        await db.execute("update tcg.shopify_inventory_links set listing_key='single:fixture',synced_price_minor=1700 where id=$1",link)
        await db.execute("update tcg.inventory_items set store_price_minor=1500,version=version-1 where id=$1",ids[4])
        await db.execute("update tcg.shopify_inventory_links set synced_price_minor=1500 where id=$1",link)
        await db.execute("select set_config('tcg.user_id',$1,false)",str(owner))
        assert await db.fetchval('select count(*) from tcg.reference_sealed_products')==1
        assert await db.fetchval('select count(*) from tcg.reference_market_history')==3
        try:
            await db.execute(WRITE_SQL,*sealed_args)
            raise AssertionError('Non-admin replaced sealed price evidence')
        except asyncpg.InsufficientPrivilegeError:pass
        assert await db.fetchval('select count(*) from tcg.catalogue_job_runs')==0
        try:
            await db.execute("insert into tcg.catalogue_job_runs(job,actor_user_id,status) values('SHOPIFY_SYNC',$1,'RUNNING')",owner)
            raise AssertionError('Non-admin created an operational receipt')
        except asyncpg.InsufficientPrivilegeError:pass
        await db.execute("select set_config('tcg.user_id','',false)")
        assert await db.fetchval('select count(*) from tcg.reference_sealed_products')==0
        # Both Dragon Ball systems use their own explicit cross-provider IDs,
        # with the same cached catalogue reader and no inventory dependency.
        await db.execute("select set_config('tcg.user_id',$1,false)",str(actor))
        for system in ('DRAGON_BALL_SUPER_MASTERS','DRAGON_BALL_SUPER_FUSION_WORLD'):
            await db.execute('insert into tcg.collectible_systems values($1)',system)
            db_record=dict(record,system_code=system)
            db_product=dict(product,system_code=system,evidence={'cardmarket_product_id':'12'})
            await save_sealed_set(db,db_record,[db_product])
            value=('CardTrader',system,'Unknown','12',[{'source':'CARDMARKET_BULK','price_gbp_minor':8000,
                   'observed_at':now.isoformat(),'valuation_role':'MIXED_LANGUAGE_REFERENCE'}],8000,8000,now,now,now+timedelta(days=1))
            await db.execute(WRITE_SQL,*value)
            sql,params=product_query(owner_id=owner,product_type='SEALED',system_code=system)
            found=await db.fetch(sql,*params)
            assert len(found)==1 and found[0]['market_value_minor']==8000 and found[0]['owned_quantity']==0
            coverage=[r for r in await db.fetch(COVERAGE_SQL) if r['system_code']==system]
            assert len(coverage)==1 and coverage[0]['status']=='MIXED_LANGUAGE_GUIDE'
            assert coverage[0]['priced_at_100_minor_or_more']==1
        assert await db.fetchval('select count(*) from tcg.inventory_items')==6
        # The shared guide remains visible with no owned or canonical product.
        # Actual SQL also verifies source priority, freshness, identity and RLS.
        await db.execute('''insert into tcg.reference_sets(provider,system_code,language,set_id,name)
          values('TCGdex','POKEMON_TCG','English','sv01','Scarlet & Violet');
          insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,source_url)
          values('TCGdex','POKEMON_TCG','English','sv01-001','sv01','Pineco','001/198','https://api.tcgdex.net/v2/en/cards/sv01-001')''')
        from app.pokemon_catalogue_market import WRITE_SQL as GUIDE_SQL
        identity=dict(name='Pineco',set_id='sv01',card_number='001/198',set_name='Scarlet & Violet')
        quote=dict(source='CARDMARKET_CATALOGUE',price_gbp_minor=8,observed_at=now.isoformat(),reference_identity=identity)
        guide_args=('TCGdex','POKEMON_TCG','English','sv01-001',[quote],8,38,now,now,now+timedelta(days=1),*identity.values())
        await db.execute(GUIDE_SQL,*guide_args);await db.execute(GUIDE_SQL,*guide_args)
        assert await db.fetchval("select count(*) from tcg.reference_market_history where provider_id='sv01-001'")==1
        for owner_filter in ('all','not_owned'):
            for sort in ('newest','value_asc','value_desc'):
                sql,args=product_query(owner_id=owner,q='Pineco',owned=owner_filter,sort=sort)
                found=await db.fetch(sql,*args)
                assert len(found)==1 and found[0]['owned_quantity']==0 and found[0]['catalogue_id'] is None
                assert found[0]['market_value_minor']==8 and found[0]['market_value_high_minor']==38
                assert found[0]['market_value_source']=='CARDMARKET_CATALOGUE' and not found[0]['market_refresh_needed']
        sql,args=product_query(owner_id=owner,q='Pineco')
        await db.execute(CARD_PRICE_SQL,'TCGdex','POKEMON_TCG','English','sv01-001',support,None,None,now,now,now+timedelta(days=1))
        assert (await db.fetch(sql,*args))[0]['market_value_minor']==8,'US context erased a catalogue guide'
        await db.execute("update tcg.reference_cards set name='Changed' where provider_id='sv01-001'")
        changed_sql,changed_args=product_query(owner_id=owner,q='Changed')
        assert (await db.fetch(changed_sql,*changed_args))[0]['market_value_minor'] is None
        later=list(guide_args);later[8]=now+timedelta(seconds=1);later[5]=99;later[6]=99
        await db.execute(GUIDE_SQL,*later)
        assert await db.fetchval('select market_value_minor from tcg.reference_catalogue_prices')==8
        await db.execute("update tcg.reference_cards set name='Pineco' where provider_id='sv01-001'")
        fresh=[dict(source='TCGDEX_CARDMARKET',price_gbp_minor=10,observed_at=now.isoformat())]
        await db.execute(CARD_PRICE_SQL,'TCGdex','POKEMON_TCG','English','sv01-001',fresh,10,10,now,now,now+timedelta(days=1))
        assert (await db.fetch(sql,*args))[0]['market_value_minor']==10,'A broad guide replaced an exact variant'
        await db.execute("update tcg.reference_market_prices set pricing_updated_at=now()-interval '8 days' where provider_id='sv01-001'")
        assert (await db.fetch(sql,*args))[0]['market_value_minor']==8
        total_before=sum(r['products'] for r in await db.fetch(COVERAGE_SQL))
        await db.execute("update tcg.reference_catalogue_prices set pricing_updated_at=now()-interval '8 days'")
        assert (await db.fetch(sql,*args))[0]['market_value_minor'] is None
        # Actual query ordering must see shared display prices BEFORE paging,
        # while stale history stays outside numeric value sorts.
        shared_key=(await db.fetch(sql,*args))[0]['key']
        proposed={shared_key:dict(key=shared_key,market_value_minor=123,market_value_high_minor=None,
          pricing_updated_at=now,basis_condition='English · Near Mint',market_value_source='SHARED_CATALOGUE_REFERENCE',
          shared_price=dict(status='CONDITION_REFERENCE',market_value_minor=123,label='Near-mint reference',physical_valuation_eligible=False))}
        for sort in ('value_asc','value_desc'):
            priced_sql,priced_args=product_query(owner_id=owner,q='Pineco',sort=sort,shared_prices=proposed,limit=1)
            priced=await db.fetch(priced_sql,*priced_args)
            assert len(priced)==1 and priced[0]['market_value_minor']==123
            assert priced[0]['shared_price']['physical_valuation_eligible'] is False
            assert priced[0]['catalogue_id'] is None and priced[0]['owned_quantity']==0
        assert sum(r['products'] for r in await db.fetch(COVERAGE_SQL))==total_before,'Stale references disappeared from full coverage'
        await db.execute("select set_config('tcg.user_id',$1,false)",str(owner))
        assert await db.fetchval('select count(*) from tcg.reference_catalogue_prices')==1
        try:
            await db.execute(GUIDE_SQL,*guide_args)
            raise AssertionError('Non-admin replaced catalogue guide evidence')
        except asyncpg.InsufficientPrivilegeError:pass
        await db.execute("select set_config('tcg.user_id','',false)")
        assert await db.fetchval('select count(*) from tcg.reference_catalogue_prices')==0
        await db.execute('reset role')
        for role in ('anon','authenticated'):
            assert not await db.fetchval("select has_table_privilege($1,'tcg.reference_catalogue_prices','SELECT')",role)
        # Digital catalogue entries stay visible in total coverage, with an
        # explicit N/A resale reason, including entries without artwork.
        await db.execute("""insert into tcg.reference_sets(provider,system_code,language,set_id,name)
          values('TCGdex','POKEMON_TCG','English','A1','Genetic Apex');
          insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,source_url)
          values('TCGdex','POKEMON_TCG','English','A1-001','A1','Bulbasaur','001/226','https://api.tcgdex.net/v2/en/cards/A1-001');""")
        from app.catalogue_coverage import coverage_summary
        measured=await db.fetch(COVERAGE_SQL)
        # Only a counted value can be "one pound or more"; a status without a
        # value (digital, missing, stale) never is.
        assert all(0<=r['priced_at_100_minor_or_more']<=r['products'] for r in measured)
        assert all(r['priced_at_100_minor_or_more']==0 for r in measured if r['status'] not in
                   {'REFERENCE_AVAILABLE','ASKING_BASED_MARKET_VALUE','MIXED_LANGUAGE_GUIDE'})
        digital=coverage_summary(measured)
        # Every physical card line is listed once, each card in exactly one tier.
        physical={(g['system_code'],g['language']) for g in digital['by_game'] if g['kind']=='CARD'
                  and g['total']>g['status_counts'].get('NOT_APPLICABLE_DIGITAL',0)}
        assert {(l['system_code'],l['language']) for l in digital['by_line']}==physical
        assert len(digital['by_line'])==len(physical)
        for line in digital['by_line']:
            assert line['exact']+line['guide']+line['none']==line['released']==line['stored']
            assert sum(line['none_by_reason'].values())==line['none']
            assert type(line['priced_at_100_minor_or_more']) is int
        assert digital['non_physical_cards']==1
        assert digital['by_kind']['CARD']['total']==digital['physical_cards']['total']+1
        assert digital['by_kind']['CARD']['priced']==digital['physical_cards']['priced']
        await db.execute("update tcg.reference_sets set name='Another physical release' where set_id='A1'")
        assert coverage_summary(await db.fetch(COVERAGE_SQL))['non_physical_cards']==0

        # Reproduce the production growth bug against all three real triggers.
        # Only FX retrieval time changes: current freshness must advance but
        # immutable evidence must not accumulate duplicate observations.
        await db.execute("set role tcg_api")
        await db.execute("select set_config('tcg.user_id',$1,false)",str(actor))
        for table,provider_id in (
            ('reference_market_prices','sv01-001'),
            ('reference_catalogue_prices','sv01-001'),
            ('reference_sealed_market_prices','12'),
        ):
            predicate="system_code='POKEMON_TCG' and provider_id=$1"
            original_history=await db.fetch('select id,quotes from tcg.reference_market_history order by id')
            base_quote=(await db.fetchval(f'select quotes from tcg.{table} where {predicate}',provider_id))[0]
            before=await db.fetchval('select count(*) from tcg.reference_market_history')
            for minute in range(1,6):
                repeated=dict(base_quote,fx_retrieved_at=(now+timedelta(minutes=minute)).isoformat())
                await db.execute(f'update tcg.{table} set quotes=$2,checked_at=$3 where {predicate}',
                                 provider_id,[repeated],now+timedelta(minutes=minute))
            assert await db.fetchval('select count(*) from tcg.reference_market_history')==before,table
            cached=await db.fetchval(f'select quotes from tcg.{table} where {predicate}',provider_id)
            assert cached==[repeated],'Latest FX retrieval metadata was discarded from the cache'
            assert await db.fetch('select id,quotes from tcg.reference_market_history order by id')==original_history
            # Keep original prices, source dates, identity, eligibility, FX rate
            # and FX publication changes in history even at the same GBP price.
            evidence_changes={
                'original_minor':999,'product_id':'different-product',
                'observed_at':(now+timedelta(minutes=6)).isoformat(),
                'fx_rate_to_gbp':'0.82','fx_effective_at':now.isoformat(),
                'finish':'Reverse Holo','physical_valuation_eligible':False,
                'reference_identity':{'name':'changed-reference'},
            }
            for field,value in evidence_changes.items():
                repeated=dict(repeated,**{field:value})
                await db.execute(f'update tcg.{table} set quotes=$2 where {predicate}',provider_id,[repeated])
                before+=1
                assert await db.fetchval('select count(*) from tcg.reference_market_history')==before,(table,field)
            # A range/timestamp change is not an FX-only retry.
            for column,value in (('market_value_high_minor',9999),('market_value_minor',7),
                                 ('pricing_updated_at',now+timedelta(seconds=10))):
                repeated=dict(repeated,fx_retrieved_at=str(uuid4()))
                await db.execute(f'update tcg.{table} set quotes=$2,{column}=$3 where {predicate}',provider_id,[repeated],value)
                before+=1
                assert await db.fetchval('select count(*) from tcg.reference_market_history')==before,(table,column)
            try:
                await db.execute('delete from tcg.reference_market_history')
                raise AssertionError('API deleted immutable history after the growth fix')
            except asyncpg.InsufficientPrivilegeError:pass
        # A connected primary may reject writes. Check real session and
        # transaction read-only modes without attempting any business write.
        assert await db.fetchval(DATABASE_WRITE_READY_SQL) is True
        await db.execute('set default_transaction_read_only=on')
        assert await db.fetchval(DATABASE_WRITE_READY_SQL) is False
        await db.execute('set default_transaction_read_only=off')
        async with db.transaction(readonly=True):
            assert await db.fetchval(DATABASE_WRITE_READY_SQL) is False
        assert await db.fetchval(DATABASE_WRITE_READY_SQL) is True

        # Archival requires the admin role, complete content match and external
        # restore receipt. A stale archive must never clear newly changed rows.
        archive_call='select tcg.archive_verified_reference_history($1,$2,$3,$4,$5,$6,$7,$8)'
        args=['disposable-ci-archive',now+timedelta(days=1),1,'0'*64,
              'disposable-ci-file','https://drive.google.com/file/d/disposable-ci-file',
              '1'*64,now]
        try:
            await db.fetchval(archive_call,*args)
            raise AssertionError('API executed history archival')
        except asyncpg.InsufficientPrivilegeError:pass
        await db.execute('reset role')
        cache_tables=['reference_market_prices','reference_catalogue_prices','reference_sealed_market_prices']
        caches_before=[await db.fetch(f'select row_to_json(t)::text as row from tcg.{t} t order by row_to_json(t)::text') for t in cache_tables]
        inventory_before=await db.fetch('select row_to_json(t)::text as row from tcg.inventory_items t order by id')
        row=await db.fetchrow('''select count(*) as count,max(recorded_at) as cutoff,
            encode(sha256(convert_to(string_agg(encode(sha256(convert_to(row_to_json(h)::text,'UTF8')),'hex'),'' order by id),'UTF8')),'hex') as root
            from tcg.reference_market_history h''')
        args[1]=row['cutoff'];args[2]=row['count'];args[3]=row['root']
        for invalid_count,invalid_root in ((row['count']+1,row['root']),(row['count'],'0'*64)):
            invalid=list(args);invalid[2]=invalid_count;invalid[3]=invalid_root
            try:
                await db.fetchval(archive_call,*invalid)
                raise AssertionError('Mismatched backup cleared history')
            except asyncpg.RaiseError:pass
            assert await db.fetchval('select count(*) from tcg.reference_market_history')==row['count']
        try:
            async with db.transaction():
                await db.execute("update tcg.reference_market_history set market_value_minor=coalesce(market_value_minor,0)+1 where id=(select id from tcg.reference_market_history limit 1)")
                await db.fetchval(archive_call,*args)
                raise AssertionError('Changed evidence passed the archive guard')
        except asyncpg.RaiseError:pass
        assert await db.fetchval(archive_call,*args)>0
        assert await db.fetchval('select count(*) from tcg.reference_market_history')==0
        assert await db.fetchval('select row_count from tcg.reference_history_archives where archive_id=$1',args[0])==row['count']
        assert caches_before==[await db.fetch(f'select row_to_json(t)::text as row from tcg.{t} t order by row_to_json(t)::text') for t in cache_tables]
        assert inventory_before==await db.fetch('select row_to_json(t)::text as row from tcg.inventory_items t order by id')
        await db.execute('set role tcg_api')
        try:
            await db.fetch('select * from tcg.reference_history_archives')
            raise AssertionError('API read private archive receipts')
        except asyncpg.InsufficientPrivilegeError:pass

    finally:await db.close()
    print('PASS: real sealed query, replay, set previews, publication gating/backoff, price finalization/audit, migrations and RLS')


asyncio.run(main())
