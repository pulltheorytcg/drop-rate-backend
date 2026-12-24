"""Whole-catalogue R2 content with transactionally fresh, owner-specific SQL overlays.

Only closed, shared identity/display projections enter storage. Prices, mappings,
book validation, media approvals, inventory and ownership remain live SQL rules.
Publication never deletes source rows. An incomplete object set cannot be used,
and cold downloads happen off the customer request transaction.

An invalidated set (the source changed and the new set is not yet published) is
refused by default. The one exception is trading-card browse pages, which may
keep showing the last published set for a bounded time; see ``read``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re
import time
from uuid import UUID, uuid4

import asyncpg

from .access_control import require_platform_admin
from .unlinked_items import UNLINKED_VARIANTS_SQL
from .db import user_connection
from .job_database import lock_session
from .object_storage import ObjectStorageError, configured_object_storage
from .catalogue_r2_index import SharedReferenceIndex
from .catalogue_r2_navigation import build_navigation, owned_navigation
from .catalogue_r2_browse import build_browse_index, indexed_browse_sql, indexed_catalogue_query, indexed_value_sql

log = logging.getLogger(__name__)


def public_game_parity_diff(original, computed):
    """Only public game directory fields; no owner or account data in logs."""
    allowed=('game','languages','products','sets')
    a={r['system_code']:r for r in original if r.get('system_code')}
    b={r['system_code']:r for r in computed if r.get('system_code')}
    changes=[]
    for system in sorted(set(a)|set(b))[:20]:
        lhs,rhs=a.get(system,{}),b.get(system,{})
        fields={
            name:dict(sql=lhs.get(name),r2=rhs.get(name))
            for name in allowed if lhs.get(name)!=rhs.get(name)
        }
        if fields:
            changes.append(dict(system_code=system,fields=fields))
    return dict(sql_order=[r.get('system_code') for r in original[:20]],
                r2_order=[r.get('system_code') for r in computed[:20]],
                differences=changes)


def public_set_parity_diff(original, computed):
    """Public set metadata only; owner counts and valuations never enter logs."""
    fields=('system_code','set_id','set_name','language','provider','game',
            'release_date','indexed_count','card_count','total_count',
            'checklist_status')
    def clean(value):
        return value.isoformat() if hasattr(value,'isoformat') else value
    items=[]
    for idx in range(min(max(len(original),len(computed)),12)):
        a=original[idx] if idx<len(original) else {}
        b=computed[idx] if idx<len(computed) else {}
        changes={
            k:dict(sql=clean(a.get(k)),r2=clean(b.get(k)))
            for k in fields if a.get(k)!=b.get(k)
        }
        private_aggregates=('owned_count','owned_value_minor','unknown_values')
        if any(a.get(k)!=b.get(k) for k in private_aggregates):
            changes['owner_aggregates']='DIFFERENT'  # Never include values.
        if changes:
            items.append(dict(position=idx,fields=changes))
    return dict(sql_rows=len(original),r2_rows=len(computed),
                differences=items)


SCHEMA = 'drop-rate-live-catalogue-v2'
MAX_BYTES = 64_000_000
MAX_PARTS = 300
CHUNK_ROWS = 500
LOCK_ID = 847220097
STATE_SQL = '''select generation,published_generation,manifest,published_at
 from tcg_private.live_catalogue_r2_publication where singleton'''

# No SELECT *, attributes, source evidence, user IDs or physical-copy fields.
RELATIONS = {
    'reference_cards': (('provider','text'),('system_code','text'),('language','text'),
        ('provider_id','text'),('set_id','text'),('name','text'),('card_number','text'),
        ('rarity','text'),('image_url','text'),('source_url','text'),('number_key','text')),
    'reference_sets': (('provider','text'),('system_code','text'),('language','text'),
        ('set_id','text'),('name','text'),('release_date','date'),('declared_card_count','integer')),
    'reference_sealed_products': (('provider','text'),('system_code','text'),('language','text'),
        ('provider_id','text'),('set_id','text'),('name','text'),('product_type','text'),
        ('image_url','text'),('source_url','text')),
    'catalogue_products': (('id','uuid'),('product_type','text'),('game','text'),('name','text'),
        ('set_name','text'),('card_number','text'),('variant','text'),('rarity','text'),('language','text')),
    'catalogue_product_profiles': (('catalogue_id','uuid'),('system_code','text'),
        ('collectible_type','text'),('set_code','text'),('release_date','date'),('identity_status','text')),
}
KEYS = {name: ('provider','system_code','language', 'set_id' if name=='reference_sets' else 'provider_id')
        for name in RELATIONS if name.startswith('reference_')}
KEYS.update(catalogue_products=('id',), catalogue_product_profiles=('catalogue_id',))


def enabled(kind):
    return os.getenv(f'TCG_R2_LIVE_CATALOGUE_{kind}_ENABLED', 'false').lower() in {'true','1'}


def chunk_sql(relation):
    fields = ','.join(name for name, _ in RELATIONS[relation])
    order = ','.join(KEYS[relation])
    # Seller-entered identities remain in their owner's collection until review.
    # Neither their metadata nor attribution belongs in a shared R2 catalogue.
    guard = ''
    if relation == 'catalogue_products':
        guard = """where not exists(select 1 from tcg.catalogue_product_profiles private_profile
          where private_profile.catalogue_id=catalogue_products.id
          and private_profile.system_code in ('SPORTS_CARDS','FIGURES')
          and private_profile.identity_status is distinct from 'VERIFIED')
          and catalogue_products.variant not in """ + UNLINKED_VARIANTS_SQL
    elif relation == 'catalogue_product_profiles':
        # A hidden out-of-scope book's profile is not published, so the index
        # skips that book exactly as SOURCE_CTE does (4 Dec 2026).
        guard = ("where (coalesce(system_code,'') not in ('SPORTS_CARDS','FIGURES') or identity_status='VERIFIED')"
                 " and identity_status is distinct from 'HIDDEN_OUT_OF_SCOPE'")
    return f'''select coalesce(jsonb_agg(to_jsonb(page) order by {order}),'[]'::jsonb)::text as payload
      from (select {fields} from tcg.{relation} {guard} order by {order} limit $1 offset $2) page'''


def parse_part(raw, relation, digest, size, count):
    if (not isinstance(raw,bytes) or len(raw)!=size or not 0<size<=4_000_000
            or hashlib.sha256(raw).hexdigest()!=digest):
        raise ObjectStorageError('Live catalogue part failed integrity verification')
    rows = json.loads(raw)
    columns = {name for name, _ in RELATIONS[relation]}
    if not isinstance(rows,list) or len(rows)!=count or not 0<count<=CHUNK_ROWS:
        raise ObjectStorageError('Live catalogue part count is invalid')
    for row in rows:
        if (not isinstance(row,dict) or set(row)!=columns
                or any(value is not None and not isinstance(value,(str,int)) for value in row.values())
                or any(not isinstance(row[key],str) or not row[key] for key in KEYS[relation])):
            raise ObjectStorageError('Live catalogue part contains unexpected fields or identity')
    return rows


def validate_manifest(value, generation):
    if isinstance(value,str):
        value=json.loads(value)
    if (not isinstance(value,dict) or set(value)!={'schema','generation','counts','parts','raw_bytes'}
            or value['schema']!=SCHEMA or value['generation']!=generation
            or not isinstance(value['parts'],list) or len(value['parts'])>MAX_PARTS
            or not isinstance(value['counts'],dict) or set(value['counts'])!=set(RELATIONS)):
        raise ObjectStorageError('Invalid live catalogue manifest')
    counts = dict.fromkeys(RELATIONS,0)
    size = 0
    seen = set()
    for part in value['parts']:
        if (not isinstance(part,dict) or set(part)!={'relation','sha256','raw_bytes','rows'}
                or part['relation'] not in RELATIONS
                or not re.fullmatch('[a-f0-9]{64}',str(part['sha256']))
                or type(part['raw_bytes']) is not int or not 0<part['raw_bytes']<=4_000_000
                or type(part['rows']) is not int or not 0<part['rows']<=CHUNK_ROWS
                or part['sha256'] in seen):
            raise ObjectStorageError('Invalid live catalogue part descriptor')
        seen.add(part['sha256'])
        counts[part['relation']] += part['rows']
        size += part['raw_bytes']
    if (counts!=value['counts'] or size!=value['raw_bytes'] or not 0<size<=MAX_BYTES
            or any(type(n) is not int for n in value['counts'].values())):
        raise ObjectStorageError('Live catalogue completeness check failed')
    return value


@dataclass(frozen=True)
class LiveCatalogue:
    generation: int
    manifest_digest: str
    rows: dict
    scope_index: SharedReferenceIndex | None = field(default=None, repr=False, compare=False)

    def sql(self, query, params, *, systems=None, language='', provider=None, set_id=''):
        """Replace shared content only. Existing SQL still owns every decision."""
        if not query.startswith('\nwith reference_base as not materialized ('):
            raise ValueError('Unexpected catalogue query shape')
        params = list(params)
        ctes=[]
        for table, columns in RELATIONS.items():
            rows=self.rows[table]
            # The source population and SQL decisions are unchanged. Only
            # reference collection is indexed in Railway (not PostgreSQL).
            # Canonical products remain complete for exact-link suppression.
            if table.startswith('reference_'):
                if self.scope_index is not None:
                    rows=self.scope_index.select(table,rows,
                        systems=systems,language=language,provider=provider,
                        set_id=set_id)
                else:
                    rows=[r for r in rows if (not systems or r['system_code'] in systems)
                        and (not language or r['language']==language)
                        and (provider is None or r['provider']==provider)
                        and (not set_id or r['set_id']==set_id)]
            # Bind compact column arrays, not one very large JSONB recordset.
            # JSONB decoding multiplied memory and parse work on the production
            # database. Text arrays keep date/UUID transport consistent across
            # drivers; casts retain the original SQL column types. Every array
            # comes from the same row order, including NULLs.
            arrays=[]
            for name,kind in columns:
                params.append([None if r[name] is None else str(r[name]) for r in rows])
                arrays.append(f'${len(params)}::text[]')
            fields=','.join(f'x.{name}::{kind} as {name}' for name,kind in columns)
            names=','.join(name for name,_ in columns)
            ctes.append(f'live_r2_{table} as (select {fields} from unnest({",".join(arrays)}) as x({names}))')
            query=re.sub(r'\btcg\.'+table+r'\b', 'live_r2_'+table, query)
        return query.replace('\nwith ', '\nwith '+',\n'.join(ctes)+',\n',1),params


def manifest_digest(manifest):
    return hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def assemble(manifest, parts):
    rows={name:[] for name in RELATIONS}
    identities={name:set() for name in RELATIONS}
    for part, raw in zip(manifest['parts'],parts,strict=True):
        table=part['relation']
        for row in parse_part(raw,table,part['sha256'],part['raw_bytes'],part['rows']):
            key=tuple(row[field] for field in KEYS[table])
            if key in identities[table]:
                raise ObjectStorageError('Duplicate catalogue identity across R2 parts')
            identities[table].add(key)
            rows[table].append(row)
    return LiveCatalogue(manifest['generation'],manifest_digest(manifest),rows,
                         SharedReferenceIndex.build(rows))


_current = None
_loading = None
_nav_cache = {}
_browse_cache = {}


def indexed_browse_enabled():
    return os.getenv('TCG_R2_LIVE_CATALOGUE_INDEXED_BROWSE_ENABLED','false').lower() in ('true','1')

def extended_browse_enabled():
    # Separate opt-in: text/owned/sealed shortlists are not default navigation.
    return os.getenv('TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED','false').lower() in ('true','1')


def browse_for(snapshot):
    key=(snapshot.generation,datetime.now(timezone.utc).date())
    if key not in _browse_cache:
        _browse_cache.clear()
        _browse_cache[key]=build_browse_index(snapshot.rows,today=key[1])
    return _browse_cache[key]



def navigation_enabled():
    return os.getenv('TCG_R2_LIVE_CATALOGUE_NAVIGATION_ENABLED', 'false').lower() in ('true','1')


def navigation_for(snapshot):
    """Build one immutable Railway navigation index per R2 generation/UTC date.

    The clock-dependent release filter must refresh at midnight without
    requiring an R2 rewrite or restarting Railway.
    """
    key=(snapshot.generation,datetime.now(timezone.utc).date())
    if key not in _nav_cache:
        _nav_cache.clear()
        _nav_cache[key]=build_navigation(snapshot.rows,today=key[1])
    return _nav_cache[key]


async def eligible_navigation(connection,snapshot):
    """Never use precomputed canonical aliases when dynamic verified mappings exist."""
    if snapshot is None or not navigation_enabled():
        return None
    try:
        verified=await connection.fetchval("""select exists(
            select 1 from tcg.provider_catalogue_mappings
            where match_status='VERIFIED'
              and provider_entity_type='CARD_PRINTING'
              and provider_variant_key='')""")
        return None if verified else navigation_for(snapshot)
    except Exception as exc:
        log.warning('CATALOGUE_R2_NAVIGATION_FALLBACK type=%s',type(exc).__name__)
        return None



async def download(manifest, storage):
    """At most four private storage reads at once, with existing bounded IO."""
    from .catalogue_r2_cache import _read_with_budget
    semaphore=asyncio.Semaphore(4)
    async def part_read(part):
        async with semaphore:
            return await _read_with_budget(storage,part['sha256'],wait_for_capacity=True)
    parts=await asyncio.gather(*(part_read(p) for p in manifest['parts']))
    return assemble(manifest,parts)


async def _load(manifest,storage):
    global _current
    try:
        loaded=await download(manifest,storage)
        # Building 75k shared identities is pure CPU work. Warm the immutable
        # browse index off the request path, not while an owner-scoped SQL
        # transaction is idle and subject to Postgres' 10s idle timeout.
        today=datetime.now(timezone.utc).date()
        warm=await asyncio.to_thread(build_browse_index,loaded.rows,today=today)
        if _current is None or loaded.generation>=_current.generation:
            _current=loaded
            _browse_cache.clear()
            _browse_cache[(loaded.generation,today)]=warm
        log.warning('CATALOGUE_R2_LIVE_LOADED generation=%s counts=%s',loaded.generation,manifest['counts'])
    except Exception as exc:
        log.warning('CATALOGUE_R2_LIVE_LOAD_FAILED type=%s',type(exc).__name__)


# Lists that can contain seller-entered identities under review (Sports,
# Figures) or books validated by live rules are never shown from an older
# publication: a withdrawn identity must disappear at once, not at republish.
LAST_PUBLISHED_EXCLUDED_SYSTEMS = frozenset((
    'SPORTS_CARDS','FIGURES','COMICS','MANGA','MARVEL_COMICS','DC_COMICS','OTHER_COMICS'))

# The products this owner holds stock in, minus those R2 excludes by design
# (the same guard as chunk_sql). Read under the caller's own RLS context.
OWNER_LISTED_PRODUCTS_SQL = """select i.catalogue_id::text as catalogue_id
  from tcg.inventory_items i
  where i.owner_id=$1 and i.catalogue_id is not null
    and i.status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
    and not exists(select 1 from tcg.catalogue_product_profiles private_profile
      where private_profile.catalogue_id=i.catalogue_id
        and private_profile.system_code in ('SPORTS_CARDS','FIGURES')
        and private_profile.identity_status is distinct from 'VERIFIED')
  group by i.catalogue_id"""

_behind = None            # (published generation, monotonic time first seen behind)
_listed_products = None   # ((generation, manifest digest), product ids in that set)
_last_published_logged = {}   # event -> monotonic time of its last log line


def last_published_seconds():
    """How long browse pages may keep the last published list. 0 turns it off."""
    try:
        value=int(os.getenv('TCG_R2_LIVE_CATALOGUE_LAST_PUBLISHED_SECONDS','7200'))
    except ValueError:
        return 0
    return value if 0<=value<=86400 else 0


def last_published_scope(owner_id, systems, *, category='', keys=None):
    """The owner a browse page may show the last published list to, else None.

    Only a page scoped to trading-card games qualifies. Unscoped pages, saved
    key selections and every excluded system keep the strict behaviour.
    """
    if (owner_id is None or not systems or keys is not None
            or category not in ('','TCG')
            or LAST_PUBLISHED_EXCLUDED_SYSTEMS.intersection(systems)):
        return None
    return owner_id


def _behind_seconds(published_generation):
    """Seconds since this process first saw this publication fall behind."""
    global _behind
    now=time.monotonic()
    if _behind is None or _behind[0]!=published_generation:
        _behind=(published_generation,now)
    return now-_behind[1]


async def _owner_fully_listed(connection, owner_id, snapshot):
    """True when every product the owner holds stock in is in this snapshot.

    Ownership counts stay live SQL either way. This guards the one thing an
    older list cannot show: a product created after it was published, so an
    owner who has just added one keeps the current-SQL page until republish.
    """
    global _listed_products
    identity=(snapshot.generation,snapshot.manifest_digest)
    if _listed_products is None or _listed_products[0]!=identity:
        _listed_products=(identity,frozenset(
            row['id'] for row in snapshot.rows['catalogue_products']))
    async with connection.transaction():
        owned=await connection.fetch(OWNER_LISTED_PRODUCTS_SQL,owner_id)
    return all(row['catalogue_id'] in _listed_products[1] for row in owned)


def _log_last_published(event, state, waited):
    """At most one line a minute per event; generations only, never an owner or query."""
    now=time.monotonic()
    if now-_last_published_logged.get(event,float('-inf'))>=60:
        _last_published_logged[event]=now
        log.warning('CATALOGUE_R2_LIVE_LAST_PUBLISHED_%s published_generation=%s '
                    'generations_behind=%s behind_seconds=%s',event,
                    state['published_generation'],
                    state['generation']-state['published_generation'],int(waited))


async def read(connection, *, last_published_owner=None):
    """One small version read, no source scan; a cold worker falls back while loading.

    By default a changed source returns None and the caller uses current SQL.
    Recognition and the reference library rely on that.

    A browse page passes ``last_published_owner`` (from
    ``last_published_scope``). While the source has changed and the new set is not yet
    published, that page gets the last published set when all of these hold:
    the publication has been behind for less than ``last_published_seconds``,
    the set is the verified one recorded in the publication row, and every
    product the owner holds stock in is in it. Prices, ownership counts, media
    and history are live SQL overlays in both cases. Any doubt returns None.
    """
    global _loading,_behind
    if not enabled('DELIVERY'):
        return None
    try:
        async with connection.transaction():
            state=await connection.fetchrow(STATE_SQL)
        if not state:
            return None
        published=state['published_generation']
        behind=state['generation']!=published
        waited=0.0
        if not behind:
            _behind=None
        else:
            waited=_behind_seconds(published)
            if last_published_owner is None or published is None:
                return None
            allowed=last_published_seconds()
            if waited>=allowed:
                if allowed:
                    _log_last_published('EXPIRED',state,waited)
                return None
        manifest=validate_manifest(state['manifest'],published)
        if (_current is not None and _current.generation==published
                and _current.manifest_digest==manifest_digest(manifest)):
            if not behind:
                return _current
            if not await _owner_fully_listed(connection,last_published_owner,_current):
                return None
            _log_last_published('SERVED',state,waited)
            return _current
        if _loading is None or _loading.done():
            storage=configured_object_storage()
            if storage is not None:
                _loading=asyncio.create_task(_load(manifest,storage))
        return None
    except Exception as exc:
        log.warning('CATALOGUE_R2_LIVE_FALLBACK type=%s',type(exc).__name__)
        return None


async def prewarm(pool, maintenance_actor_user_id: str | None) -> bool:
    """Start verified owner-free R2 catalogue loading before the first visitor.

    The short publication lookup runs under the existing maintenance actor's
    normal RLS context. The potentially expensive R2 download/index build is
    already launched by read() off the customer transaction. This is best
    effort: cold readers still retain the normal live SQL fallback.
    """
    if not enabled('DELIVERY') or not maintenance_actor_user_id:
        return False
    try:
        async with user_connection(
            pool, maintenance_actor_user_id, 'catalogue-startup-prewarm',
            readonly_snapshot=True,
        ) as connection:
            await read(connection)
        log.info('CATALOGUE_R2_STARTUP_PREWARM_REQUESTED')
        return True
    except Exception as exc:
        # A cache warm-up must never turn an otherwise healthy API into a
        # startup failure. Requests retain live SQL and RLS enforcement.
        log.warning('CATALOGUE_R2_STARTUP_PREWARM_FALLBACK type=%s', type(exc).__name__)
        return False


async def fetch(connection, query, params, snapshot, *, shared_keys=(), bounded=None, exact_keys=False, **scope):
    """``bounded`` is an equivalent (query, params) whose name search is applied
    inside the reference CTE (plan 17 WP-A). It replaces every whole-catalogue
    fallback below; the indexed R2 shortcuts are still tried first.

    With comic_scope switched on, comics outside Marvel and DC are left out here for every
    route (current SQL, snapshot SQL and the indexed shortcuts), except in a request by exact
    keys (``exact_keys``: saved items, direct links). Off: every query is sent as built."""
    from . import comic_scope
    from .catalogue_browser import REFERENCE_VALUES_CTE
    hide_comics=comic_scope.enabled() and not exact_keys
    # The shortcuts below recognise ``query`` by its text; the database is sent ``live_query``.
    live_query=comic_scope.scoped_query(query) if hide_comics else query
    if hide_comics and bounded is not None:
        bounded=(comic_scope.scoped_query(bounded[0]),bounded[1])
    # Japanese-language figures over mixed guides (japanese_language_prices.py): off = unchanged text.
    from .japanese_language_display import scoped_query as japanese_scoped
    live_query=japanese_scoped(live_query)
    if bounded is not None:
        bounded=(japanese_scoped(bounded[0]),bounded[1])
    if REFERENCE_VALUES_CTE in query:
        # A filtered value sort must rank *all* matching printings using live
        # prices, but need not rebuild unrelated games' source rows in SQL.
        if snapshot is not None and extended_browse_enabled():
            try:
                if not await connection.fetchval("""select exists(
                  select 1 from tcg.provider_catalogue_mappings
                  where match_status='VERIFIED'
                    and provider_entity_type='CARD_PRINTING'
                    and provider_variant_key='')"""):
                    from . import catalogue_r2_market
                    market=await catalogue_r2_market.read(connection)
                    if market is not None:
                        selected=browse_for(snapshot)
                        if hide_comics:
                            selected=comic_scope.scoped_browse_index(
                                selected,await comic_scope.held_comics(connection,params[0]))
                        sql,args=indexed_value_sql(query,params,selected,
                            filter_system=True,market=market,shared_keys=shared_keys)
                        async with connection.transaction():
                            rows=await connection.fetch(japanese_scoped(sql),*args)
                        log.info('CATALOGUE_R2_VALUE_SHORTLIST_HIT rows=%s generation=%s',
                                 len(rows),market.generation)
                        return rows
            except (asyncpg.InterfaceError,asyncpg.PostgresConnectionError,TimeoutError,OSError):
                raise
            except Exception as exc:
                log.warning('CATALOGUE_R2_FILTERED_VALUE_FALLBACK type=%s',type(exc).__name__)
        rows=await (connection.fetch(bounded[0],*bounded[1]) if bounded is not None
                    else connection.fetch(live_query,*params))
        log.info('CATALOGUE_DYNAMIC_VALUE_DATABASE rows=%s',len(rows))
        return rows
    if snapshot is not None and navigation_enabled():
        try:
            from .catalogue_browser import GAMES_SQL, SETS_SQL
            if query in (GAMES_SQL, SETS_SQL):
                nav=await eligible_navigation(connection,snapshot)
                if nav is not None:
                    if hide_comics:
                        nav=comic_scope.scoped_navigation(
                            nav,await comic_scope.held_comics(connection,params[0]))
                    if query==GAMES_SQL:
                        return nav.games()
                    if isinstance(params[3],str) and params[3].isascii():
                        owner=await owned_navigation(connection,params[0])
                        return nav.sets(systems=params[1],language=params[2],
                            search=params[3],limit=params[4],offset=params[5],
                            owner=owner)
        except Exception as exc:
            log.warning('CATALOGUE_R2_NAVIGATION_QUERY_FALLBACK type=%s',type(exc).__name__)
    if snapshot is not None and (indexed_browse_enabled() or extended_browse_enabled()):
        try:
            # Any verified provider-to-canonical links can change the browsing
            # population without changing the R2 snapshot. Refuse the shortcut.
            if not await connection.fetchval("""select exists(
              select 1 from tcg.provider_catalogue_mappings
              where match_status='VERIFIED'
                and provider_entity_type='CARD_PRINTING'
                and provider_variant_key='')"""):
                selected=browse_for(snapshot)
                if hide_comics:
                    selected=comic_scope.scoped_browse_index(
                        selected,await comic_scope.held_comics(connection,params[0]))
                from . import catalogue_r2_market
                market=await catalogue_r2_market.read(connection)
                if extended_browse_enabled():
                    owner_nav=(await owned_navigation(connection,params[0])
                        if "where coalesce(o.quantity,0)>0 order by" in query else None)
                    indexed_query,indexed_args,mode=indexed_catalogue_query(
                        query,params,selected,owned=owner_nav,market=market)
                else:
                    indexed_query,indexed_args=indexed_browse_sql(
                        query,params,selected,market=market)
                    mode='NEWEST'
                async with connection.transaction():
                    rows=await connection.fetch(japanese_scoped(indexed_query),*indexed_args)
                log.info('CATALOGUE_R2_INDEXED_BROWSE_HIT mode=%s rows=%s',
                         mode,len(rows))
                if market is not None:
                    log.info('CATALOGUE_R2_MARKET_HIT generation=%s rows=%s',market.generation,len(rows))
                return rows
        except Exception as exc:
            if isinstance(exc,(asyncpg.InterfaceError,asyncpg.PostgresConnectionError,TimeoutError,OSError)):
                raise
            log.warning('CATALOGUE_R2_INDEXED_BROWSE_FALLBACK type=%s',
                        type(exc).__name__)
    if bounded is not None:
        rows=await connection.fetch(bounded[0],*bounded[1])
        log.info('CATALOGUE_BOUNDED_TEXT_SEARCH rows=%s',len(rows))
        return rows
    if snapshot is not None:
        try:
            rows=await fetch_snapshot(connection,live_query,params,snapshot,**scope)
            log.info('CATALOGUE_R2_LIVE_HIT generation=%s rows=%s',snapshot.generation,len(rows))
            return rows
        except Exception as exc:
            if isinstance(exc,(asyncpg.InterfaceError,asyncpg.PostgresConnectionError,TimeoutError,OSError)):
                raise
            log.warning('CATALOGUE_R2_LIVE_QUERY_FALLBACK type=%s',type(exc).__name__)
    return await fetch_current(connection,live_query,params)


def live_plan_guard_enabled():
    """TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED (default off)."""
    return os.getenv('TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED','false').lower() in ('true','1')


async def fetch_current(connection, query, params):
    """A whole-catalogue page or directory read from current SQL, with hash joins when guarded.

    Measured on production, 19 Dec 2026 (read only): the games directory took 6.2 s because
    PostgreSQL joined the 380 verified links to the 72,000 reference cards with a nested loop
    (2.9 million rows compared) and a merge join on the game alone (6.1 million). With the three
    settings fetch_snapshot already uses, the same statement took 0.8 s and returned the same
    rows (equal checksum). Settings cannot change a result, only the plan.

    Never applied to a search bounded inside the reference CTE (a collector number or a name):
    those are index lookups, already fast, and hash joins would scan every card. The settings
    are local to this statement's savepoint and restored either way, as in fetch_snapshot.
    """
    from .catalogue_browser import REFERENCE_VALUES_CTE
    if (not live_plan_guard_enabled() or REFERENCE_VALUES_CTE in query
            or COLLECTOR_NUMBER_FILTER in query or TEXT_REFERENCE_FILTER in query):
        return await connection.fetch(query,*params)
    async with connection.transaction():
        previous=await connection.fetchrow("select current_setting('enable_nestloop') as nestloop,current_setting('enable_mergejoin') as mergejoin,current_setting('jit') as jit")
        await connection.execute('set local enable_nestloop=off; set local enable_mergejoin=off; set local jit=off')
        rows=await connection.fetch(query,*params)
        await connection.execute("select set_config('enable_nestloop',$1,true),set_config('enable_mergejoin',$2,true),set_config('jit',$3,true)",
                                 previous['nestloop'],previous['mergejoin'],previous['jit'])
        return rows


# catalogue_browser.product_query adds this to the reference CTE for a complete
# printed collector number ("OP15-024", "BT21-079").
COLLECTOR_NUMBER_FILTER = " and (r.number_key="
# Name searches bound their reference cards inside the CTE too (plan 17 WP-A).
TEXT_REFERENCE_FILTER = " and (/*bounded-text*/ "


async def fetch_snapshot(connection, query, params, snapshot, **scope):
    """Bound JSON joins without leaking planner settings to other SQL.

    Shared inputs have no persistent statistics or indexes. PostgreSQL selected
    quadratic nested loops and spilling merge joins at production size. Hash
    joins preserve the SQL decisions; JIT is disabled for this statement because
    unavoidable lateral loops otherwise inherit the disabled-loop cost penalty.
    A savepoint restores settings on failure, and success restores them explicitly.
    """
    async with connection.transaction():
        from .catalogue_browser import REFERENCE_VALUES_CTE
        if (REFERENCE_VALUES_CTE in query or COLLECTOR_NUMBER_FILTER in query
                or TEXT_REFERENCE_FILTER in query):
            # Complete value ranking remains the live SQL authority. Sending
            # all 70k identities as one parameter message stalls the production
            # connection; ordinary bounded pages still use R2 inputs/prices.
            # A collector-number search is already bounded to an index lookup
            # in the live SQL; the snapshot would replace that with all 70k
            # cards (33 s and a timeout for "OP15-024" on 28 Nov 2026).
            # A name search is bounded the same way: on 29 Nov 2026 half-typed
            # numbers took this path, timed out five times in 30 s and the
            # production database restarted (plan 17).
            return await connection.fetch(query,*params)
        previous=await connection.fetchrow("select current_setting('enable_nestloop') as nestloop,current_setting('enable_mergejoin') as mergejoin,current_setting('jit') as jit")
        await connection.execute('set local enable_nestloop=off; set local enable_mergejoin=off; set local jit=off')
        sql,args=snapshot.sql(query,params,**scope)
        rows=await connection.fetch(sql,*args)
        await connection.execute("select set_config('enable_nestloop',$1,true),set_config('enable_mergejoin',$2,true),set_config('jit',$3,true)",
                                 previous['nestloop'],previous['mergejoin'],previous['jit'])
        return rows


PARITY_CASE_SECONDS_DEFAULT = 60


def parity_case_seconds():
    """Time each read-only database baseline may take before publication refuses.

    On 1 Dec 2026 the legacy baselines took 12-26 s (browse, owned) and the
    whole-catalogue value sort passed 30 s, the old fixed limit, so every
    hourly publication stopped there. The budget is bounded: a baseline that
    needs longer fails closed (PARITY_TIMEOUT) instead of loading the database.
    """
    try:
        value=int(os.getenv('TCG_R2_LIVE_PARITY_CASE_SECONDS',str(PARITY_CASE_SECONDS_DEFAULT)))
    except ValueError:
        return PARITY_CASE_SECONDS_DEFAULT
    return value if 10<=value<=120 else PARITY_CASE_SECONDS_DEFAULT


def value_parity_query(query, args, browse_index, *, market, verified):
    """The R2 query a value-sorted page would use with this snapshot, else None.

    Mirrors ``fetch``: the shortlist is used only with extended browse on, no
    verified canonical links and a current market generation, and only for a
    page shape ``indexed_value_sql`` accepts. Otherwise production answers that
    page from the live database alone and the snapshot plays no part, so there
    is nothing of the snapshot to compare (re-running the same database query
    compared PostgreSQL with itself).
    """
    if not extended_browse_enabled() or verified or market is None:
        return None
    try:
        return indexed_value_sql(query,args,browse_index,filter_system=True,market=market)
    except ValueError:
        return None


async def verify(pool, actor, snapshot):
    """Read-only live query parity; no account rows leave this function."""
    from .catalogue_browser import GAMES_SQL, SETS_SQL, SOURCE_CTE, product_query
    results=[]
    async with user_connection(pool,actor,str(uuid4()),readonly_snapshot=True) as connection:
        access=await require_platform_admin(connection)
        state=await connection.fetchrow(STATE_SQL)
        if state['generation']!=snapshot.generation:
            return {'status':'SOURCE_CHANGED','equal':None}
        owner=access['owner_id']
        verified=[dict(row) for row in await connection.fetch("""
          select catalogue_id::text as catalogue_id,source_provider,
            system_code,provider_language,provider_id,provider_entity_type,
            provider_variant_key,match_status
          from tcg.provider_catalogue_mappings
          where provider_entity_type='CARD_PRINTING'
            and provider_variant_key='' and match_status='VERIFIED'""")]
        navigation=build_navigation(snapshot.rows,
            today=datetime.now(timezone.utc).date(),verified_mappings=verified)
        browse_index=build_browse_index(snapshot.rows,
            today=datetime.now(timezone.utc).date(),verified_mappings=verified)
        from . import catalogue_r2_market
        market=await catalogue_r2_market.read(connection)
        # Compare the entire identity population, not only visible samples.
        # The value sort deliberately retains its existing live database path.
        source_keys=await connection.fetch(SOURCE_CTE+' select key from entries',owner)
        expected_keys=sorted(row['key'] for row in source_keys)
        actual_keys=sorted(row['key'] for row in browse_index.entries)
        if expected_keys!=actual_keys:
            return {'status':'MISMATCH','equal':False,'reason':'IDENTITY_POPULATION',
                    'database_entries':len(expected_keys),'r2_entries':len(actual_keys)}
        log.warning('CATALOGUE_R2_LIVE_IDENTITY_PARITY entries=%s equal=true',len(actual_keys))
        owner_nav=await owned_navigation(connection,owner)
        cases=[('games',GAMES_SQL,[owner]),
            ('sets',SETS_SQL,[owner,['POKEMON_TCG'],'','',10,0])]
        for name,options in (('browse',{}),('search',dict(q='Pikachu')),
                ('books',dict(product_type='COMIC')),('sealed',dict(product_type='SEALED')),
                ('owned',dict(owned='owned')),('value',dict(sort='value_desc'))):
            query,args=product_query(owner_id=owner,limit=9,**options)
            cases.append((name,query,args))
        budget=parity_case_seconds()
        for name,query,args in cases:
            value_query=None
            if name=='value':
                value_query=value_parity_query(query,args,browse_index,
                                               market=market,verified=verified)
                if value_query is None:
                    # The live database serves this page whatever is published.
                    results.append(dict(case=name,compared=False,equal=None,
                        delivery='POSTGRES_DYNAMIC_VALUE',reason='R2_NOT_USED_FOR_THIS_PAGE'))
                    log.warning('CATALOGUE_R2_LIVE_PARITY %s',json.dumps(results[-1],sort_keys=True))
                    continue
            log.warning('CATALOGUE_R2_LIVE_PARITY_START case=%s',name)
            started=time.perf_counter()
            try:
                # The legacy full-table baseline itself can exceed the request
                # deadline. Only this read-only offline comparison gets the
                # parity budget; live application request limits are unchanged.
                async with connection.transaction():
                    previous_timeout=await connection.fetchval("select current_setting('statement_timeout')")
                    await connection.execute(f"set local statement_timeout='{budget}s'")
                    original=[dict(row) for row in await connection.fetch(query,*args,timeout=budget)]
                    await connection.execute("select set_config('statement_timeout',$1,true)",previous_timeout)
                db_ms=round((time.perf_counter()-started)*1000,2)
                log.warning('CATALOGUE_R2_LIVE_PARITY_DATABASE case=%s rows=%s elapsed_ms=%s',name,len(original),db_ms)
                started=time.perf_counter()
                if name=='games':
                    cached=navigation.games()
                elif name=='sets':
                    cached=navigation.sets(systems=['POKEMON_TCG'],limit=10,
                                           owner=owner_nav)
                elif name in ('browse','search','books','sealed','owned'):
                    indexed_query,indexed_args,mode=indexed_catalogue_query(
                        query,args,browse_index,owned=owner_nav,market=market)
                    cached=[dict(row) for row in await connection.fetch(
                        indexed_query,*indexed_args)]
                else:
                    async with connection.transaction():
                        cached=[dict(row) for row in await connection.fetch(
                            value_query[0],*value_query[1])]
            except (TimeoutError,asyncpg.QueryCanceledError) as exc:
                # Not a mismatch and not proof of a match: refuse to publish,
                # name the case, and let the loop retry later (fail closed).
                elapsed=round(time.perf_counter()-started,1)
                log.warning('CATALOGUE_R2_LIVE_PARITY_TIMEOUT case=%s budget_seconds=%s '
                            'elapsed_seconds=%s type=%s',name,budget,elapsed,type(exc).__name__)
                return {'status':'PARITY_TIMEOUT','equal':None,'case':name,
                        'budget_seconds':budget,'cases':results}
            r2_ms=round((time.perf_counter()-started)*1000,2)
            results.append(dict(case=name,rows=len(original),equal=original==cached,
                                database_ms=db_ms,r2_ms=r2_ms,computed_ms=r2_ms,delivery='R2'))
            if market is not None and name in ('browse','search','books','sealed','owned','value'):
                results[-1]['r2_market_generation']=market.generation
            log.warning('CATALOGUE_R2_LIVE_PARITY %s',json.dumps(results[-1],sort_keys=True))
            if original!=cached:
                if name=='games':
                    log.warning('CATALOGUE_R2_LIVE_PUBLIC_GAME_DIFF %s',
                                json.dumps(public_game_parity_diff(original,cached),
                                           sort_keys=True))
                elif name=='sets':
                    log.warning('CATALOGUE_R2_LIVE_PUBLIC_SET_DIFF %s',
                                json.dumps(public_set_parity_diff(original,cached),
                                           sort_keys=True))
                return {'status':'MISMATCH','equal':False,'cases':results}
    return {'status':'MATCH','equal':True,'identity_entries':len(actual_keys),'cases':results}


async def publish(pool, actor, *, storage=None):
    """Existing worker owns publication; CAS prevents a stale build becoming live."""
    global _current
    if not isinstance(actor,UUID):
        raise ValueError('Publication requires an existing administrator')
    storage=storage if storage is not None else configured_object_storage()
    if storage is None:
        raise ObjectStorageError('Private R2 storage is not configured')
    # Avoid duplicate publishers across overlapping Railway releases.
    async with lock_session(pool) as lock:
        if not await lock.fetchval('select pg_try_advisory_lock($1)',LOCK_ID):
            return {'status':'LOCKED'}
        try:
            raw_parts=[]
            async with user_connection(pool,actor,str(uuid4()),readonly_snapshot=True) as connection:
                await require_platform_admin(connection)
                state=await connection.fetchrow(STATE_SQL)
                if state is None:
                    raise ObjectStorageError('Publication migration is not installed')
                if state['generation']==state['published_generation'] and (state['manifest'] or {}).get('schema') == SCHEMA:
                    manifest=validate_manifest(state['manifest'],state['generation'])
                    # Already committed, verified and immutable. The separate
                    # startup prewarm/read path loads it asynchronously. Do not
                    # issue a second 161-part download from the publisher while
                    # the prewarm and market reader compete for read capacity.
                    return {'status':'CURRENT','generation':state['generation'],'counts':manifest['counts']}
                else:
                    manifest={'schema':SCHEMA,'generation':state['generation'],'counts':dict.fromkeys(RELATIONS,0),
                              'parts':[],'raw_bytes':0}
                    for table in RELATIONS:
                        offset=0
                        while True:
                            raw=(await connection.fetchval(chunk_sql(table),CHUNK_ROWS,offset)).encode()
                            count=len(json.loads(raw))
                            if not count:
                                break
                            digest=hashlib.sha256(raw).hexdigest()
                            parse_part(raw,table,digest,len(raw),count)
                            manifest['parts'].append(dict(relation=table,sha256=digest,raw_bytes=len(raw),rows=count))
                            manifest['counts'][table]+=count
                            manifest['raw_bytes']+=len(raw)
                            if manifest['raw_bytes']>MAX_BYTES or len(manifest['parts'])>MAX_PARTS:
                                raise ObjectStorageError('Whole catalogue exceeds publication bounds')
                            raw_parts.append(raw)
                            offset+=count
                            if count<CHUNK_ROWS:
                                break
            validate_manifest(manifest,state['generation'])
            log.warning('CATALOGUE_R2_LIVE_EXTRACTED generation=%s counts=%s parts=%s raw_bytes=%s',
                        state['generation'],manifest['counts'],len(manifest['parts']),manifest['raw_bytes'])
            if not raw_parts:
                _current=await download(manifest,storage)
                return {'status':'LOADED','generation':_current.generation,'counts':manifest['counts']}
            # Persist and independently read back every immutable part before CAS.
            for part,raw in zip(manifest['parts'],raw_parts,strict=True):
                receipt=await asyncio.to_thread(storage.put_verified_reference_snapshot,raw)
                if (receipt.get('verified') is not True or receipt.get('sha256')!=part['sha256']
                        or receipt.get('key')!=f"{storage.config.prefix}/catalogue-reference-inputs/{part['sha256']}.json.gz"):
                    raise ObjectStorageError('Storage receipt did not verify the catalogue part')
            candidate=await download(manifest,storage)
            log.warning('CATALOGUE_R2_LIVE_READBACK generation=%s verified_parts=%s',
                        candidate.generation,len(raw_parts))
            parity=await verify(pool,actor,candidate)
            if parity['status']!='MATCH':
                return {'status':parity['status'],'generation':manifest['generation'],'query_parity':parity}
            async with user_connection(pool,actor,str(uuid4())) as connection:
                await require_platform_admin(connection)
                committed=await connection.fetchval('''update tcg_private.live_catalogue_r2_publication
                  set published_generation=$1,manifest=$2::jsonb,published_at=now()
                  where singleton and generation=$1 returning published_generation''',manifest['generation'],json.dumps(manifest))
            if committed is None:
                return {'status':'SOURCE_CHANGED','generation':manifest['generation'],'verified_parts':len(raw_parts)}
            _current=candidate
            return {'status':'PUBLISHED','generation':committed,'counts':manifest['counts'],
                    'verified_parts':len(raw_parts),'raw_bytes':manifest['raw_bytes'],
                    'query_parity':parity,'catalogue_rows_deleted':0}
        finally:
            await lock.execute('select pg_advisory_unlock($1)',LOCK_ID)
