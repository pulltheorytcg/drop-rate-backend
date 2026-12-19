"""Daily public Cardmarket packaging guides, joined by explicit provider IDs.

These aggregates span languages/conditions. They are reference context, never
exact physical-stock prices, identity approval or a seller's asking price.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

import httpx

from .db import user_connection
from .fx import EcbHistoricalFxProvider
from .reference_market import MAX_AGE, _minor, _time
from .cardmarket_guide_signals import offer_floor_context
from .reference_sealed import category_type

SOURCE = 'CARDMARKET_BULK'
REVISION = 3
# Confirmed public first-party game exports. Unsupported games stay explicit.
GAMES = {'POKEMON_TCG': (6, 'Pokémon'), 'ONE_PIECE_CARD_GAME': (18, 'One Piece'),
         'DRAGON_BALL_SUPER_MASTERS': (13, 'Dragon Ball Super'),
         'DRAGON_BALL_SUPER_FUSION_WORLD': (13, 'Dragon Ball Super')}
BASE = 'https://downloads.s3.cardmarket.com/productCatalog/'
HISTORY_SQL = '''insert into tcg.reference_regional_price_history
 (reference_key,identity_sha256,quotes_sha256,quotes)
 values($1,$2,$3,$4::jsonb)
 on conflict do nothing'''
WRITE_SQL = '''insert into tcg.reference_sealed_market_prices
 (provider,system_code,language,provider_id,quotes,market_value_minor,market_value_high_minor,
  pricing_updated_at,checked_at,expires_at)
 values($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9,$10)
 on conflict(provider,system_code,language,provider_id) do update set
 quotes=excluded.quotes,market_value_minor=excluded.market_value_minor,
 market_value_high_minor=excluded.market_value_high_minor,pricing_updated_at=excluded.pricing_updated_at,
 checked_at=excluded.checked_at,expires_at=excluded.expires_at
 where tcg.reference_sealed_market_prices.checked_at<=excluded.checked_at'''


# Owner decision (4 Dec 2026, consistent with A1 for Magic, Yu-Gi-Oh! and
# Lorcana): an all-language Cardmarket guide is shown with its own file date.
# Cardmarket did not regenerate its public files after 2 Dec 2026 02:41; with
# a 3-day limit every One Piece and Dragon Ball guide would have gone blank on
# 5 Dec. The One Piece and Dragon Ball single-card importers accept a file up
# to 7 days old, and a guide from it lives 7 days from the file's own date
# (every screen shows that date; past 7 days it lapses as before). Sealed and
# Pokemon keep the 3-day limit below.
GUIDE_FILE_MAX_AGE = timedelta(days=7)


def guide_expiry(observed, now):
    """A guide's expiry: 7 days from its file date, never later (download refuses older files)."""
    return observed + GUIDE_FILE_MAX_AGE


async def download(client, path, *, rows_key, now, max_age=timedelta(days=3)):
    async with client.stream('GET', BASE+path) as response:
        response.raise_for_status()
        body=bytearray()
        async for part in response.aiter_bytes():
            body.extend(part)
            if len(body)>32_000_000:raise ValueError('Bulk guide exceeds limit')
    payload=json.loads(body)
    stamp=_time(payload['createdAt'])
    if not now-max_age<=stamp<=now+timedelta(hours=1):
        raise ValueError('Bulk guide is not current')
    rows=payload[rows_key]
    if not isinstance(rows,list) or not 1<=len(rows)<=200000:
        raise ValueError('Invalid bulk guide')
    indexed={}
    for row in rows:
        product_id=str(row.get('idProduct',''))
        if not product_id.isdigit() or int(product_id)<=0 or product_id in indexed:
            raise ValueError('Invalid or duplicate bulk product ID')
        indexed[product_id]=row
    return indexed,stamp


async def quote_for(reference, products, prices, observed, fx, *, game_name):
    # asyncpg may return JSONB as text unless a codec was registered.
    # A JSON representation is not itself a product-ID mapping.
    evidence=reference.get('evidence')
    if isinstance(evidence,str):
        try:evidence=json.loads(evidence)
        except (TypeError,ValueError):return None
    if not isinstance(evidence,dict):return None
    product_id=str(evidence.get('cardmarket_product_id') or '')
    product=products.get(product_id);price=prices.get(product_id)
    if (not product or not price or str(product.get('idProduct'))!=product_id
            or str(price.get('idProduct'))!=product_id):return None
    # These are the exact labels in Cardmarket's public non-singles export;
    # CardTrader calls a Pokémon display a booster box.
    packaging_type={('Pokémon','Pokémon Display'):'BOOSTER_BOX',
                    ('One Piece','One Piece Preconstructed Decks'):'STARTER_DECK',
                    ('Dragon Ball Super','Dragon Ball Super Boosters'):'BOOSTER_PACK',
                    ('Dragon Ball Super','Dragon Ball Super Expansion Sets'):'COLLECTION',
                    ('Dragon Ball Super','Dragon Ball Super Special Packs'):'COLLECTION'}.get(
        (game_name,product.get('categoryName')),category_type(product.get('categoryName'), {'name':game_name}))
    if (str(price.get('idCategory'))!=str(product.get('idCategory')) or packaging_type!=reference['product_type']):
        return None
    try:
        original=_minor(price.get('trend'))
        conversion=await fx.quote(base_currency='EUR',quote_currency='GBP',at=observed)
        gbp=int((Decimal(original)*conversion.rate).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
        if gbp<=0:return None
    except (ValueError,TypeError,InvalidOperation):return None
    floor=offer_floor_context(price,conversion,observed=observed)
    return {'source':SOURCE,'product_id':product_id,'source_field':'trend','original_currency':'EUR',
            'original_minor':original,'price_gbp_minor':gbp,'observed_at':observed.isoformat(),
            'finish':'Sealed product guide','valuation_role':'MIXED_LANGUAGE_REFERENCE',
            'physical_language_confirmed':False,'condition_specific':False,
            'market_scope':'CARDMARKET_EU_AGGREGATED_GUIDE_NOT_RETAIL_RRP',
            'physical_valuation_eligible':False,
            'offer_floor_context':floor,
            'fx_rate_to_gbp':str(conversion.rate),'fx_source':conversion.source,
            'fx_effective_at':conversion.effective_at.isoformat(),'fx_retrieved_at':conversion.retrieved_at.isoformat()}


# How long a written guide is shown. Weekly schedule (the default): one day, as before.
# Daily schedule (TCG_SEALED_PRICES_DAILY_ENABLED): two days, so a run that starts later
# than the day before, or one failed run, does not blank every sealed price; the file
# itself is still refused when older than three days, and every screen also drops a
# guide whose file date is over seven days old.
WEEKLY_GUIDE_LIFE = timedelta(days=1)
DAILY_GUIDE_LIFE = timedelta(days=2)


async def refresh_sealed_prices(pool, actor, *, daily=False):
    from .catalogue_maintenance import receipt
    now=datetime.now(timezone.utc)
    run_id=await receipt(pool,actor,'SEALED_REFERENCE_PRICES','RUNNING',{})
    report={'checked':0,'priced':0,'unmatched':0,'provider_failures':0,'sources':{},'importer_revision':REVISION}
    guide_life=DAILY_GUIDE_LIFE if daily else WEEKLY_GUIDE_LIFE
    report['schedule']='DAILY' if daily else 'WEEKLY'
    status='INCOMPLETE'
    fx=EcbHistoricalFxProvider(timeout_seconds=10)
    try:
        async with httpx.AsyncClient(timeout=45,follow_redirects=False) as client:
            feeds={}
            for system,(game_id,game_name) in GAMES.items():
                try:
                    # Masters and Fusion World share game 13; fetch its two
                    # public exports once while retaining separate reference IDs.
                    if game_id not in feeds:
                        feeds[game_id]=await asyncio.gather(
                            download(client,f'productList/products_nonsingles_{game_id}.json',rows_key='products',now=now),
                            download(client,f'priceGuide/price_guide_{game_id}.json',rows_key='priceGuides',now=now))
                    products_result,prices_result=feeds[game_id]
                    products,_=products_result;prices,observed=prices_result
                    async with user_connection(pool,actor,str(uuid4())) as connection:
                        rows=await connection.fetch('''select r.* from tcg.reference_sealed_products r
                          join tcg.reference_sets s using(provider,system_code,language,set_id)
                          where r.provider='CardTrader' and r.system_code=$1
                            and (s.release_date is null or s.release_date<=current_date)''',system)
                    # Compute outside transactions; one FX download is reused.
                    values=[]
                    history=[]
                    priced_count=0
                    # Never replace a historically verified quote with [] just
                    # because this daily feed omitted a product or the FX
                    # provider is temporarily unavailable.
                    for record in rows:
                        reference=dict(record)
                        quote=await quote_for(reference,products,prices,observed,fx,game_name=game_name)
                        if quote is None:
                            continue
                        identity_fields=[
                            reference['provider'],system,reference['language'],
                            reference['provider_id'],reference['name'],
                            reference['set_id'],reference['product_type'],
                            str(quote['product_id']),
                        ]
                        identity_json=json.dumps(identity_fields,ensure_ascii=False,separators=(',',':'))
                        identity_sha=hashlib.sha256(identity_json.encode()).hexdigest()
                        key='s:'+hashlib.md5(chr(31).join(identity_fields[:4]).encode()).hexdigest()
                        quote_json=json.dumps([quote],ensure_ascii=False,sort_keys=True,separators=(',',':'))
                        quote_sha=hashlib.sha256(quote_json.encode()).hexdigest()
                        history.append((key,identity_sha,quote_sha,quote_json))
                        value=quote['price_gbp_minor']
                        values.append((reference['provider'],system,reference['language'],reference['provider_id'],
                            [quote],value,value,observed,now,now+guide_life))
                    # Preserve old quotes and dates for unmatched references,
                    # and put append-only provenance beside every new result.
                    for offset in range(0,len(values),100):
                        async with user_connection(pool,actor,str(uuid4())) as connection:
                            await connection.executemany(HISTORY_SQL,history[offset:offset+100])
                            await connection.executemany(WRITE_SQL,values[offset:offset+100])
                    priced=sum(v[5] is not None for v in values)
                    report['checked']+=len(rows);report['priced']+=priced;report['unmatched']+=len(rows)-priced
                    report['sources'][system]={'observed_at':observed.isoformat(),'checked':len(values),'priced':priced}
                except (httpx.HTTPError,ValueError,KeyError,TypeError,RuntimeError) as exc:
                    # Do not erase a cached guide on a provider/FX outage.
                    report['provider_failures']+=1
                    report['sources'][system]={'reason':type(exc).__name__}
        status='COMPLETE' if not report['provider_failures'] else 'INCOMPLETE'
    except asyncio.CancelledError:
        report['reason']='INTERRUPTED';raise
    finally:
        await receipt(pool,actor,'SEALED_REFERENCE_PRICES',status,report,run_id)
    return report
