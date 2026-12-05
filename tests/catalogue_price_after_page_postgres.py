"""Old vs new catalogue page SQL on real PostgreSQL: identical rows.

1 Dec 2026: the browse/owned pages priced every catalogue entry (~77k rows,
two price tables with jsonb identity checks) before sorting and keeping ten.
``SOURCE_CTE`` now splits identity facts (``entry_identities``) from the price
joins (``entries``) and non-value pages choose their rows first, then price
only those. This test keeps a frozen copy of the previous SQL (taken from
main at b691978) and requires, for two owners under RLS:

* the whole ``entries`` relation, every column of every row, is identical;
* GAMES_SQL and SETS_SQL are identical;
* every page shape (browse, owned, not owned, filters, text and number
  search, books, sealed, every sort including value sorts and shared prices,
  several offsets) returns identical rows in identical order.

The fixture adds price rows for every join condition (fresh, stale, expired,
singleton rarity, bulk identity, excluded guide sources, sealed, refresh
flags) and ties in release date and name. The price tables carry the same
primary keys as production; the rewrite relies on them (one price row per
entry). Disposable database only: no production DSN is accepted.
"""
import argparse
import asyncio
import json
import os
import re
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg

from app import catalogue_browser as browser
from app.catalogue_browser import GAME_CASE, product_query
from app.unlinked_items import UNLINKED_VARIANTS_SQL
from app.db import _init_connection
from catalogue_r2_cache_postgres import seed, authorized, ACTOR_A, ACTOR_B, OWNER_A, OWNER_B

# Frozen copy of catalogue_browser.SOURCE_CTE before the split (main b691978).
LEGACY_SOURCE_CTE = r"""with reference_base as not materialized (
 select r.provider,r.system_code,r.language,r.provider_id,r.set_id,r.name,
        r.card_number,r.rarity,r.image_url,r.source_url,
        s.name as set_name,s.release_date,{GAME_CASE} as game
 from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id)
 where (s.release_date is null or s.release_date<=current_date)
), links as (
 select r.provider,r.system_code,r.language,r.provider_id,m.catalogue_id
 from reference_base r join tcg.provider_catalogue_mappings m
 on m.source_provider=r.provider and m.system_code=r.system_code
 and m.provider_language=r.language and m.provider_id=r.provider_id
 and m.provider_entity_type='CARD_PRINTING' and m.provider_variant_key='' and m.match_status='VERIFIED'
 left join tcg.catalogue_product_profiles link_profile on link_profile.catalogue_id=m.catalogue_id
 where coalesce(link_profile.system_code,'') not in ('SPORTS_CARDS','FIGURES') or link_profile.identity_status='VERIFIED'
 union
 select r.provider,r.system_code,r.language,r.provider_id,p.id
 from reference_base r join tcg.catalogue_products p
 on p.product_type='CARD' and p.game=r.game and p.name=r.name
 and p.set_name=r.set_name and p.card_number=r.card_number and p.language=r.language
 and p.variant=r.provider_id and p.rarity=coalesce(nullif(r.rarity,''),'Unknown')
 left join tcg.catalogue_product_profiles link_profile on link_profile.catalogue_id=p.id
 where coalesce(link_profile.system_code,'') not in ('SPORTS_CARDS','FIGURES') or link_profile.identity_status='VERIFIED'
), exact_links as (
 select provider,system_code,language,provider_id,(array_agg(catalogue_id))[1] as catalogue_id
 from links group by provider,system_code,language,provider_id having count(distinct catalogue_id)=1
), entries as (
 select 'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id)) as key,
        l.catalogue_id,'CARD'::text as product_type,r.system_code,r.game,r.name,r.set_name,
        r.set_id,r.card_number,r.provider_id as variant,r.rarity,r.language,r.image_url,
        r.release_date,r.provider,r.provider_id,r.source_url,'REFERENCE'::text as source_kind,
        coalesce(case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) then m.market_value_minor end,b.market_value_minor) as reference_value_minor,
        case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) and m.market_value_minor is not null
          then m.market_value_high_minor else b.market_value_high_minor end as reference_value_high_minor,
        case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) and m.market_value_minor is not null
          then m.pricing_updated_at else coalesce(b.pricing_updated_at,m.pricing_updated_at) end as reference_pricing_updated_at,
        case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) and m.market_value_minor is not null then m.quotes
          else coalesce(b.quotes,'[]'::jsonb)||case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) then m.quotes else '[]'::jsonb end end as market_quotes,
        (r.provider='TCGdex' and r.system_code='POKEMON_TCG' and r.language in ('English','Japanese')
          and b.market_value_minor is null
          and (m.expires_at is null or m.expires_at<=now() or m.refresh_revision<3)) as market_refresh_needed
 from reference_base r left join exact_links l using(provider,system_code,language,provider_id)
 left join tcg.reference_market_prices m
 on (m.provider,m.system_code,m.language,m.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 and (coalesce(m.quotes->0->>'match_basis','')<>'CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID'
      or r.rarity is not distinct from m.quotes->0->>'reference_rarity')
 and (coalesce(m.quotes->0->>'source','')<>'CARDMARKET_BULK_SINGLES'
      or m.quotes->0->'reference_identity'=jsonb_build_object(
        'name',r.name,'set_id',r.set_id,'card_number',r.card_number,'set_name',r.set_name))
 left join tcg.reference_catalogue_prices b
 on (b.provider,b.system_code,b.language,b.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 and b.pricing_updated_at>=now()-interval '7 days' and b.expires_at>now()
 -- Derived models and asking-only figures are not sourced market values.
 -- Retain their historical records, not their catalogue value display.
 and b.quotes->0->>'source' not in (
   'DROP_RATE_COMPUTED_MARKET_V1','CARDTRADER_EXPANSION_ASKING',
   'TCGCSV_TCGPLAYER_CATALOGUE')
 and b.quotes->0->'reference_identity'=jsonb_build_object(
   'name',r.name,'set_id',r.set_id,'card_number',r.card_number,'set_name',r.set_name)
 union all
 select 's:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id)),
        null::uuid,'SEALED'::text,r.system_code,{GAME_CASE},r.name,s.name,r.set_id,
        null::text,r.provider||' sealed '||r.provider_id,r.product_type,r.language,r.image_url,
        s.release_date,r.provider,r.provider_id,r.source_url,'SEALED_REFERENCE'::text,
        case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) then m.market_value_minor end,
        case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) then m.market_value_high_minor end,
        m.pricing_updated_at,case when (m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()) then m.quotes else '[]'::jsonb end,false
 from tcg.reference_sealed_products r join tcg.reference_sets s using(provider,system_code,language,set_id)
 left join tcg.reference_sealed_market_prices m using(provider,system_code,language,provider_id)
 where s.release_date is null or s.release_date<=current_date
 union all
 select 'c:'||p.id::text,p.id,case when pr.collectible_type='SEALED' then 'SEALED' else p.product_type end,pr.system_code,p.game,p.name,p.set_name,
        coalesce(nullif(pr.set_code,''),p.set_name),p.card_number,p.variant,p.rarity,
        coalesce(p.language,'Unknown'),null::text,pr.release_date,''::text,''::text,null::text,'CATALOGUE'::text,
        null::bigint,null::bigint,null::timestamptz,'[]'::jsonb,false
 from tcg.catalogue_products p left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
 where (p.product_type in ('CARD','SEALED','FIGURE') or (p.product_type='COLLECTION' and pr.collectible_type='SEALED')
          or (p.product_type='COMIC' and pr.collectible_type='COMIC'
               and pr.system_code in ('MARVEL_COMICS','DC_COMICS','OTHER_COMICS','MANGA')))
   and (pr.release_date is null or pr.release_date<=current_date)
   and (coalesce(pr.system_code,'') not in ('SPORTS_CARDS','FIGURES') or pr.identity_status='VERIFIED')
   and p.variant not in {UNLINKED_VARIANTS_SQL}
   and not exists(select 1 from exact_links l where l.catalogue_id=p.id)
), owned as (
 select i.catalogue_id,count(*)::int as quantity,sum(i.market_value_minor) as owned_value_minor,
        count(*) filter(where i.market_value_minor is null)::int as unknown_values
 from tcg.inventory_items i where i.owner_id=$1 and i.status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
 group by i.catalogue_id
)
""".replace('{GAME_CASE}', GAME_CASE).replace('{UNLINKED_VARIANTS_SQL}', UNLINKED_VARIANTS_SQL)

NEW_SELECTED = "from entry_identities e left join owned o on o.catalogue_id=e.catalogue_id"
OLD_SELECTED = "from entries e left join owned o on o.catalogue_id=e.catalogue_id"
NEW_PAGE = re.compile(
    re.escape(browser.PAGE_PRICED_HEAD) + r"(?P<order>.+?)\)\+(?P<offset>\$\d+) as ordinal"
    + re.escape(browser.PAGE_PRICED_FROM), re.S)


def legacy(query: str) -> str:
    """The same statement as product_query produced before the split."""
    source_end = query.index('\n)\n', query.index(', owned as (')) + 3
    new_source, rest = query[:source_end], query[source_end:]
    # Only the CTE body differs; a bound reference filter is carried over.
    found = re.search(r"where \(s\.release_date is null or s\.release_date<=current_date\)(.*?)\n\), links as", new_source, re.S)
    extra = found.group(1) if found else ''
    # 5 Dec 2026: a text-bounded name search computes its reference cards once
    # (materialized); the rows must be the same as the inlined legacy statement's.
    new_source = new_source.replace("\nwith reference_base as materialized (",
                                    "\nwith reference_base as not materialized (", 1)
    assert (new_source.replace(extra, '', 1) if extra else new_source) == browser.SOURCE_CTE
    old_source = LEGACY_SOURCE_CTE
    if extra:
        old_source = old_source.replace('where (s.release_date is null or s.release_date<=current_date)',
            'where (s.release_date is null or s.release_date<=current_date)' + extra, 1)
    if 'selected_page as materialized (' in rest:
        assert rest.count(NEW_SELECTED) == 1 and len(NEW_PAGE.findall(rest)) == 1, rest
        rest = rest.replace(NEW_SELECTED, OLD_SELECTED)
        rest = NEW_PAGE.sub(lambda m: f"select e.*,row_number() over(order by {m['order']})+{m['offset']} as ordinal from selected_page e", rest)
    return old_source + rest


async def install_cases(db):
    """Price rows for each join rule, plus ties, in the disposable database."""
    await db.execute("""
      alter table tcg.reference_sealed_products add primary key(provider,system_code,language,provider_id);
      alter table tcg.reference_sealed_market_prices add primary key(provider,system_code,language,provider_id);
      insert into tcg.reference_sets(provider,system_code,language,set_id,name,release_date)
      select 'Edge',sys,'English','edge-'||n,'Edge Set '||n,
        case when n%7=0 then null when n%11=0 then current_date+5 else current_date-(n%5) end
      from generate_series(1,40) n,
        (values('POKEMON_TCG'),('ONE_PIECE_CARD_GAME')) systems(sys);
      insert into tcg.reference_sets(provider,system_code,language,set_id,name,release_date)
      values('TCGdex','POKEMON_TCG','Japanese','edge-jp','Edge JP',current_date-2);
      insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity,image_url,source_url)
      select 'Edge',sys,'English',sys||'-'||n,'edge-'||(n%40+1),
        -- Repeated names and release dates force the key tie-break.
        'Card '||(n%37),lpad((n%60)::text,3,'0')||'/060',
        case n%4 when 0 then 'Rare' when 1 then '' when 2 then null else 'Common' end,
        'https://edge.invalid/'||n||'.webp','https://edge.invalid/'||n
      from generate_series(1,2400) n,(values('POKEMON_TCG'),('ONE_PIECE_CARD_GAME')) systems(sys);
      insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity)
      select 'TCGdex','POKEMON_TCG',lang,'tcgdex-'||n,case when lang='English' then 'cache-fixture' else 'edge-jp' end,
        'Dex '||n,n||'/100','Common'
      from generate_series(1,60) n,(values('English'),('Japanese')) l(lang);
      -- Market rows: fresh, stale, expired, no value, singleton and bulk rules.
      insert into tcg.reference_market_prices(provider,system_code,language,provider_id,market_value_minor,
        market_value_high_minor,pricing_updated_at,expires_at,refresh_revision,quotes)
      select provider,system_code,language,provider_id,
        case when n%9=0 then null else n*3 end, n*4,
        case n%5 when 0 then now()-interval '8 days' else now()-interval '1 hour' end,
        case n%6 when 0 then now()-interval '1 hour' when 1 then null else now()+interval '1 day' end,
        case n%4 when 0 then null when 1 then 2 else 5 end,
        case n%8
          when 0 then jsonb_build_array(jsonb_build_object('source','TCGDEX_CARDMARKET',
            'match_basis','CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID','reference_rarity',rarity))
          when 1 then jsonb_build_array(jsonb_build_object('source','TCGDEX_CARDMARKET',
            'match_basis','CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID','reference_rarity','Other'))
          when 2 then jsonb_build_array(jsonb_build_object('source','CARDMARKET_BULK_SINGLES',
            'reference_identity',jsonb_build_object('name',name,'set_id',set_id,'card_number',card_number,'set_name',set_name)))
          when 3 then jsonb_build_array(jsonb_build_object('source','CARDMARKET_BULK_SINGLES',
            'reference_identity',jsonb_build_object('name','Wrong','set_id',set_id,'card_number',card_number,'set_name',set_name)))
          when 4 then jsonb_build_array(jsonb_build_object('source','TCGCSV_TCGPLAYER_CATALOGUE'))
          when 5 then '[]'::jsonb
          else jsonb_build_array(jsonb_build_object('source','TCGDEX_CARDMARKET','valuation_role','MIXED_NON_ENGLISH_REFERENCE'),
                                 jsonb_build_object('source','TCGDEX_TCGPLAYER'))
        end
      from (select r.*,s.name as set_name,row_number() over(order by r.provider,r.system_code,r.language,r.provider_id) n
            from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id)
            where r.provider in ('Edge','TCGdex') and r.provider_id not like 'fixture-%') x
      where n%3<>0;
      -- Guide rows: matching, wrong identity, excluded sources, stale, expired.
      insert into tcg.reference_catalogue_prices(provider,system_code,language,provider_id,market_value_minor,
        market_value_high_minor,pricing_updated_at,expires_at,quotes)
      select provider,system_code,language,provider_id,n*5,n*6,
        case n%7 when 0 then now()-interval '9 days' else now()-interval '2 hours' end,
        case n%10 when 0 then now()-interval '1 minute' else now()+interval '2 days' end,
        jsonb_build_array(jsonb_build_object(
          'source',(array['CARDMARKET_CATALOGUE','DROP_RATE_COMPUTED_MARKET_V1','CARDTRADER_EXPANSION_ASKING',
                          'TCGCSV_TCGPLAYER_CATALOGUE','POKEWALLET_POKEMON_CARDMARKET_CATALOGUE','CARDMARKET_BULK_SINGLES'])[n%6+1],
          'reference_identity',case when n%11=0 then jsonb_build_object('name','Wrong')
            else jsonb_build_object('name',name,'set_id',set_id,'card_number',card_number,'set_name',set_name) end))
      from (select r.*,s.name as set_name,row_number() over(order by r.provider_id desc,r.system_code,r.language) n
            from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id)
            where r.provider in ('Edge','TCGdex') and r.provider_id not like 'fixture-%') x
      where n%2=0;
      insert into tcg.reference_sealed_products(provider,system_code,language,provider_id,set_id,name,product_type)
      select 'Edge','POKEMON_TCG','English','box-'||n,'edge-'||(n%40+1),'Box '||(n%13),'BOOSTER_BOX'
      from generate_series(1,300) n;
      insert into tcg.reference_sealed_market_prices
      select 'Edge','POKEMON_TCG','English','box-'||n,n*100,n*120,
        case when n%4=0 then now()-interval '10 days' else now()-interval '1 hour' end,
        jsonb_build_array(jsonb_build_object('source','CARDMARKET_BULK','n',n)),
        case when n%5=0 then now()-interval '1 hour' else now()+interval '1 day' end
      from generate_series(1,300) n where n%3<>0;
      -- Canonical products: exact name link, ambiguous pair, comics, sports.
      insert into tcg.catalogue_products(id,product_type,game,name,set_name,card_number,variant,rarity,language)
      select md5('edge-link-'||r.provider_id)::uuid,'CARD','Pokemon',r.name,s.name,r.card_number,r.provider_id,
        coalesce(nullif(r.rarity,''),'Unknown'),'English'
      from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id),
        generate_series(1,1) n
      where r.provider='Edge' and r.system_code='POKEMON_TCG' and r.provider_id in
        ('POKEMON_TCG-10','POKEMON_TCG-20','POKEMON_TCG-30');
      insert into tcg.catalogue_products(id,product_type,game,name,set_name,card_number,variant,rarity,language)
      select md5('edge-comic-'||n)::uuid,case when n%3=0 then 'COMIC' when n%3=1 then 'SEALED' else 'CARD' end,
        'Other','Item '||(n%9),'Edge Comics',n::text,'v'||n,'Unknown',case when n%2=0 then null else 'English' end
      from generate_series(1,90) n;
      insert into tcg.catalogue_product_profiles(catalogue_id,system_code,collectible_type,release_date,identity_status,set_code)
      select md5('edge-comic-'||n)::uuid,
        case when n%3=0 then 'MARVEL_COMICS' when n%5=0 then 'SPORTS_CARDS' else 'OTHER_TCG' end,
        case when n%3=0 then 'COMIC' when n%3=1 then 'SEALED' else 'CARD' end,
        case when n%4=0 then null else current_date-(n%6) end,
        case when n%10=0 then 'VERIFIED' else 'PENDING' end,
        case when n%2=0 then '' else 'SC'||n end
      from generate_series(1,90) n;
      insert into tcg.inventory_items(id,owner_id,catalogue_id,status,market_value_minor)
      select md5('edge-inv-'||n)::uuid,case when n%2=0 then '10000000-0000-0000-0000-000000000001'::uuid
        else '10000000-0000-0000-0000-000000000002'::uuid end,
        case when n%4=0 then md5('edge-link-POKEMON_TCG-10')::uuid else md5('edge-comic-'||(n%90+1))::uuid end,
        (array['DRAFT','INSPECTION','APPROVED','RESERVED','SOLD'])[n%5+1],
        case when n%3=0 then null else n*10 end
      from generate_series(1,160) n;
      analyze;""")


def page_shapes(owner):
    shapes = []
    for limit, offset in ((9, 0), (39, 0), (39, 40), (80, 160)):
        shapes.append(dict(limit=limit, offset=offset))
    for sort in ('name', 'name_desc', 'oldest', 'number', 'newest', 'value_desc', 'value_asc'):
        shapes.append(dict(sort=sort, limit=39))
        shapes.append(dict(sort=sort, owned='owned', limit=19))
    shapes += [
        dict(owned='owned', limit=9), dict(owned='owned', limit=9, offset=9), dict(owned='not_owned', limit=39),
        dict(product_type='SEALED', limit=39), dict(product_type='COMIC', limit=39),
        dict(product_type='CARD', language='English', limit=39),
        dict(system_code='POKEMON_TCG', limit=39), dict(system_code='ONE_PIECE_CARD_GAME', limit=39, offset=39),
        dict(system_code='POKEMON_TCG', set_id='edge-3', limit=39), dict(provider='Edge', limit=39),
        dict(provider='', limit=39), dict(category='TCG', limit=39), dict(category='COMICS', limit=39),
        dict(q='Card 1', limit=39), dict(q='card 12 edge', limit=39), dict(q='Dex', limit=19, sort='value_desc'),
        dict(q='001/060', limit=39), dict(q='020', limit=39), dict(q='Card', bound_reference_text=True, limit=39),
        dict(q='Card 3', bound_reference_text=True, sort='value_asc', limit=39),
        dict(q='Box 4', product_type='SEALED', limit=19), dict(q='OP01-001', limit=9),
        dict(keys=['r:' + 'x' * 32], limit=9),
    ]
    return shapes


async def compare(db, actor, owner):
    async with authorized(db, actor):
        legacy_entries = await db.fetch(LEGACY_SOURCE_CTE + ' select * from entries order by key', owner)
        entries = await db.fetch(browser.SOURCE_CTE + ' select * from entries order by key', owner)
        assert [dict(r) for r in legacy_entries] == [dict(r) for r in entries], 'entries relation changed'
        assert [list(r.keys()) for r in legacy_entries[:1]] == [list(r.keys()) for r in entries[:1]], 'column order changed'
        kinds = {r['source_kind'] for r in entries}
        assert kinds == {'REFERENCE', 'SEALED_REFERENCE', 'CATALOGUE'}, kinds
        priced = sum(r['reference_value_minor'] is not None for r in entries)
        assert 0 < priced < len(entries), priced
        assert any(r['market_refresh_needed'] is None for r in entries), 'null refresh flag not covered'
        for name, sql, args in (('games', browser.GAMES_SQL, [owner]),
                                ('sets', browser.SETS_SQL, [owner, ['POKEMON_TCG'], '', '', 50, 0])):
            old = await db.fetch(LEGACY_SOURCE_CTE + sql[len(browser.SOURCE_CTE):], *args)
            assert [dict(r) for r in old] == [dict(r) for r in await db.fetch(sql, *args)], name
        shared = {e['key']: dict(key=e['key'], market_value_minor=777, market_value_high_minor=999,
                                 pricing_updated_at=None, basis_condition='Shared', market_value_source='SHARED',
                                 shared_price={'v': 1})
                  for e in entries[:400] if e['reference_value_minor'] is None}
        shapes = page_shapes(owner) + [dict(sort='value_desc', shared_prices=shared, limit=39),
                                       dict(sort='value_asc', shared_prices=shared, limit=39, offset=39)]
        compared = 0
        for shape in shapes:
            query, args = product_query(owner_id=owner, **shape)
            old = await db.fetch(legacy(query), *args)
            new = await db.fetch(query, *args)
            assert [dict(r) for r in old] == [dict(r) for r in new], (shape, len(old), len(new))
            compared += 1
            if shape.get('owned') == 'owned' and not shape.get('q'):
                assert new, ('owner fixture has stock', shape)
        return compared, len(entries)


async def main():
    dsn = os.environ['CATALOGUE_R2_CACHE_TEST_DSN']
    parsed = urlsplit(dsn)
    assert parsed.hostname in ('localhost', '127.0.0.1') and parsed.path == '/catalogue_r2_cache_test', 'Refusing a non-disposable database'
    db = await asyncpg.connect(dsn, server_settings={'statement_timeout': '60000', 'TimeZone': 'UTC'})
    await _init_connection(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"), 'Refusing a nonempty database'
        await seed(db)
        await install_cases(db)
        for actor, owner in ((ACTOR_A, OWNER_A), (ACTOR_B, OWNER_B)):
            compared, population = await compare(db, actor, owner)
            print(f'owner {str(owner)[-1]}: {compared} page shapes and {population} entries identical', flush=True)
        # The point of the change: a newest page no longer prices every entry.
        query, args = product_query(owner_id=OWNER_A, limit=9)
        async with authorized(db, ACTOR_A):
            plan = await db.fetchval('explain (analyze, format json) ' + query, *args)
        plan = json.loads(plan) if isinstance(plan, str) else plan
        def scans(node, found):
            if node.get('Relation Name') in ('reference_market_prices', 'reference_catalogue_prices'):
                found.append(node['Actual Rows'] * node.get('Actual Loops', 1))
            for child in node.get('Plans', []):
                scans(child, found)
            return found
        price_rows = scans(plan[0]['Plan'], [])
        assert price_rows and max(price_rows) <= 10, ('newest page priced more than its rows', price_rows)
        # A one-set page must let its filter reach the identity scans (2 Dec
        # 2026: a materialized identity list built every entry first, 14x
        # slower than before for one set). The list is never a CTE scan.
        query, args = product_query(owner_id=OWNER_A, system_code='POKEMON_TCG', set_id='edge-3', limit=9)
        async with authorized(db, ACTOR_A):
            plan = await db.fetchval('explain (format json) ' + query, *args)
        plan = json.loads(plan) if isinstance(plan, str) else plan
        def ctes(node, found):
            if node.get('CTE Name'):
                found.add(node['CTE Name'])
            for child in node.get('Plans', []):
                ctes(child, found)
            return found
        assert 'entry_identities' not in ctes(plan[0]['Plan'], set()), 'identity list was materialized'
    finally:
        await db.close()
    print('PASS: previous and split catalogue SQL agree on every entry, games, sets and page shape for two owners; '
          'a newest page reads at most its own price rows')


if __name__ == '__main__':
    argparse.ArgumentParser(description=__doc__).parse_args()
    asyncio.run(main())
