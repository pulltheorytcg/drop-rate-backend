"""Daily catalogue imports, weekly market pricing, and bounded Shopify reconciliation.

Provider calls never approve identities/media or change an owner's selling price.
Durable receipts and advisory locks survive restarts and overlapping deployments.
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from .access_control import require_platform_admin
from .cardtrader_client import CardTraderClient
from .cardtrader_bulk_guides import (
    JOB as CARDTRADER_BULK_JOB,
    REVISION as CARDTRADER_BULK_REVISION,
    refresh_cardtrader_expansion_guides,
)
from .drop_rate_daily_model import (
    JOB as DROP_RATE_DAILY_JOB,
    REVISION as DROP_RATE_DAILY_REVISION,
    daily_model_due,
    run_daily_reference_model,
)
from .db import user_connection
from .library_coverage import scheduled_pass as library_coverage_pass
from .cardmarket_guide_archive import scheduled_pass as cardmarket_guide_archive_pass
from .drop_rate_estimates import scheduled_pass as drop_rate_estimates_pass
from .price_history_reader import scheduled_pass as price_history_pass
from .job_database import lock_session
from .fx import EcbHistoricalFxProvider
from .database_capacity import check_database_capacity
from .archive_backlog import archive_check_window, check_archive_backlog
from .reference_history_archive import archive_reference_history
from .catalogue_source_archives import archive_reviewed_openlibrary_sources
from .catalogue_r2_cache import warm_reference_snapshots
from . import catalogue_r2_live
from . import catalogue_r2_market
from .reference_feeds import ReferenceFeeds, ReferenceFeedError
from .reference_fingerprint_index import index_after_reference_sync, run_daily_index
from .missing_printings import open_entries as open_missing_printings, sources_first
from .source_freshness import check_and_alert as check_source_freshness
from .unpriced_other_lines import check_and_alert as check_unpriced_lines
from .reference_library import SYNC_SOURCE_BY_SYSTEM
from .reference_library import save_reference_set
from .reference_applicability import DIGITAL_REFERENCE_SQL
from .graded_asking_schedule import PASS_TIMEOUT_SECONDS as GRADED_PASS_TIMEOUT_SECONDS, graded_asking_pass
from .reference_asking_schedule import scheduled_asking_pass
from .r2_first_cardmarket import scheduled_pass as r2_first_cardmarket_pass
from .reference_market import REVISION, refresh_reference_prices
from .inventory_value_expiry import INTERVAL_SECONDS as VALUE_EXPIRY_SECONDS, expire_stale_values_pass
from .psa_cache import INTERVAL_SECONDS as PSA_CACHE_PURGE_SECONDS, purge_pass as psa_cache_purge_pass
from .one_piece_market import refresh_one_piece_prices
from .pokewallet_one_piece_market import refresh_pokewallet_one_piece
from .pokewallet_dragon_ball_market import refresh_pokewallet_dragon_ball
from .pokewallet_pokemon_market import refresh_pokewallet_pokemon
from .tcgcsv_market import refresh_exports, JOB as TCGCSV_JOB
from .tcgcsv_pokemon_artwork import daily_fill as tcgcsv_pokemon_daily_fill
from .book_asking import auto_pass as book_asking_auto_pass
from .english_display import daily_fill as english_display_daily_fill
from .unlinked_stock_links import daily_pass as unlinked_stock_daily_pass
from .dragon_ball_market import refresh_dragon_ball_prices
from .pokemon_catalogue_market import refresh_pokemon_catalogue_prices
from .reference_sealed import save_sealed_set, sealed_feed
from .sealed_market import REVISION as SEALED_MARKET_REVISION, refresh_sealed_prices
from .catalogue_coverage import record_coverage
from .cardmarket_valuations import refresh_cardmarket_values, REVISION as CARDMARKET_VALUE_REVISION
from .catalogue_valuations import REVISION as CATALOGUE_VALUE_REVISION, refresh_catalogue_values
from .shopify_pipeline import publish_inventory_to_shopify, reconcile_shopify_product_prices
from . import shopify_pool_prices
from .stock_listing_image import ensure_stock_image
from .shopify_client import ShopifyMediaScopeRequired
from .shopify_graded_photo_audit import audit_published_graded_media
from .slab_grader_retry import run_retry as run_slab_grader_retry

log=logging.getLogger(__name__)
SOURCES=('cardtrader_sealed','tcgdex','punk','one_piece_official','dragon_ball_masters','dragon_ball_fusion','naruto_kayou','naruto_bandai')
# A changed revision makes a source due on the next pass instead of waiting
# out its failure backoff. 28 Nov 2026: one_piece_official 2->3 ("Results"
# count label) and both Naruto sources 1->2 (site paths moved).
SOURCE_REVISIONS={'cardtrader_sealed':4,'one_piece_official':3,'punk':2,
                  'naruto_kayou':2,'naruto_bandai':2}
REFERENCE_JOB_REVISION=25
ONE_PIECE_BASE_RECOVERY_JOB='ONE_PIECE_OFFICIAL_BASE_GUIDES'
POKEWALLET_JOB_REVISION=11  # Run verified Cardmarket release-code matcher once on deploy.
POKEWALLET_DBS_JOB_REVISION=4  # 24 Dec 2026: Cardmarket quotes only, no TCGplayer USD fallback.
# At most 18 DBS + 10 One Piece + 7 Japanese Pokémon free requests/hour.
# service consumes <=840/day of the provider's shared 1,000/day allowance,
# leaving >=160/day for other legitimate application activity. All clients
# independently honour upstream remaining-hour/day headers.
DBS_HOURLY_REQUEST_BUDGET=18
ONE_PIECE_HOURLY_REQUEST_BUDGET=10
POKEMON_HOURLY_REQUEST_BUDGET=7
R2_PUBLICATION_TIMEOUT_SECONDS=180
# The live catalogue publication runs eight read-only parity baselines of up to
# catalogue_r2_live.parity_case_seconds() (60 s) each after extract/upload/
# read-back (~50 s seen 1 Dec 2026). 180 s could not hold them.
R2_LIVE_PUBLICATION_TIMEOUT_SECONDS=420
R2_PUBLICATION_RETRY_SECONDS=3600
# Statuses that mean "do the heavy work again later, not on the next pass".
R2_LIVE_RETRY_LATER_STATUSES=frozenset({'PARITY_TIMEOUT'})
POKEWALLET_POKEMON_JOB_REVISION=3


def unapplied_trial_cursor(rows):
    """Return the *input* cursor of a positive dry-run never yet written.

    A dry-run's output cursor is the last visited release. Passing it to the
    next apply run silently skips every verified quote. Read the preceding
    immutable job receipt to replay the exact trial window one time only.
    """
    if not rows:
        return None
    current=rows[0]['report'] or {}
    # The normal transition is directly from a positive trial to its first
    # apply run (different job revision). Both source adapters persist their
    # input_cursor, so no older receipt or guessed predecessor is needed.
    if current.get('dry_run') is True:
        if (int(current.get('eligible_quotes') or 0)>0 and
                not current.get('writes_attempted') and
                'input_cursor' in current):
            return {'cursor':current['input_cursor'],
                    'replayed_trial_started_at':rows[0]['started_at'].isoformat()}
        return None
    if (current.get('dry_run') is not False
            or current.get('writes_attempted')
            or current.get('replayed_trial_started_at')):
        return None
    for i in range(1,len(rows)):
        trial=rows[i]['report'] or {}
        if trial.get('dry_run') is True and int(trial.get('eligible_quotes') or 0)>0:
            previous=rows[i+1]['report'] if i+1<len(rows) else {}
            return {'cursor':(previous or {}).get('cursor'),
                    'replayed_trial_started_at':rows[i]['started_at'].isoformat()}
    return None


def cardtrader_resume_cursor(prior_report, revision, *, apply_enabled):
    """Replay a previously failed window once after improving matching rules.

    Otherwise advancing the cursor on a revision change strands the known
    rejected offers until a complete cycle of all eligible expansions.
    """
    if prior_report.get('importer_revision') != revision:
        return prior_report.get('input_cursor')
    if (apply_enabled and prior_report.get('dry_run') is True
            and not prior_report.get('writes_attempted')):
        return prior_report.get('input_cursor')
    return prior_report.get('cursor')
# A card that was on Shopify, taken off (Stop, or a refund) and then put up
# for Sell again has an ARCHIVED link. It is picked up again only when Sell was
# pressed after the link was archived. Before 3 Dec 2026 ARCHIVED links were
# never retried, so "Ready to sell" cards stayed off sale. A copy whose link
# belongs to a pooled (shared) listing is included too (3 Dec 2026, later):
# publish_inventory_to_shopify puts it back on that listing
# (shopify_pool_rejoin.py) or refuses with a reason; a refusal is a receipt
# for this version, so it is not retried for 6 hours (15 minutes if it failed).
SHOPIFY_CANDIDATES="""
select i.id,i.owner_id,i.version,
 i.source_record->'quick_sell'->>'actor_user_id' as sell_actor
from tcg.inventory_items i
join tcg.owners o on o.id=i.owner_id and o.active
left join tcg.shopify_inventory_links l on l.inventory_id=i.id
where i.status='APPROVED' and i.sale_intent='FOR_SALE'
 and (l.id is null or (l.test_mode=false and (l.sync_state in ('DRAFT','ERROR')
   or (l.sync_state='ARCHIVED'
       and i.source_record->'quick_sell'->>'at' is not null
       and (i.source_record->'quick_sell'->>'at')::timestamptz > coalesce(l.last_synced_at,'-infinity'::timestamptz)))))
 and not exists(select 1 from tcg.catalogue_job_runs r
   where r.job='SHOPIFY_SYNC' and r.report->>'inventory_id'=i.id::text
     and r.report->>'version'=i.version::text
     and r.started_at>now()-case when r.status in ('RUNNING','FAILED') then interval '15 minutes' else interval '6 hours' end)
order by i.updated_at,i.id limit 10
"""


def daily_slot(now):
    local=now.astimezone(ZoneInfo('Europe/London'))
    slot=local.replace(hour=3,minute=0,second=0,microsecond=0)
    if local<slot:slot-=timedelta(days=1)
    return slot.astimezone(timezone.utc)


def hourly_slot(now):
    """UTC hour boundary: unambiguous during UK daylight-saving changes."""
    return now.astimezone(timezone.utc).replace(minute=0,second=0,microsecond=0)


def weekly_price_slot(now):
    """Most recent Monday 03:00 Europe/London, including DST transitions.

    The existing daily archive task runs at 04:00 UK time. Pricing on Monday
    at 03:00 leaves that day's archive window available for the new history.
    """
    local=now.astimezone(ZoneInfo('Europe/London'))
    slot=(local-timedelta(days=local.weekday())).replace(
        hour=3,minute=0,second=0,microsecond=0)
    if local<slot:slot-=timedelta(days=7)
    return slot.astimezone(timezone.utc)


def weekly_price_due(run,now,*,revision=None):
    """At most one completed bulk pricing pass per UK Monday week.

    A missing first receipt is eligible for an initial fill. Completed jobs,
    including an old importer revision, wait for the next Monday slot.
    Incomplete or failed work continues using the existing retry/backoff logic.
    This applies to BULK catalogue market jobs only, not user-triggered pricing.
    """
    if run is None:return True
    if run['status']=='COMPLETE':
        return run['started_at']<weekly_price_slot(now)
    return due(run,now,revision=revision)


def sealed_prices_due(run,now,*,daily=False):
    """When the sealed Cardmarket guides are downloaded again.

    Weekly (Monday 03:00 UK) unless TCG_SEALED_PRICES_DAILY_ENABLED. Measured 19 Dec 2026:
    the weekly run of 14 Dec wrote 2,806 guides that expired on 15 Dec, and every screen
    reads a sealed guide only while it is unexpired, so no sealed product showed a price
    for six days of each week. Single cards had the same fault until 28 Nov (#1130).
    Daily: once per 03:00 UK slot, the same clock as the single-card guides; an
    incomplete or failed run keeps the existing one-hour backoff.
    """
    if not daily:
        return weekly_price_due(run,now,revision=SEALED_MARKET_REVISION)
    return due(run,now,revision=SEALED_MARKET_REVISION)


def one_piece_recovery_due(run, now):
    """An explicitly enabled, idempotent one-time recovery, not a new daily feed."""
    if run is None:
        return True
    if run['status']=='COMPLETE':
        return False
    return run['started_at']<now-timedelta(hours=1)


def due(run,now,*,revision=None):
    if run is None:return True
    if revision is not None and (run.get('report') or {}).get('importer_revision',1)!=revision:return True
    if run['status']=='COMPLETE':return run['started_at']<daily_slot(now)
    report=run.get('report') or {}
    # A full page is normal progress, not a provider failure. Continue at the
    # next worker tick; preserve the one-hour backoff for failures/interruption.
    if (run['status']=='INCOMPLETE' and report.get('more_due_at_start') is True
            and (report.get('provider_failures')==0 or report.get('card_failures_within_tolerance') is True)
            and not report.get('reason')
            and all(report.get(source,{}).get('provider_failures')==0
                    for source in ('pokemon_catalogue','one_piece','dragon_ball'))):
        return True
    return run['started_at']<now-timedelta(hours=1)


def _uuid_or(value,fallback):
    try:return UUID(str(value))
    except (TypeError,ValueError):return fallback


def publication_failure_reason(detail):
    """Our own refusal as short, storable text: code, message and blockers."""
    if isinstance(detail,dict):
        parts=[str(detail.get('message') or '')]
        for key in ('blockers','missing'):
            values=detail.get(key)
            if isinstance(values,list) and values:
                parts.append(f"{key}: "+', '.join(str(value) for value in values))
        reason={'reason':' | '.join(part for part in parts if part)[:300]}
        if detail.get('reason_code'):reason['reason_code']=str(detail['reason_code'])[:60]
        return reason
    return {'reason':str(detail or '')[:300]}


@asynccontextmanager
async def actor_connection(pool,actor):
    # Publication already performs short atomic SQL transitions around remote I/O.
    # A surrounding long transaction would time out or hold row locks over HTTP.
    async with pool.acquire() as connection:
        try:
            await connection.execute("select set_config('tcg.user_id',$1,false),set_config('tcg.request_id',$2,false)",str(actor),str(uuid4()))
            await require_platform_admin(connection)
            yield connection
        finally:
            if not connection.is_closed():
                await connection.execute("select set_config('tcg.user_id','',false),set_config('tcg.request_id','',false)")


async def receipt(pool,actor,job,status,report,run_id=None):
    async with user_connection(pool,actor,str(uuid4())) as connection:
        await require_platform_admin(connection)
        if run_id:
            await connection.execute('''update tcg.catalogue_job_runs set status=$2,report=$3::jsonb,
              finished_at=clock_timestamp() where id=$1 and actor_user_id=$4''',run_id,status,json.dumps(report),actor)
            return run_id
        return await connection.fetchval('''insert into tcg.catalogue_job_runs(job,actor_user_id,status,report,finished_at)
          values($1,$2,$3,$4::jsonb,case when $3='RUNNING' then null else now() end) returning id''',job,actor,status,json.dumps(report))


REFERENCE_SYSTEM_BY_SOURCE={**{source:system for system,source in SYNC_SOURCE_BY_SYSTEM.items()},
    'one_piece_official':'ONE_PIECE_CARD_GAME'}


async def sync_source(pool,actor,source,settings):
    feed=ReferenceFeeds();sets=cards=0;status='INCOMPLETE'
    discoveries=[];new_sets=0
    async with user_connection(pool,actor,str(uuid4())) as connection:
        await require_platform_admin(connection)
        known={tuple(r[k] for k in ('provider','system_code','language','set_id'))
               for r in await connection.fetch('select provider,system_code,language,set_id from tcg.reference_sets')}
        run_id=await connection.fetchval("insert into tcg.reference_sync_runs(source,status) values($1,'RUNNING') returning id",source)
    try:
        if source=='cardtrader_sealed':
            if not settings.cardtrader_api_token:raise ValueError('CardTrader is not configured')
            records=sealed_feed(CardTraderClient(api_token=settings.cardtrader_api_token))
            save=save_sealed_set
        else:
            records=getattr(feed,source)();save=save_reference_set
        async for record,items in records:
            if sets>=2000 or cards+len(items)>200000:raise ValueError('Reference import exceeds limit')
            async with user_connection(pool,actor,str(uuid4())) as connection:
                await require_platform_admin(connection)
                await save(connection,record,items)
                await connection.execute('''update tcg.reference_sync_runs set sets_loaded=$2,cards_loaded=$3
                  where id=$1''',run_id,sets+1,cards+len({i['provider_id'] for i in items}))
            sets+=1;cards+=len({i['provider_id'] for i in items})
            identity=tuple(record[k] for k in ('provider','system_code','language','set_id'))
            if identity not in known:
                known.add(identity);new_sets+=1
                if len(discoveries)<30:
                    discoveries.append({k:record.get(k) for k in
                        ('provider','system_code','language','set_id','name','release_date','source_url')})
        if not sets:feed.failures.append({'reason':'NO_REFERENCE_RECORDS'})
        status='INCOMPLETE' if feed.failures else 'COMPLETE'
    except asyncio.CancelledError:
        feed.failures.append({'reason':'INTERRUPTED'});raise
    except Exception as exc:
        failure={'reason':type(exc).__name__}
        if type(exc) is ReferenceFeedError:
            # These messages are fixed text written in the importers (plus an
            # HTTP status or a release code), never a provider response, URL
            # or credential. Without them three sources failed for a month
            # with nothing recorded but the error type.
            failure['detail']=str(exc)[:160]
        feed.failures.append(failure)
    finally:
        await feed.close()
        async with user_connection(pool,actor,str(uuid4())) as connection:
            await connection.execute('''update tcg.reference_sync_runs set status=$2,finished_at=now(),
              sets_loaded=$3,cards_loaded=$4,report=$5::jsonb where id=$1''',run_id,status,sets,cards,
              json.dumps({'scheduled':True,'importer_revision':SOURCE_REVISIONS.get(source,1),
                'new_sets':new_sets,'new_set_samples':discoveries,'failures':feed.failures[:30]}))
        log.warning('Daily catalogue source=%s status=%s sets=%s records=%s',source,status,sets,cards)
    if status=='COMPLETE' and source!='cardtrader_sealed':
        # Plan 24-C step 3: cards this import stored get the scan's stored
        # picture fingerprint here (one small batch, newest sets first; the
        # founder run fills the rest). Never fails the import; its own
        # receipt is in tcg.reference_sync_runs (reference_fingerprint_index).
        system=REFERENCE_SYSTEM_BY_SOURCE.get(source)
        if system:
            fingerprints=await index_after_reference_sync(pool,actor,system)
            log.warning('Daily catalogue source=%s picture index status=%s indexed=%s reason=%s',source,
                        fingerprints.get('status'),fingerprints.get('indexed'),fingerprints.get('reason'))
    return {'status':status,'sets':sets,'records':cards}


# The per-card Pokemon price queue ($1 limit, $2 daily slot, $3 revision).
#
# Until 28 Nov 2026 it was ordered by checked_at alone and ignored retry_after.
# A card with no quote at the source, or whose request failed, keeps its old
# checked_at (FAILED_REFRESH_SQL only moves retry_after), so those cards sat at
# the front of every run. That night each run re-requested about 4,100 cards
# with no quote, then reached 69 cards of the digital TCG Pocket set B1 whose
# requests all fail, and stopped as PROVIDER_UNAVAILABLE. 15,825 English cards
# behind them were never reached.
#
# - Digital Pocket releases have no market and are not queued.
# - A card is not re-requested before its own retry_after.
# - Cards already tried without a result go after every card not yet tried, so
#   they can end a run but can no longer hide the cards behind them.
PRICE_WARM_QUEUE_SQL=f'''select 'r:'||md5(concat_ws(chr(31),r.provider,r.system_code,r.language,r.provider_id)) as key
  from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id)
  left join tcg.reference_market_prices p using(provider,system_code,language,provider_id)
  where r.provider='TCGdex' and r.system_code='POKEMON_TCG' and r.language in ('English','Japanese')
    and (s.release_date is null or s.release_date<=current_date)
    and not {DIGITAL_REFERENCE_SQL}
    and (p.retry_after is null or p.retry_after<=now())
    and (p.checked_at is null or p.checked_at<$2 or p.refresh_revision<$3
         or (p.expires_at<=now() and p.expires_at<=p.checked_at+interval '5 minutes'))
  order by (p.retry_after is not null),p.retry_after,
    p.checked_at nulls first,s.release_date desc nulls last,r.provider_id limit $1'''


# A few cards that still fail after reference_market's own retries must not
# keep the whole REFERENCE_PRICES pipeline re-running every hour. The run
# completes when card failures are under 1% of the cards checked and there was
# no provider outage (a batch that failed entirely sets reason
# PROVIDER_UNAVAILABLE). Failed cards keep their prior evidence, get a short
# retry_after, are listed in failed_cards, and are asked for again on the next
# run. More failures, or an outage, still make the run INCOMPLETE.
CARD_FAILURE_TOLERANCE_PERCENT=1
FAILED_CARDS_REPORTED=50
# A batch in which every card failed is set aside and asked again once at the
# end of the same run; the queue carries on meanwhile. Only this many such
# batches in a row are an outage (PROVIDER_UNAVAILABLE, one-hour backoff).
# From 2 to 4 Dec 2026 every PROVIDER_UNAVAILABLE stop was one batch of 40
# from a different set (Japanese M6/M6a/MF, S9a, SV8a/SV9, English sv08) and
# every one of those cards priced on a later run: a brief TCGdex hiccup that
# held the rest of the day's ~37,000 cards back an hour each time.
FAILED_BATCHES_FOR_OUTAGE=3
FAILED_BATCH_PAUSE_SECONDS=30


def card_failures_tolerable(failed,checked,reason):
    if reason:
        return False
    if not failed:
        return True
    return checked>0 and failed*100<checked*CARD_FAILURE_TOLERANCE_PERCENT


async def warm_prices(pool,actor,limit,cardtrader_api_token=''):
    run_id=await receipt(pool,actor,'REFERENCE_PRICES','RUNNING',{})
    checked=priced=failed=us_only=0;status='INCOMPLETE';report={'importer_revision':REFERENCE_JOB_REVISION}
    failed_cards=[]
    fx=EcbHistoricalFxProvider(timeout_seconds=6)
    try:
        if cardtrader_api_token:
            from .cardtrader_client import CardTraderClient
            report['pokemon_catalogue']=await refresh_pokemon_catalogue_prices(
                pool,actor,fx,cardtrader_client=CardTraderClient(
                    api_token=cardtrader_api_token,timeout_seconds=8))
        else:
            report['pokemon_catalogue']=await refresh_pokemon_catalogue_prices(pool,actor,fx)
        report['one_piece']=await refresh_one_piece_prices(
            pool,actor,fx,cardtrader_client=CardTraderClient(
                api_token=cardtrader_api_token,timeout_seconds=8) if cardtrader_api_token else None)
        if cardtrader_api_token:
            report['dragon_ball']=await refresh_dragon_ball_prices(
                pool,actor,fx,cardtrader_client=CardTraderClient(
                    api_token=cardtrader_api_token,timeout_seconds=8))
        else:
            report['dragon_ball']=await refresh_dragon_ball_prices(pool,actor,fx)
        async with user_connection(pool,actor,str(uuid4())) as connection:
            # $2 is the daily 03:00 UK slot. Each TCGdex quote expires 24 h
            # after it is checked (reference_market.refresh_reference_prices),
            # but until 2 Dec 2026 this was the weekly Monday slot, left over
            # from before #1130 made this job daily: a card checked on Monday
            # was not asked for again until the next Monday, so its price was
            # hidden for six days. Japanese Pokemon has no other daily guide,
            # so all 9,636 Japanese prices checked on Mon 30 Nov expired on
            # 1 Dec and none came back.
            rows=await connection.fetch(PRICE_WARM_QUEUE_SQL,
              limit+1,daily_slot(datetime.now(timezone.utc)),REVISION)
        def count(views):
            nonlocal checked,priced,failed,us_only
            checked+=len(views);priced+=sum(v['market_value_minor'] is not None for v in views)
            batch_failed=[v.get('key') for v in views if v.get('provider_refresh_failed')]
            failed+=len(batch_failed)
            if len(failed_cards)<FAILED_CARDS_REPORTED:
                failed_cards.extend(batch_failed[:FAILED_CARDS_REPORTED-len(failed_cards)])
            us_only+=sum(v['market_value_minor'] is None and bool(v.get('market_quotes')) for v in views)
        set_aside=[];in_a_row=0
        for start in range(0,min(len(rows),limit),40):
            keys=[r['key'] for r in rows[start:min(start+40,limit)]]
            views=await refresh_reference_prices(pool,actor,str(uuid4()),keys,fx_provider=fx,force=True)
            if views and all(v.get('provider_refresh_failed') for v in views):
                in_a_row+=1
                if in_a_row>=FAILED_BATCHES_FOR_OUTAGE:
                    count(views);report['reason']='PROVIDER_UNAVAILABLE';break
                # A hiccup: ask these cards again at the end, keep going.
                set_aside.append(keys)
                await asyncio.sleep(FAILED_BATCH_PAUSE_SECONDS)
                continue
            in_a_row=0
            count(views)
            await asyncio.sleep(.5)
        if set_aside:
            report['failed_batches_set_aside']=len(set_aside)
        for keys in set_aside:
            # Asked once more; whatever still fails counts as failed cards
            # (1% tolerance) and keeps its prior evidence and a short retry_after.
            if report.get('reason'):
                # An outage followed: these were not asked again.
                count([{'key':key,'market_value_minor':None,'provider_refresh_failed':True} for key in keys])
                continue
            count(await refresh_reference_prices(pool,actor,str(uuid4()),keys,fx_provider=fx,force=True))
            await asyncio.sleep(.5)
        tolerated=card_failures_tolerable(failed,checked,report.get('reason'))
        report['card_failures_within_tolerance']=bool(failed) and tolerated
        status='COMPLETE' if (len(rows)<=limit and tolerated and not report['one_piece']['provider_failures']
                              and not report['dragon_ball']['provider_failures']
                              and not report['pokemon_catalogue']['provider_failures']) else 'INCOMPLETE'
        report['more_due_at_start']=len(rows)>limit
        # A full page is normal progress: say so, so the INCOMPLETE label of a
        # page-limit run is not read as lost work (due() continues it at the
        # next worker tick; the day's queue is what must drain).
        report['continues_next_tick']=(status=='INCOMPLETE' and len(rows)>limit and tolerated
                                       and not report['one_piece']['provider_failures']
                                       and not report['dragon_ball']['provider_failures']
                                       and not report['pokemon_catalogue']['provider_failures'])
    except asyncio.CancelledError:
        report['reason']='INTERRUPTED';raise
    except Exception as exc:
        report['reason']=type(exc).__name__
    finally:
        report.update(checked=checked,priced=priced,us_context_only=us_only,provider_failures=failed,
                      failed_cards=failed_cards,
                      scope='All English/Japanese Pokemon and One Piece, English Dragon Ball and batched Japanese Fusion World FB01-FB11 regional references; independent of inventory')
        await receipt(pool,actor,'REFERENCE_PRICES',status,report,run_id)
        log.warning('Weekly bulk reference prices status=%s checked=%s priced=%s',status,checked,priced)


async def run_one_piece_base_recovery(pool, actor):
    """One-time reuse of the existing free Cardmarket reference-only importer.

    Called only with the opt-in flag under the catalogue maintenance lock and
    database capacity guard. No physical inventory/Shopify or eBay operations.
    """
    report={'importer_revision':1,'source':'CARDMARKET_BULK_SINGLES',
            'scope':'REFERENCE_ONLY','inventory_writes':0,'store_price_writes':0}
    run_id=await receipt(pool,actor,ONE_PIECE_BASE_RECOVERY_JOB,'RUNNING',report)
    status='INCOMPLETE'
    try:
        result=await refresh_one_piece_prices(
            pool,actor,EcbHistoricalFxProvider(timeout_seconds=6),official_base_only=True)
        report['one_piece']=result
        if result.get('checked',0)>0 and result.get('provider_failures',0)==0:
            status='COMPLETE'
        else:
            report['reason']='SOURCE_UNAVAILABLE_OR_EMPTY'
    except asyncio.CancelledError:
        report['reason']='INTERRUPTED'
        raise
    except Exception as exc:
        report['reason']=type(exc).__name__
        status='FAILED'
    finally:
        await receipt(pool,actor,ONE_PIECE_BASE_RECOVERY_JOB,status,report,run_id)
    log.warning('One Piece official-base reference recovery status=%s priced=%s',
                status,report.get('one_piece',{}).get('official_base_priced',0))
    return status


def coverage_lags_pricing(latest):
    """Retry a dropped coverage receipt after a completed source-price pass.

    A large batch can commit all source quotes successfully, then time out on
    the final global aggregation. It must *not* leave yesterday's coverage
    figures until the next daily slot, nor rerun all paid provider calls.
    """
    coverage=latest.get('CATALOGUE_COVERAGE')
    if coverage is None:
        return True
    checkpoint=coverage['started_at']
    return any(
        run is not None and run['status']=='COMPLETE' and run['started_at']>checkpoint
        for name in ('REFERENCE_PRICES','SEALED_REFERENCE_PRICES',
                     'CARDMARKET_VALUES','CATALOGUE_VALUES','POKEWALLET_PRICES',
                     'POKEWALLET_DBS_PRICES','POKEWALLET_POKEMON_PRICES',
                     CARDTRADER_BULK_JOB,DROP_RATE_DAILY_JOB,TCGCSV_JOB)
        for run in (latest.get(name),)
    )


def guide_values_lag_prices(latest):
    """Stock guide values were last applied before price evidence was last rewritten.

    A bulk price run rewrites each card's Cardmarket quote. The live-market pass
    then clears any stock value whose recorded quote is no longer the stored
    one, and the values return only when refresh_cardmarket_values runs at the
    end of that same price run. A run cut short (a deploy restarts the worker)
    never reaches that step, and its retry waits out the one-hour backoff.

    On 28 Nov 2026 this left 66 One Piece and 16 Dragon Ball items without a
    Market Value from 01:02 UTC although the evidence for them was current.
    Re-applying needs no provider call: it reads stored quotes only.
    """
    prices=latest.get('REFERENCE_PRICES');values=latest.get('CARDMARKET_VALUES')
    return prices is not None and (values is None or values['started_at']<prices['started_at'])


async def record_coverage_safely(pool,actor):
    """The coverage receipt is a read-only summary; it must not stop pricing.

    On 29 Nov 2026 the coverage query outgrew its 45 s budget. Its failure
    before warm_prices stopped the daily Cardmarket download from 23:50 UTC
    on 28 Nov, and after the hourly feeds it skipped the rest of each pass.
    A failed receipt is retried by the next pass (coverage_lags_pricing).
    """
    try:
        await record_coverage(pool,actor)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error('CATALOGUE_COVERAGE_RECEIPT_FAILED type=%s',type(exc).__name__)


# Hour (UTC) of the last source-freshness check in this process.
_freshness_checked_hour=None


async def freshness_pass(pool,actor,now):
    """R6 item 3: a founder alert when a source goes quiet. Once an hour; never raises."""
    global _freshness_checked_hour
    hour=hourly_slot(now)
    if _freshness_checked_hour==hour:return None
    try:
        async with user_connection(pool,actor,str(uuid4())) as connection:
            await require_platform_admin(connection)
            report=await check_source_freshness(connection,now=now,sources=list(SOURCES),actor_user_id=actor)
        _freshness_checked_hour=hour
        # Lead decision 6 Dec 2026: stock in Naruto, sports cards or figures with no price is shown
        # to a founder (no price source is built for those lines until stock exists). Own transaction.
        try:
            async with user_connection(pool,actor,str(uuid4())) as connection:
                await require_platform_admin(connection)
                unpriced=await check_unpriced_lines(connection,now=now,actor_user_id=actor)
            if unpriced['unpriced']:
                log.warning('STOCK_LINE_NOT_PRICED %s',json.dumps(unpriced,sort_keys=True))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error('STOCK_LINE_NOT_PRICED_FAILED type=%s',type(exc).__name__)
        if report['stale']:
            log.warning('SOURCE_FRESHNESS %s',json.dumps(report,sort_keys=True))
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error('SOURCE_FRESHNESS_FAILED type=%s',type(exc).__name__)
        return None


async def daily_pass(pool,settings):
    actor=UUID(settings.catalogue_maintenance_actor_user_id)
    async with lock_session(pool) as lock:
        if not await lock.fetchval('select pg_try_advisory_lock($1)',847220092):return
        try:
            async with user_connection(pool,actor,str(uuid4())) as connection:
                await require_platform_admin(connection)
                capacity = await check_database_capacity(connection)
                if not capacity.refresh_allowed:
                    # Preserve all cached prices and history. An unattended
                    # full catalogue refresh could cross the Free quota before
                    # verified cold archival. Exit under the existing lock.
                    log.error('CATALOGUE_BULK_REFRESH_DEFERRED %s', json.dumps(capacity.report(), sort_keys=True))
                    return
                runs=await connection.fetch('select distinct on(source) source,started_at,status,report from tcg.reference_sync_runs order by source,started_at desc')
                jobs=await connection.fetch("select distinct on(job) job,started_at,status,report from tcg.catalogue_job_runs where job in ('REFERENCE_PRICES','SEALED_REFERENCE_PRICES','CATALOGUE_COVERAGE','CATALOGUE_VALUES','CARDMARKET_VALUES','POKEWALLET_PRICES','POKEWALLET_DBS_PRICES','POKEWALLET_POKEMON_PRICES','ONE_PIECE_OFFICIAL_BASE_GUIDES','CARDTRADER_EXPANSION_GUIDES','DROP_RATE_DAILY_MODEL') order by job,started_at desc")
            last={r['source']:r for r in runs};now=datetime.now(timezone.utc)
            # R6: a founder alert when a source goes quiet. Its own transaction,
            # once an hour; never raises. (After the capacity guard: the guard's
            # deferral is itself logged as an error and stops all imports.)
            try:
                await freshness_pass(pool,actor,now)
            except Exception as exc:
                log.error('SOURCE_FRESHNESS_FAILED %s',type(exc).__name__)
            # Plan 28 stage 0: the whole-catalogue coverage receipt, once a day, read
            # only, behind TCG_LIBRARY_COVERAGE_ENABLED. Never raises into this pass.
            try:
                await library_coverage_pass(pool,actor,settings,now=now)
            except Exception as exc:
                log.error('LIBRARY_COVERAGE_PASS_FAILED %s',type(exc).__name__)
            # 19 Dec 2026: keep each day's Cardmarket price guide in private storage
            # (TCG_CARDMARKET_GUIDE_ARCHIVE_ENABLED) and recompute the Drop Rate estimates
            # (TCG_DROP_RATE_ESTIMATES_ENABLED). Both default off; neither raises into this pass.
            try:
                await cardmarket_guide_archive_pass(now=now)
            except Exception as exc:
                log.error('CARDMARKET_GUIDE_ARCHIVE_PASS_FAILED %s',type(exc).__name__)
            try:
                await drop_rate_estimates_pass(pool,actor,now=now)
            except Exception as exc:
                log.error('DROP_RATE_ESTIMATES_PASS_FAILED %s',type(exc).__name__)
            # 19 Dec 2026: read our archived price history back into daily points
            # (TCG_PRICE_HISTORY_READER_ENABLED, default off). Bounded; never raises into this pass.
            try:
                await price_history_pass(pool,actor,now=now)
            except Exception as exc:
                log.error('PRICE_HISTORY_BACKFILL_PASS_FAILED %s',type(exc).__name__)
            latest={r['job']:r for r in jobs}
            latest[TCGCSV_JOB]=last.get(TCGCSV_JOB)
            sealed_refreshed=False
            coverage_recorded=False
            # Bounded hourly feeds must run before the long bulk backfill.
            # The same lock, capacity guard, hour receipts and quotas still apply.
            # PokeWallet runs only with its master switch on (owner decision
            # 4 Dec 2026: eBay then Cardmarket only). Off by default: none of the
            # three jobs calls PokeWallet or writes a receipt, even with a key set.
            pokewallet_key=(getattr(settings,'pokewallet_api_key',None)
                            if getattr(settings,'pokewallet_enabled',False) else None)
            # 24 Dec 2026: the One Piece job has its own switch (default off), so
            # bringing back the Dragon Ball feed does not bring back One Piece.
            if pokewallet_key and getattr(settings,'pokewallet_one_piece_enabled',False):
                prior=latest.get('POKEWALLET_PRICES')
                importer_revision=(POKEWALLET_JOB_REVISION*10 +
                    int(getattr(settings,'pokewallet_pricing_apply_enabled',False)) +
                    100*int(getattr(settings,'pokewallet_one_piece_artwork_matching_enabled',False)) +
                    200*int(getattr(settings,'pokewallet_pricing_coverage_first_enabled',False)))
                # The quota is shared across games and must never be spent in
                # the five-minute loop. A failed or partial pass waits until
                # the next UTC hour; switching from trial to apply runs once.
                if (prior is None or prior['started_at']<hourly_slot(now)
                        or (prior.get('report') or {}).get('importer_revision')!=importer_revision):
                    last_cursor=(prior.get('report') or {}).get('cursor') if prior else None
                    replay=None
                    if (getattr(settings,'pokewallet_pricing_apply_enabled',False)
                            and prior and not (prior.get('report') or {}).get('writes_attempted')):
                        async with user_connection(pool,actor,str(uuid4())) as connection:
                            history=await connection.fetch('''select started_at,report
                              from tcg.catalogue_job_runs where job='POKEWALLET_PRICES'
                              and status='COMPLETE' order by started_at desc limit 8''')
                        replay=unapplied_trial_cursor(history)
                        if replay is not None:
                            last_cursor=replay['cursor']
                    result=await refresh_pokewallet_one_piece(
                        pool,actor,EcbHistoricalFxProvider(timeout_seconds=6),
                        pokewallet_key,
                        dry_run=not getattr(settings,'pokewallet_pricing_apply_enabled',False),
                        request_limit=min(ONE_PIECE_HOURLY_REQUEST_BUDGET,
                            getattr(settings,'pokewallet_pricing_request_limit',60)),
                        previous_cursor=last_cursor,
                        previous_artwork_cursor=(prior.get('report') or {}).get('artwork_cursor') if prior else None,
                        previous_artwork_cursors=(prior.get('report') or {}).get('artwork_cursors') if prior else None,
                        artwork_matching_enabled=getattr(
                            settings,'pokewallet_one_piece_artwork_matching_enabled',False),
                        coverage_first=getattr(settings,'pokewallet_pricing_coverage_first_enabled',False))
                    await receipt(pool,actor,'POKEWALLET_PRICES',
                                  'INCOMPLETE' if result.get('provider_failures') or result.get('reason') else 'COMPLETE',
                                  {'importer_revision':importer_revision,**result,
                                   **({'replayed_trial_started_at':replay['replayed_trial_started_at']}
                                      if replay is not None else {})})
                    if result['writes_attempted']:
                        await record_coverage_safely(pool,actor)
                        coverage_recorded=True
            if (pokewallet_key and
                    getattr(settings,'pokewallet_dragon_ball_enabled',False)):
                prior=latest.get('POKEWALLET_DBS_PRICES')
                importer_revision=(POKEWALLET_DBS_JOB_REVISION*10 +
                    int(getattr(settings,'pokewallet_dragon_ball_apply_enabled',False)) +
                    100*int(getattr(settings,'pokewallet_pricing_coverage_first_enabled',False)) +
                    1000*int(getattr(settings,'pokewallet_dragon_ball_refresh_only_enabled',False)))
                if (prior is None or prior['started_at']<hourly_slot(now)
                        or (prior.get('report') or {}).get('importer_revision')!=importer_revision):
                    last_cursor=(prior.get('report') or {}).get('cursor') if prior else None
                    replay=None
                    if (getattr(settings,'pokewallet_dragon_ball_apply_enabled',False)
                            and prior and not (prior.get('report') or {}).get('writes_attempted')):
                        async with user_connection(pool,actor,str(uuid4())) as connection:
                            history=await connection.fetch("""select started_at,report
                              from tcg.catalogue_job_runs where job='POKEWALLET_DBS_PRICES'
                              and status='COMPLETE' order by started_at desc limit 8""")
                        replay=unapplied_trial_cursor(history)
                        if replay is not None:
                            last_cursor=replay['cursor']
                    result=await refresh_pokewallet_dragon_ball(
                        pool,actor,EcbHistoricalFxProvider(timeout_seconds=6),
                        pokewallet_key,
                        dry_run=not getattr(settings,'pokewallet_dragon_ball_apply_enabled',False),
                        request_limit=min(DBS_HOURLY_REQUEST_BUDGET,
                            getattr(settings,'pokewallet_dragon_ball_request_limit',35)),
                        previous_cursor=last_cursor,
                        coverage_first=getattr(settings,'pokewallet_pricing_coverage_first_enabled',False),
                        refresh_only=getattr(settings,'pokewallet_dragon_ball_refresh_only_enabled',False))
                    await receipt(pool,actor,'POKEWALLET_DBS_PRICES',
                                  'INCOMPLETE' if result.get('provider_failures') or result.get('reason') else 'COMPLETE',
                                  {'importer_revision':importer_revision,**result,
                                   **({'replayed_trial_started_at':replay['replayed_trial_started_at']}
                                      if replay is not None else {})})
                    if result['writes_attempted']:
                        await record_coverage_safely(pool,actor)
                        coverage_recorded=True
            if (pokewallet_key and getattr(settings,'pokewallet_pokemon_enabled',False)):
                prior=latest.get('POKEWALLET_POKEMON_PRICES')
                revision=(POKEWALLET_POKEMON_JOB_REVISION*10 +
                          int(getattr(settings,'pokewallet_pokemon_apply_enabled',False)) +
                          100*int(getattr(settings,'pokewallet_pricing_coverage_first_enabled',False)))
                if (prior is None or prior['started_at']<hourly_slot(now)
                        or (prior.get('report') or {}).get('importer_revision')!=revision):
                    last_cursor=(prior.get('report') or {}).get('cursor') if prior else None
                    if (getattr(settings,'pokewallet_pokemon_apply_enabled',False)
                            and prior and (prior.get('report') or {}).get('dry_run') is True
                            and not (prior.get('report') or {}).get('writes_attempted')):
                        # Replay the trial's input cursor once on enabling writes.
                        last_cursor=(prior.get('report') or {}).get('input_cursor')
                    result=await refresh_pokewallet_pokemon(
                        pool,actor,EcbHistoricalFxProvider(timeout_seconds=6),pokewallet_key,
                        dry_run=not getattr(settings,'pokewallet_pokemon_apply_enabled',False),
                        request_limit=POKEMON_HOURLY_REQUEST_BUDGET,
                        previous_cursor=last_cursor,
                        coverage_first=getattr(settings,'pokewallet_pricing_coverage_first_enabled',False))
                    await receipt(pool,actor,'POKEWALLET_POKEMON_PRICES',
                                  'INCOMPLETE' if result.get('provider_failures') or result.get('reason') else 'COMPLETE',
                                  {'importer_revision':revision,**result})
                    if result['writes_attempted']:
                        await record_coverage_safely(pool,actor)
                        coverage_recorded=True
            # Graded asking prices for raw stock (the "worth grading" marker).
            # Runs first so its small daily allowance is not crowded out; it
            # charges the same daily ledger. Off unless switched on.
            try:
                await asyncio.wait_for(graded_asking_pass(pool,actor,settings),
                                       timeout=GRADED_PASS_TIMEOUT_SECONDS)
            except Exception as exc:
                log.error('EBAY_GRADED_ASKING_FAILED %s',type(exc).__name__)
            # UK eBay asking prices, stock first. One bounded run per UTC hour
            # inside this lock; the collector keeps its own quota ledger and
            # daily cap. A failure here must not stop the feeds that follow.
            try:
                await scheduled_asking_pass(pool,actor,settings,now=now)
            except Exception as exc:
                log.error('EBAY_ASKING_SCHEDULE_FAILED %s',type(exc).__name__)
            # One Piece base cards: shadow searches with the base-card rule, nothing
            # stored (7 Dec 2026). Off unless TCG_ASKING_ONE_PIECE_BASE_SHADOW.
            try:
                from .one_piece_base_shadow import shadow_pass
                await shadow_pass(pool,actor,settings,now=now)
            except Exception as exc:
                log.error('EBAY_ASKING_ONE_PIECE_BASE_SHADOW_FAILED %s',type(exc).__name__)
            # A confirmed scan of a held copy fills a blank card language (7 Dec 2026):
            # hourly, dry run unless TCG_SCAN_LANGUAGE_FILL_APPLY, through the audited
            # blanks-only function. A failure here must not stop the feeds that follow.
            try:
                from .scan_language_fill import scan_language_pass
                await scan_language_pass(pool,actor,now=now)
            except Exception as exc:
                log.error('SCAN_LANGUAGE_FILL_FAILED %s',type(exc).__name__)
            # Read-only, once per process: how CardTrader names One Piece
            # parallels, for an exact Cardmarket bridge. No writes.
            if getattr(settings,'cardtrader_api_token',None):
                try:
                    from .one_piece_cardtrader_probe import probe_once
                    await probe_once(CardTraderClient(api_token=settings.cardtrader_api_token,
                                                      timeout_seconds=20))
                except Exception as exc:
                    log.error('ONE_PIECE_CARDTRADER_PROBE_FAILED %s',type(exc).__name__)
            # Cardmarket daily guides for Magic, Yu-Gi-Oh! and Lorcana catalogue
            # cards, exact links only. Catalogue display; never stock values.
            try:
                await r2_first_cardmarket_pass(pool,actor,now=now)
            except Exception as exc:
                log.error('R2_FIRST_CARDMARKET_GUIDES_FAILED %s',type(exc).__name__)
            # A founder-started Yu-Gi-Oh! picture copy resumes after a restart.
            try:
                from .yugioh_pictures import resume_if_due
                await resume_if_due()
            except Exception as exc:
                log.error('YUGIOH_PICTURE_COPY_RESUME_FAILED %s',type(exc).__name__)
            # Official expansion-level marketplace API: one read for all
            # blueprints in a set, without the 2,000-call eBay Browse bottleneck.
            # This is opt-in and starts as a dry run. It never writes inventory,
            # Shopify prices, ownership, or fabricated sold observations.
            if (getattr(settings,'cardtrader_bulk_guides_enabled',False)
                    and getattr(settings,'cardtrader_api_token',None)):
                prior=latest.get(CARDTRADER_BULK_JOB)
                revision=(CARDTRADER_BULK_REVISION*10 +
                          int(getattr(settings,'cardtrader_bulk_guides_apply_enabled',False)))
                if (prior is None or prior['started_at']<hourly_slot(now) or
                        (prior.get('report') or {}).get('importer_revision')!=revision):
                    prior_report=(prior.get('report') or {}) if prior else {}
                    cursor=cardtrader_resume_cursor(
                        prior_report,revision,
                        apply_enabled=getattr(settings,'cardtrader_bulk_guides_apply_enabled',False))
                    result=await refresh_cardtrader_expansion_guides(
                        pool,actor,EcbHistoricalFxProvider(timeout_seconds=6),
                        CardTraderClient(api_token=settings.cardtrader_api_token,
                                         timeout_seconds=20),
                        dry_run=not getattr(settings,'cardtrader_bulk_guides_apply_enabled',False),
                        expansion_limit=getattr(settings,
                                                'cardtrader_bulk_guides_expansion_limit',15),
                        previous_cursor=cursor,
                        previous_artwork_cursors=prior_report.get('artwork_cursors'),
                        # CardTrader is identity only (owner decision, 4 Dec 2026).
                        write_prices=getattr(settings,'cardtrader_prices_enabled',False))
                    await receipt(pool,actor,CARDTRADER_BULK_JOB,
                                  'INCOMPLETE' if result.get('provider_failures') else 'COMPLETE',
                                  {'importer_revision':revision,**result})
                    if result.get('writes_applied'):
                        await record_coverage_safely(pool,actor)
                        coverage_recorded=True
            # Japanese One Piece / Fusion World from CardTrader Japanese offers (24 Dec 2026).
            # Off unless TCG_CARDTRADER_JAPANESE_GUIDES_ENABLED; dry run unless its apply
            # switch; hourly by its own receipt; never stops the rest of this pass.
            try:
                from .cardtrader_japanese_guides import maintenance_pass as cardtrader_japanese_pass
                japanese=await cardtrader_japanese_pass(pool,actor,settings)
                if japanese and japanese.get('writes_applied'):
                    await record_coverage_safely(pool,actor)
                    coverage_recorded=True
            except Exception as exc:
                log.error('CARDTRADER_JAPANESE_GUIDES_FAILED %s',type(exc).__name__)
            # Japanese-language figures for Japanese rows showing a mixed Cardmarket guide
            # (24 Dec 2026). Off unless TCG_JAPANESE_LANGUAGE_PRICES_ENABLED; dry run unless its
            # apply switch; hourly by its own receipt; never stops the rest of this pass.
            try:
                from .japanese_language_prices import maintenance_pass as japanese_language_pass
                japanese_language=await japanese_language_pass(pool,actor,settings)
                if japanese_language and japanese_language.get('writes_applied'):
                    await record_coverage_safely(pool,actor)
                    coverage_recorded=True
            except Exception as exc:
                log.error('JAPANESE_LANGUAGE_PRICES_FAILED %s',type(exc).__name__)
            # Drop Rate's own rules-verified 04:00 UK catalogue values.
            # This runs inside the existing worker lock/capacity guard and
            # never mutates founder/consignor inventory or Shopify directly.
            if getattr(settings,'drop_rate_daily_model_enabled',False):
                prior=latest.get(DROP_RATE_DAILY_JOB)
                revision=(DROP_RATE_DAILY_REVISION*10+
                          int(getattr(settings,'drop_rate_daily_model_apply_enabled',False)))
                if daily_model_due(prior,now,revision=revision):
                    prior_report=(prior.get('report') or {}) if prior else {}
                    cursor=prior_report.get('cursor')
                    # Dry-run => apply and algorithm revisions replay the
                    # assessed window, never silently skip eligible cards.
                    if prior_report.get('importer_revision')!=revision:
                        cursor=prior_report.get('input_cursor')
                    run_id=await receipt(pool,actor,DROP_RATE_DAILY_JOB,'RUNNING',{
                        'importer_revision':revision,'input_cursor':cursor,
                        'scope':'CARD_CATALOGUE_ONLY'})
                    status='FAILED'
                    result={'importer_revision':revision,'reason':'NOT_STARTED'}
                    try:
                        result=await run_daily_reference_model(
                            pool,actor,
                            dry_run=not getattr(settings,'drop_rate_daily_model_apply_enabled',False),
                            limit=getattr(settings,'drop_rate_daily_model_batch_limit',1000),
                            previous_cursor=cursor,
                            now=datetime.now(timezone.utc))
                        result={'importer_revision':revision,**result}
                        status='COMPLETE'
                    except asyncio.CancelledError:
                        result={'importer_revision':revision,'reason':'INTERRUPTED',
                                'input_cursor':cursor}
                        raise
                    except Exception as exc:
                        result={'importer_revision':revision,
                                'reason':type(exc).__name__,
                                'input_cursor':cursor}
                    finally:
                        await receipt(pool,actor,DROP_RATE_DAILY_JOB,status,result,run_id)
                    if result.get('writes_applied'):
                        await record_coverage_safely(pool,actor)
                        coverage_recorded=True
            # The hourly quota feeds run before *all* bulk work, including
            # daily metadata. A slow metadata source cannot spend their slot.
            if getattr(settings,'tcgcsv_free_enabled',False):
                try:
                    result=await asyncio.wait_for(
                        refresh_exports(pool,actor,previous=last.get(TCGCSV_JOB)),timeout=600)
                    if result and result.get('writes_attempted'):
                        await record_coverage_safely(pool,actor)
                        coverage_recorded=True
                except asyncio.TimeoutError:
                    log.error('TCGCSV_DAILY_IMPORT_TIMEOUT')
            # Blank Pokémon reference pictures from TCGCSV (owner decision
            # 14 Dec 2026). Off unless TCG_TCGCSV_POKEMON_ARTWORK_ENABLED; once
            # a day by its own receipt; never stops the rest of this pass.
            try:
                await tcgcsv_pokemon_daily_fill(pool,actor)
            except Exception as exc:
                log.error('TCGCSV_POKEMON_ARTWORK_FAILED %s',type(exc).__name__)
            # eBay UK asking prices for exact comic and manga editions (19 Dec 2026): the founder
            # look-up, run by itself. Off unless TCG_BOOK_ASKING_AUTO_ENABLED; bounded per pass
            # and by the shared 500-call day; never raises into this pass.
            try:
                await book_asking_auto_pass(pool,settings,actor)
            except Exception as exc:
                log.error('BOOK_ASKING_AUTO_FAILED %s',type(exc).__name__)
            # Blank Pokémon pictures TCGCSV cannot match, from reviewed CardTrader
            # expansions (19 Dec 2026): same number, name and language only. Off
            # unless TCG_CARDTRADER_POKEMON_PICTURES_ENABLED; once a day by its own
            # receipt; never stops the rest of this pass.
            try:
                from .cardtrader_pokemon_pictures import daily_fill as cardtrader_pokemon_daily_fill
                await cardtrader_pokemon_daily_fill(pool,actor,settings)
            except Exception as exc:
                log.error('CARDTRADER_POKEMON_PICTURES_FAILED %s',type(exc).__name__)
            # Stored 180-pixel CardTrader thumbnails swapped for the full upload of the same
            # blueprint (20 Dec 2026). Off unless TCG_CARDTRADER_PICTURE_FULL_SIZE_ENABLED;
            # once a day by its receipt, 300 rows a pass; never stops the rest of this pass.
            try:
                from .cardtrader_pokemon_pictures import full_size_daily as cardtrader_full_size_daily
                await cardtrader_full_size_daily(pool,actor)
            except Exception as exc:
                log.error('CARDTRADER_PICTURE_FULL_SIZE_FAILED %s',type(exc).__name__)
            # English display text for Japanese printings (owner decision 19 Dec 2026). Off unless
            # TCG_ENGLISH_DISPLAY_FILL_ENABLED; once a day by its receipt; never raises into this pass.
            try:
                await english_display_daily_fill(pool,actor)
            except Exception as exc:
                log.error('ENGLISH_DISPLAY_FAILED %s',type(exc).__name__)
            # Held stock with no library link at all: link the rows that match exactly one
            # printing (15 Dec 2026). Off unless TCG_UNLINKED_STOCK_LINKS_ENABLED; once a UTC
            # day; never raises into this pass.
            try:
                await unlinked_stock_daily_pass(pool,actor)
            except Exception as exc:
                log.error('UNLINKED_STOCK_LINKS_FAILED %s',type(exc).__name__)
            if weekly_price_due(latest.get('CATALOGUE_VALUES'),now,revision=CATALOGUE_VALUE_REVISION):
                await refresh_catalogue_values(pool,actor)
            guide_values_applied=False
            if weekly_price_due(latest.get('CARDMARKET_VALUES'),now,revision=CARDMARKET_VALUE_REVISION):
                await refresh_cardmarket_values(pool,actor)
                guide_values_applied=True
            due_sources=[source for source in SOURCES
                         if due(last.get(source),now,revision=SOURCE_REVISIONS.get(source,1))]
            if len(due_sources)>1:
                # R6: printings scans read but the library lacks are retried
                # first: their games' sources run before the others.
                try:
                    async with user_connection(pool,actor,str(uuid4())) as connection:
                        missing=await open_missing_printings(connection)
                    due_sources=sources_first(due_sources,missing)
                    if missing:
                        log.warning('MISSING_PRINTINGS open=%s first=%s',len(missing),','.join(due_sources))
                except Exception as exc:
                    log.error('MISSING_PRINTINGS_ORDER_FAILED %s',type(exc).__name__)
            for source in due_sources:
                await sync_source(pool,actor,source,settings)
            # R6: every reference picture fingerprinted for the scanner the same
            # day, not only the import hook's 100 newest. One paced, time-bounded
            # step per pass, after the source syncs; resumes until drained.
            try:
                fingerprints=await run_daily_index(pool,actor,slot=daily_slot(now))
                if fingerprints.get('executed'):
                    log.warning('Daily picture index status=%s indexed=%s attempted=%s drained=%s stopped=%s',
                                fingerprints.get('status'),fingerprints.get('indexed'),
                                fingerprints.get('attempted'),fingerprints.get('drained'),
                                fingerprints.get('stopped'))
            except Exception as exc:
                log.error('REFERENCE_FINGERPRINT_DAILY_FAILED %s',type(exc).__name__)
            sealed_daily=bool(getattr(settings,'sealed_prices_daily_enabled',False))
            if sealed_prices_due(latest.get('SEALED_REFERENCE_PRICES'),now,daily=sealed_daily):
                # Off: the call is exactly as before.
                await (refresh_sealed_prices(pool,actor,daily=True) if sealed_daily
                       else refresh_sealed_prices(pool,actor))
                sealed_refreshed=True
            # Owner decision (28 Nov 2026): Cardmarket is downloaded daily, at
            # 03:00 UK time. The guides it writes expire after one day, so a
            # weekly run left them missing for six days whenever it completed.
            weekly_due=due(latest.get('REFERENCE_PRICES'),now,revision=REFERENCE_JOB_REVISION)
            if weekly_due:
                # Record the complete database scope before a potentially long
                # first fill; the final receipt then reflects its progress.
                await record_coverage_safely(pool,actor)
                await warm_prices(pool,actor,settings.catalogue_price_refresh_limit,
                                  getattr(settings,'cardtrader_api_token',''))
                await refresh_cardmarket_values(pool,actor)
                await record_coverage_safely(pool,actor)
                coverage_recorded=True
            elif (getattr(settings,'one_piece_base_recovery_enabled',False)
                  and one_piece_recovery_due(latest.get(ONE_PIECE_BASE_RECOVERY_JOB),now)):
                if await run_one_piece_base_recovery(pool,actor)=='COMPLETE':
                    await record_coverage_safely(pool,actor)
                    coverage_recorded=True
            if (not weekly_due and not guide_values_applied
                    and guide_values_lag_prices(latest)):
                # The last price run did not reach its closing guide step
                # (interrupted, or still backing off). Restore stock guide
                # values from the stored quotes now; no provider is called.
                await refresh_cardmarket_values(pool,actor)
            if (not coverage_recorded and
                (sealed_refreshed or due(latest.get('CATALOGUE_COVERAGE'),now)
                  or coverage_lags_pricing(latest))):
                # Retry only the cheap, read-only coverage receipt when the
                # source refresh succeeded but the final summary timed out.
                await record_coverage_safely(pool,actor)
            # The stored "price shown" sweep (catalogue_shown_prices.py) runs from run_loop, right
            # after this pass, under its own lock: an early return or a failure here cannot skip it.
        finally:await lock.execute('select pg_advisory_unlock($1)',847220092)


def publication_review_blockers(exc):
    """Blockers when a publish 422 means 'this item needs a person', else None.

    publish_inventory_to_shopify raises 422 with a dict detail listing
    ``missing`` (eligibility) or ``blockers`` (launch completeness) before it
    touches Shopify. Those are not retryable; any other 422 still is.
    """
    if getattr(exc,'status_code',None)!=422 or not isinstance(exc.detail,dict):return None
    blockers=exc.detail.get('missing') or exc.detail.get('blockers')
    if not isinstance(blockers,list) or not blockers:return None
    return [str(blocker)[:200] for blocker in blockers[:20]]


async def shopify_pass(pool,settings):
    if not settings.shopify_publish_enabled or not settings.shopify_seller_sync_enabled:
        log.warning('Automatic Shopify sync paused: publication or seller sync is disabled');return
    actor=UUID(settings.catalogue_maintenance_actor_user_id)
    async with lock_session(pool) as lock:
        if not await lock.fetchval('select pg_try_advisory_lock($1)',847220093):return
        try:
            async with user_connection(pool,actor,str(uuid4())) as connection:
                await require_platform_admin(connection)
                candidates=await connection.fetch(SHOPIFY_CANDIDATES)
                previous=await connection.fetchval("select max(started_at) from tcg.catalogue_job_runs where job='SHOPIFY_SYNC'")
            publication_failures=0
            publication_incomplete=0
            publication_needs_review=0
            for item in candidates:
                report={'inventory_id':str(item['id']),'version':item['version']}
                run=await receipt(pool,actor,'SHOPIFY_SYNC','RUNNING',report)
                try:
                    async with actor_connection(pool,actor) as connection:
                        # Every listing uses a stock picture (owner rule 29 Nov
                        # 2026). Sell prepares it, but an imported card never
                        # went through Sell, and a Sell-time failure (e.g. a
                        # Shopify error) must be retried, or the card can never
                        # pass the picture check. Never raises; NONE when no
                        # trusted picture exists for the exact printing.
                        await ensure_stock_image(connection,inventory_id=item['id'],owner_id=item['owner_id'],
                            user_id=_uuid_or(item.get('sell_actor'),actor))
                        result=await publish_inventory_to_shopify(connection,inventory_id=item['id'],owner_id=item['owner_id'],
                            expected_version=item['version'],actor_user_id=actor,automation_event_id=None,
                            request_id=str(run),test_mode=False)
                    report['result']=result['status'];status='COMPLETE'
                except asyncio.CancelledError:raise
                except ShopifyMediaScopeRequired:
                    report.update(result='PERMISSION_REQUIRED',reason='MISSING_WRITE_FILES_SCOPE',required_scope='write_files')
                    status='INCOMPLETE'
                except HTTPException as exc:
                    # 3 Dec 2026: the receipt and log said only "502", so a
                    # card that failed every pass could not be traced. Keep
                    # our own reason code and message (and blockers), never
                    # provider payloads or secrets.
                    reason=publication_failure_reason(exc.detail)
                    blockers=publication_review_blockers(exc)
                    if blockers is not None:
                        # The item is not eligible yet (no approved picture,
                        # no shipping profile, ...). Nothing can be retried
                        # until a person fixes it, so this is a recorded skip,
                        # not an incomplete run. The candidate query re-checks
                        # it after six hours, so a fix is picked up later.
                        report.update(result='NEEDS_REVIEW',http_status=exc.status_code,blockers=blockers,**reason)
                        status='COMPLETE';publication_needs_review+=1
                    else:
                        report.update(result='REVIEW_OR_RETRY_REQUIRED',http_status=exc.status_code,**reason)
                        status='FAILED' if exc.status_code>=500 or exc.status_code==429 else 'INCOMPLETE'
                    log.warning('SHOPIFY_SYNC_NOT_LISTED inventory_id=%s status=%s code=%s reason=%s',
                                item['id'],exc.status_code,reason.get('reason_code'),reason.get('reason'))
                except Exception as exc:
                    report.update(result='RETRY_REQUIRED',reason=type(exc).__name__);status='FAILED'
                publication_failures += status == 'FAILED'
                publication_incomplete += status == 'INCOMPLETE'
                await receipt(pool,actor,'SHOPIFY_SYNC',status,report,run)
            # Exact physical slab-front/back photo proof remains independent
            # of a Shopify publication link. Add owner-visible exceptions, but
            # never auto-unpublish a founder's item or override prior review.
            graded_audit={'graded_published_checked':0,'missing':0,
                          'new_or_reopened':0,'existing_open':0,'resolved':0,
                          'shopify_publications_changed':0,'ownership_changed':0}
            graded_audit_failed=False
            try:
                async with actor_connection(pool,actor) as connection:
                    graded_audit=await audit_published_graded_media(
                        connection,actor_user_id=actor)
            except Exception as exc:
                # A media integrity audit must not interrupt order, inventory
                # or financial workflows. Preserve failure in the durable
                # Shopify job receipt so operators know the audit is not clean.
                graded_audit_failed=True
                graded_audit['failure_type']=type(exc).__name__
                log.error('SHOPIFY_GRADED_MEDIA_AUDIT_FAILED type=%s',type(exc).__name__)
            # Owner direction 5 Dec 2026: no slab's grader photo is a silent dead end. Each slab's outcome
            # is recorded, PSA/ACE slabs are looked up again once a day for 7 days (self-spaced, inside
            # PSA's limit) and the founders see "Slabs that need a grader photo". Never raises.
            grader_photos=await run_slab_grader_retry(pool,actor,settings=settings)
            prices=await reconcile_shopify_product_prices(pool,limit=25,request_id=str(uuid4()))
            # 14 Dec 2026: shared listings (pools) carry their copies' agreed Store Price
            # (docs/PRICING_RULES.md, "Pooled listings"). Off unless TCG_POOL_PRICE_SYNC_ENABLED.
            from .shopify_pipeline import _client as _shopify_client
            pool_prices=await shopify_pool_prices.automatic_step(pool,_shopify_client)
            if candidates or prices['candidate_count'] or (pool_prices or {}).get('ready') or previous is None or previous<datetime.now(timezone.utc)-timedelta(hours=1):
                status='INCOMPLETE' if publication_failures or publication_incomplete or graded_audit_failed or prices.get('failed_count') or prices.get('retry_required_count') or (pool_prices or {}).get('failed') or (pool_prices or {}).get('failed_type') else 'COMPLETE'
                await receipt(pool,actor,'SHOPIFY_SYNC',status,{'publication_candidates':len(candidates),
                    'publication_failures':publication_failures,'publication_incomplete':publication_incomplete,
                    'publication_needs_review':publication_needs_review,
                    'price_candidates':prices['candidate_count'],'prices_synced':prices['synced_count'],
                    'price_failures':prices.get('failed_count',0),'pool_prices':pool_prices,'graded_media_audit':graded_audit,
                    'slab_grader_photos':grader_photos,'heartbeat':True})
                log.warning('Automatic Shopify sync candidates=%s needs_review=%s prices=%s status=%s',
                            len(candidates),publication_needs_review,prices['synced_count'],status)
        finally:await lock.execute('select pg_advisory_unlock($1)',847220093)


async def shown_prices_pass(pool,settings):
    """The catalogue shown-price sweep (TCG_SQL_VALUE_SORT_ENABLED). Never raises, except cancellation."""
    if not getattr(settings,'catalogue_maintenance_actor_user_id',None):return None
    try:
        from .catalogue_shown_prices import sweep_pass
        return await sweep_pass(pool,UUID(str(settings.catalogue_maintenance_actor_user_id)))
    except asyncio.CancelledError:raise
    except Exception as exc:
        log.error('CATALOGUE_SHOWN_PRICES_PASS_FAILED %s',type(exc).__name__)
        return None


async def run_loop(pool,settings,*,shopify=False,wakeup=None):
    last_archive_window_checked = None
    next_r2_archive_check = 0.0
    next_source_archive_check = 0.0
    next_reference_cache_check = 0.0
    reference_cache_cursor = None
    next_live_publication_check = 0.0
    next_market_publication_check = 0.0
    next_value_expiry_check = 0.0
    next_psa_cache_purge = 0.0
    shown_prices_checked = False
    while True:
        # Clear BEFORE scanning: an approval during a pass must cause another
        # pass, not disappear into a subsequent clear/sleep race.
        if wakeup is not None:wakeup.clear()
        if not shopify:
            # This executes before the capacity guard, including on startup.
            # Bound retries to once/hour per process; DB advisory locking and
            # content receipts protect overlapping deployments and retries.
            loop_time = asyncio.get_running_loop().time()
            if (getattr(settings, "history_r2_archive_enabled", False)
                    and loop_time >= next_r2_archive_check):
                next_r2_archive_check = loop_time + 3600
                try:
                    result = await archive_reference_history(
                        pool, UUID(settings.catalogue_maintenance_actor_user_id),
                        cleanup=getattr(settings, "history_r2_archive_cleanup_enabled", False))
                    log.warning("CATALOGUE_R2_HISTORY_ARCHIVE %s", json.dumps(result, sort_keys=True))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.error("CATALOGUE_R2_HISTORY_ARCHIVE_FAILED type=%s", type(exc).__name__)
            # 11 Dec 2026: PSA look-ups are cached at most 60 days; expired rows are deleted daily (job PSA_CACHE_PURGE).
            if loop_time >= next_psa_cache_purge:
                next_psa_cache_purge = loop_time + PSA_CACHE_PURGE_SECONDS
                try:
                    await psa_cache_purge_pass(pool, UUID(settings.catalogue_maintenance_actor_user_id))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.error("PSA_CACHE_PURGE_FAILED type=%s", type(exc).__name__)
            # 11 Dec 2026: stored per-copy values lapse on their own (90-day sold rule,
            # Cardmarket freshness), hourly, as the retired Trawl pass did. No money moves.
            if loop_time >= next_value_expiry_check:
                next_value_expiry_check = loop_time + VALUE_EXPIRY_SECONDS
                try:
                    expired = await expire_stale_values_pass(
                        pool, UUID(settings.catalogue_maintenance_actor_user_id), datetime.now(timezone.utc))
                    if expired:
                        log.warning("INVENTORY_VALUE_EXPIRY expired=%s", expired)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.error("INVENTORY_VALUE_EXPIRY_FAILED type=%s", type(exc).__name__)
            # Observe once per eligible UK day without making *any* history
            # changes. Works even when the 400 MB price guard defers imports.
            window = archive_check_window(datetime.now(timezone.utc))
            if window is not None and window != last_archive_window_checked:
                try:
                    report = await check_archive_backlog(
                        pool, UUID(settings.catalogue_maintenance_actor_user_id), window)
                except asyncio.CancelledError:raise
                except Exception as exc:
                    log.error('CATALOGUE_ARCHIVE_BACKLOG_CHECK_FAILED type=%s', type(exc).__name__)
                else:
                    last_archive_window_checked = window
                    if report['status'] == 'OVERDUE':
                        log.error('CATALOGUE_ARCHIVE_BACKLOG_OVERDUE %s',
                                  json.dumps(report, sort_keys=True))
                    else:
                        log.info('CATALOGUE_ARCHIVE_BACKLOG_CURRENT %s',
                                 json.dumps(report, sort_keys=True))
        if not shopify and not shown_prices_checked:
            # After a boot: a stale stored order is refreshed before the (possibly long) first pass.
            shown_prices_checked = True
            await shown_prices_pass(pool,settings)
        try:await (shopify_pass if shopify else daily_pass)(pool,settings)
        except asyncio.CancelledError:raise
        except Exception as exc:
            # Never log query parameters, provider responses or credentials.
            # The terminal Python frame identifies a broken workflow stage
            # without exposing any SQL data or secrets in production logs.
            trace = exc.__traceback__
            while trace is not None and trace.tb_next is not None:
                trace = trace.tb_next
            location = (f"{trace.tb_frame.f_code.co_filename.rsplit('/', 1)[-1]}:"
                        f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}") if trace else "unknown"
            log.error('Catalogue maintenance job=%s failed type=%s location=%s',
                      'SHOPIFY' if shopify else 'DAILY',type(exc).__name__,location)
        if not shopify:
            # 19 Dec 2026, rescheduled 20 Dec: the figure each library browse row shows, stored
            # for "highest value first". Straight after the price jobs of the pass above, whether
            # or not that pass finished; due by its receipts (catalogue_shown_prices.plan).
            await shown_prices_pass(pool,settings)
        # Private, immutable source evidence follows the existing pricing jobs.
        # No new provider requests, database job labels or import writes. Content
        # addresses make overlapping deployments/retries safe to reuse.
        loop_time = asyncio.get_running_loop().time()
        if (not shopify and getattr(settings, 'catalogue_source_archive_enabled', False)
                and loop_time >= next_source_archive_check):
            next_source_archive_check = loop_time + 3600
            try:
                source_report = await archive_reviewed_openlibrary_sources(apply=True)
                summary = {key: source_report[key] for key in (
                    'archive_id', 'status', 'uploaded', 'file_count', 'source_bytes', 'manifest_object')}
                log.warning('CATALOGUE_R2_SOURCE_ARCHIVE %s', json.dumps(summary, sort_keys=True))
                next_source_archive_check = asyncio.get_running_loop().time() + 86400
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error('CATALOGUE_R2_SOURCE_ARCHIVE_FAILED type=%s', type(exc).__name__)
        if (not shopify and catalogue_r2_market.enabled('BUILD')
                and asyncio.get_running_loop().time() >= next_market_publication_check):
            try:
                market_report = await asyncio.wait_for(
                    catalogue_r2_market.publish(pool, UUID(settings.catalogue_maintenance_actor_user_id)),
                    timeout=R2_PUBLICATION_TIMEOUT_SECONDS)
                log.warning('CATALOGUE_R2_MARKET_PUBLICATION %s',json.dumps(market_report,sort_keys=True))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                next_market_publication_check = asyncio.get_running_loop().time() + R2_PUBLICATION_RETRY_SECONDS
                log.error('CATALOGUE_R2_MARKET_PUBLICATION_FAILED type=%s',type(exc).__name__)
        if (not shopify and catalogue_r2_live.enabled('BUILD')
                and asyncio.get_running_loop().time() >= next_live_publication_check):
            # Await cancellation/lock cleanup before returning to pricing:
            # never detach a publisher or start a competing attempt.
            live_budget = asyncio.timeout(R2_LIVE_PUBLICATION_TIMEOUT_SECONDS)
            try:
                async with live_budget:
                    live_report = await catalogue_r2_live.publish(pool,
                        UUID(settings.catalogue_maintenance_actor_user_id))
                log.warning('CATALOGUE_R2_LIVE_PUBLICATION %s',json.dumps(live_report,sort_keys=True))
                if live_report.get('status') in R2_LIVE_RETRY_LATER_STATUSES:
                    next_live_publication_check = (asyncio.get_running_loop().time()
                                                   + R2_PUBLICATION_RETRY_SECONDS)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                next_live_publication_check = (asyncio.get_running_loop().time()
                                               + R2_PUBLICATION_RETRY_SECONDS)
                if live_budget.expired():
                    log.error('CATALOGUE_R2_LIVE_PUBLICATION_TIMEOUT timeout_seconds=%s',
                              R2_LIVE_PUBLICATION_TIMEOUT_SECONDS)
                else:
                    # A query or storage call inside the run gave up on its own
                    # (before 1 Dec 2026 this was misreported as the run limit).
                    log.error('CATALOGUE_R2_LIVE_PUBLICATION_FAILED type=TimeoutError')
            except Exception as exc:
                next_live_publication_check = (asyncio.get_running_loop().time()
                                               + R2_PUBLICATION_RETRY_SECONDS)
                log.error('CATALOGUE_R2_LIVE_PUBLICATION_FAILED type=%s',type(exc).__name__)
        if (not shopify and getattr(settings, 'catalogue_r2_cache_build_enabled', False)
                and asyncio.get_running_loop().time() >= next_reference_cache_check):
            next_reference_cache_check = asyncio.get_running_loop().time() + 300
            # Four batches of five exact sets, after normal pricing. The cursor
            # advances past oversized sets; misses always retain live DB delivery.
            # No provider quota or database mutation is involved in warming.
            for _ in range(4):
                try:
                    cache_report = await warm_reference_snapshots(pool,
                        UUID(settings.catalogue_maintenance_actor_user_id),
                        cursor=reference_cache_cursor, limit=5,
                        verify_query_parity=(_ == 0))
                    reference_cache_cursor = cache_report['next_cursor']
                    log.warning('CATALOGUE_R2_REFERENCE_CACHE_BUILD %s',
                        json.dumps(cache_report, sort_keys=True))
                    if not cache_report['has_more']:
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.error('CATALOGUE_R2_REFERENCE_CACHE_BUILD_FAILED type=%s', type(exc).__name__)
                    break
        if wakeup is None:
            await asyncio.sleep(60 if shopify else 300)
        else:
            try:await asyncio.wait_for(wakeup.wait(),timeout=60 if shopify else 300)
            except asyncio.TimeoutError:pass
