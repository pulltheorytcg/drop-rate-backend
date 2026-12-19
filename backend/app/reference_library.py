"""Independent, source-attributed card/set library; never physical inventory."""
from __future__ import annotations

import json
import logging
import re
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
import asyncpg

from . import english_display
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .recognition_games import SYSTEM_BY_GAME, SOURCE_COVERAGE, collector_key, set_number_prefix
from . import catalogue_r2_live, reference_library_r2
from .reference_applicability import digital_reference_sql
from .html_text import decode_entities

router = APIRouter(prefix="/api/v1/reference-library", tags=["reference-library"])
log = logging.getLogger(__name__)

COVERAGE_SQL = """select s.system_code,s.provider,s.language,
  count(distinct s.set_id)::int as sets,count(c.provider_id)::int as cards,
  max(s.refreshed_at) as refreshed_at,
  count(c.provider_id) filter(where s.release_date>current_date)::int as upcoming_cards
  from tcg.reference_sets s left join tcg.reference_cards c
  using(provider,system_code,language,set_id)
  group by s.system_code,s.provider,s.language
  order by s.system_code,s.provider,s.language"""

SETS_SQL = """select s.*, (select count(*) from tcg.reference_cards c where
  c.provider=s.provider and c.system_code=s.system_code and c.language=s.language
  and c.set_id=s.set_id) as indexed_cards,
  case when release_date>current_date then 'UPCOMING'
    when release_date is null then 'UNKNOWN' else 'RELEASED' end as release_status
  from tcg.reference_sets s where system_code=$1
    and ($2='' or name ilike '%' || $2 || '%' or set_id ilike '%' || $2 || '%')
  order by release_date desc nulls last,name,provider,language,set_id limit $3 offset $4"""

SETS_R2_SQL = """select s.*,
  case when release_date>current_date then 'UPCOMING'
    when release_date is null then 'UNKNOWN' else 'RELEASED' end as release_status
  from tcg.reference_sets s where system_code=$1
    and ($2='' or name ilike '%' || $2 || '%' or set_id ilike '%' || $2 || '%')
  order by release_date desc nulls last,name,provider,language,set_id limit $3 offset $4"""


async def _r2_reference_snapshot(connection):
    return await catalogue_r2_live.read(connection) if reference_library_r2.enabled() else None


async def _r2_still_current(connection, snapshot):
    return await catalogue_r2_live.read(connection) is snapshot


def _r2_fallback(exc):
    if isinstance(exc, (asyncpg.InterfaceError, asyncpg.PostgresConnectionError, TimeoutError, OSError)):
        raise exc
    log.warning("REFERENCE_LIBRARY_R2_READ_FALLBACK type=%s", type(exc).__name__)

SYNC_SOURCE_BY_SYSTEM = {
    'POKEMON_TCG':'tcgdex','ONE_PIECE_CARD_GAME':'punk',
    'DRAGON_BALL_SUPER_MASTERS':'dragon_ball_masters',
    'DRAGON_BALL_SUPER_FUSION_WORLD':'dragon_ball_fusion',
    'NARUTO_KAYOU':'naruto_kayou','NARUTO_BANDAI_LEGACY':'naruto_bandai',
}


def number_key(value):
    # Preserve identifier components, fraction boundaries and printing symbols.
    return collector_key(value)


def _reference_image_url(value):
    # Sparse provider feeds can spell an absent image as null, "" or whitespace.
    # Normalize them before the exact-identity upsert so blank strings cannot
    # erase a verified repair or its provenance on the next scheduled refresh.
    return (value.strip() or None) if isinstance(value, str) else value


# These two M1S reviews bind image bytes to individually read printed identities.
# A provider manifest can later expose the known misnumbered nominal URL. Keep
# intact reviewed proof until an explicit new review, only for unchanged identity.
_PINNED_M1S_ARTWORK_SQL = """
    tcg.reference_cards.provider='TCGdex'
    and tcg.reference_cards.system_code='POKEMON_TCG'
    and tcg.reference_cards.language='Japanese' and tcg.reference_cards.set_id='M1S'
    and ((tcg.reference_cards.evidence->'image_reference'->>'verification'='TCGDEX_REVIEWED_IMAGE_BYTES_V1'
          and tcg.reference_cards.evidence->'image_reference'->>'review_manifest_sha256'=
            'b9b4155be39e71acc6c9985060f501906a463161f3ec35b0c45b3cfd4d8b8a1d')
      or (tcg.reference_cards.evidence->'image_reference'->>'verification'='TCGDEX_REVIEWED_ASSET_OVERRIDE_V1'
          and tcg.reference_cards.evidence->'image_reference'->>'review_manifest_sha256'=
            '040d59d5c8b992cc8ea5e4fbd85b3e16f5a328151f236c4e33be45184398b99d'))
    and tcg.reference_cards.evidence->'image_reference'->>'image_url'=tcg.reference_cards.image_url
    and tcg.reference_cards.evidence->'image_reference'->>'source_url'=tcg.reference_cards.source_url
    and tcg.reference_cards.evidence->'image_reference'->>'scope'='REFERENCE_ONLY_NOT_APPROVED_MEDIA'
    and tcg.reference_cards.evidence->'image_reference'->>'content_sha256' ~ '^[0-9a-f]{64}$'
"""


async def save_reference_set(connection, record, cards):
    """Atomic upsert of one provider set. No deletes or canonical writes."""
    # Backstop for every feed: names are plain text, never HTML (3 Dec 2026,
    # fix 5: "Kid &amp; Killer", "Babidi&#039;s Spaceship"). Feeds decode
    # first so receipts built from their names (Fusion rarity) still match.
    record = dict(record, name=decode_entities(record['name']))
    cards = [dict(card, name=decode_entities(card['name'])) for card in cards]
    async with connection.transaction():
        await connection.execute("""
            insert into tcg.reference_sets(provider,system_code,language,set_id,name,
                release_date,declared_card_count,source_url)
            values($1,$2,$3,$4,$5,$6::text::date,$7,$8)
            on conflict(provider,system_code,language,set_id) do update set
                name=excluded.name,
                -- Feeds without dates (Punk, Bandai Masters/Fusion, Naruto) must
                -- not erase a date already known from another refresh.
                release_date=coalesce(excluded.release_date,tcg.reference_sets.release_date),
                declared_card_count=excluded.declared_card_count,
                source_url=excluded.source_url,refreshed_at=clock_timestamp()
        """, record['provider'],record['system_code'],record['language'],record['set_id'],
            record['name'],record.get('release_date'),record.get('declared_card_count'),record['source_url'])
        # A provider can repeat the same record on overlapping pages.
        unique = {str(card['provider_id']): card for card in cards}
        await connection.executemany(f"""
            insert into tcg.reference_cards(provider,system_code,language,provider_id,
                set_id,name,card_number,number_key,finish,rarity,image_url,source_url,evidence)
            values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb)
            on conflict(provider,system_code,language,provider_id) do update set
                set_id=excluded.set_id,name=excluded.name,card_number=excluded.card_number,
                number_key=excluded.number_key,finish=excluded.finish,
                -- TCGdex set lists carry no rarity; the per-card price refresh
                -- fills it. Keep it while the card's identity is unchanged.
                rarity=case when excluded.rarity is null and tcg.reference_cards.set_id=excluded.set_id
                  and tcg.reference_cards.name=excluded.name
                  and tcg.reference_cards.card_number=excluded.card_number
                  then tcg.reference_cards.rarity else excluded.rarity end,
                image_url=case when tcg.reference_cards.set_id=excluded.set_id and tcg.reference_cards.name=excluded.name
                  and tcg.reference_cards.card_number=excluded.card_number
                  and tcg.reference_cards.source_url=excluded.source_url
                  and (tcg.reference_cards.evidence->>'provider_local_id') is not distinct from (excluded.evidence->>'provider_local_id')
                  then case when {_PINNED_M1S_ARTWORK_SQL} then tcg.reference_cards.image_url
                    else coalesce(excluded.image_url,tcg.reference_cards.image_url) end
                  else excluded.image_url end,
                source_url=excluded.source_url,
                evidence=case when (excluded.image_url is null or ({_PINNED_M1S_ARTWORK_SQL}))
                  and tcg.reference_cards.set_id=excluded.set_id and tcg.reference_cards.name=excluded.name
                  and tcg.reference_cards.card_number=excluded.card_number
                  and tcg.reference_cards.source_url=excluded.source_url
                  and (tcg.reference_cards.evidence->>'provider_local_id') is not distinct from (excluded.evidence->>'provider_local_id')
                  and tcg.reference_cards.image_url is not null and tcg.reference_cards.evidence ? 'image_reference'
                  then excluded.evidence || jsonb_build_object('image_reference',tcg.reference_cards.evidence->'image_reference')
                  else excluded.evidence end,refreshed_at=clock_timestamp()
        """, [(record['provider'],record['system_code'],record['language'],card['provider_id'],
                record['set_id'],card['name'],str(card['card_number']),number_key(card['card_number']),
                card.get('finish'),card.get('rarity'),_reference_image_url(card.get('image_url')),card['source_url'],
                json.dumps(card.get('evidence') or {})) for card in unique.values()])


POCKET_EXCLUSION_SQL = digital_reference_sql('c', 's')


def full_number_set_prefix(value):
    """The set prefix of a full prefixed number ("FB05-030" -> "FB05-"), else ''."""
    text = re.sub(r"\s+", "", str(value or "")).upper()
    if set_number_prefix(value) or "-" not in text:
        return ""
    prefix = text.rsplit("-", 1)[0]
    return prefix + "-" if re.fullmatch(r"[A-Z]+[0-9]*[A-Z0-9]*", prefix) and re.search(r"[0-9]", prefix) else ""


async def reference_candidates(connection, observation):
    system = SYSTEM_BY_GAME.get(observation.game)
    if not system or (not observation.card_number and not observation.name_guess):
        return []
    # A DON!! card has no number and its printings are named "DON!! Card (Egghead)": the library's
    # DON!! rows (rarity DON!!, from CardTrader, 6 Dec 2026) are found by that, not by the exact name.
    from .recognition_don_cards import is_don_card  # noqa: PLC0415
    don_card = is_don_card(observation)
    rows = await connection.fetch("""
        select c.*,s.name as set_name,s.release_date
        from tcg.reference_cards c
        join tcg.reference_sets s using(provider,system_code,language,set_id)
        where c.system_code=$1 and c.language in ($2,'Unknown')
          and (($3<>'' and (c.number_key=$3 or
                  ($6 and split_part(c.number_key,':/:',1)=$3)))
               or ($4<>'' and lower(c.name)=lower($4))
               or ($9 and c.rarity='DON!!'))
          and (s.release_date is null or s.release_date<=current_date)
          -- TCG Pocket is a digital game: never a candidate for a photo of a
          -- physical card (3 Dec 2026: Pocket rows were suggested for 19 of
          -- 60 answered Pokemon scans once misread numbers were ruled out).
          and not """ + POCKET_EXCLUSION_SQL + """
        -- A partial read keeps its set prefix ("FB05-0"): that set's printings
        -- come before other sets' same-name printings, which would otherwise
        -- fill the 50 rows (220 Fusion World Vegetas; 3 Dec 2026).
        order by (c.number_key=$3) desc,
                 ($7<>'' and upper(btrim(c.card_number)) like $7||'%') desc,
                 -- A full number whose card has another name (a misread digit):
                 -- the read name's printings in the read set come next (4 Dec 2026).
                 ($8<>'' and lower(c.name)=lower($4) and upper(btrim(c.card_number)) like $8||'%') desc,
                 (lower(c.name)=lower($4)) desc,(lower(s.name)=lower($5)) desc,
                 c.provider,c.provider_id
        limit 50
    """,system,observation.language,number_key(observation.card_number),observation.name_guess,observation.set_name_guess,
        system=='POKEMON_TCG' and '/' not in observation.card_number,
        set_number_prefix(observation.card_number), full_number_set_prefix(observation.card_number), don_card)
    output=[]
    for row in rows:
        card=dict(row)
        evidence=card['evidence']
        if isinstance(evidence,str): evidence=json.loads(evidence)
        output.append({**evidence,"provider":card['provider'],"provider_id":card['provider_id'],
            "name":card['name'],"base_card_id":card['card_number'],"set_name":card['set_name'],
            "set_id":card['set_id'],"language":card['language'],"rarity":card['rarity'],
            "finish":card['finish'],"image_url":card['image_url'],"source_reference":card['source_url'],
            "library_reference":True,"exact_printing_verified":False,
            "system_code":system,
            "release_status":"RELEASED" if card['release_date'] else "UNKNOWN",
            "refreshed_at":card['refreshed_at'].isoformat()})
    return output


@router.get("/coverage")
async def library_coverage(request:Request,user:Annotated[AuthenticatedUser,Depends(require_user)]):
    async with user_connection(request.app.state.db_pool,user.user_id,request.state.request_id) as connection:
        rows=None
        snapshot=await _r2_reference_snapshot(connection)
        if snapshot is not None:
            try:
                # A failed R2 SQL metadata query must roll back its savepoint
                # before the legacy query can safely run in this connection.
                async with connection.transaction():
                    indexed=await reference_library_r2.indexed_coverage(connection,snapshot)
                    if await _r2_still_current(connection,snapshot):
                        rows=indexed
            except Exception as exc:
                _r2_fallback(exc)
        if rows is None:
            rows=await connection.fetch(COVERAGE_SQL)
        runs=await connection.fetch('''select distinct on (source) source,status,started_at,
            finished_at,sets_loaded,cards_loaded,report from tcg.reference_sync_runs
            order by source,started_at desc,id desc''')
    return jsonable_encoder({"games":[{"game":game,"system_code":system,
        "source":SOURCE_COVERAGE[game][0],"coverage_note":SOURCE_COVERAGE[game][1],
        "sources":[dict(r) for r in rows if r['system_code']==system],
        "latest_sync":next((dict(r) for r in runs if r['source']==SYNC_SOURCE_BY_SYSTEM.get(system)),None),
        "status":("INDEXED" if any(r['system_code']==system and r['cards']>0 for r in rows)
                  else "NOT_INDEXED") if system in SYNC_SOURCE_BY_SYSTEM else "DEFERRED"}
        for game,system in SYSTEM_BY_GAME.items()],
        "accuracy_measured":False,"note":"Reference coverage is not a measured recognition accuracy or a complete worldwide release checklist."})


@router.get("/sets")
async def library_sets(request:Request,user:Annotated[AuthenticatedUser,Depends(require_user)],
    system_code:str=Query(max_length=80),search:str=Query(default="",max_length=160),
    limit:int=Query(default=50,ge=1,le=100),offset:int=Query(default=0,ge=0)):
    async with user_connection(request.app.state.db_pool,user.user_id,request.state.request_id) as connection:
        rows=None
        snapshot=await _r2_reference_snapshot(connection)
        if snapshot is not None:
            try:
                async with connection.transaction():
                    metadata=await connection.fetch(SETS_R2_SQL,system_code,search,limit+1,offset)
                    indexed=reference_library_r2.indexed_set_page(metadata,snapshot)
                    if await _r2_still_current(connection,snapshot):
                        rows=indexed
            except Exception as exc:
                _r2_fallback(exc)
        if rows is None:
            rows=await connection.fetch(SETS_SQL,system_code,search,limit+1,offset)
        rows=[*await english_display.overlay_sets(connection,[dict(r) for r in rows[:limit]]),*rows[limit:]]
    return jsonable_encoder({"items":[dict(r) for r in rows[:limit]],"has_more":len(rows)>limit,"offset":offset})


LIBRARY_CARDS_SQL="""
          select provider,system_code,language,provider_id,set_id,name,card_number,finish,rarity,source_url,refreshed_at
          from tcg.reference_cards c where system_code=$1 and ($2='' or set_id=$2)
           and ($3='' or name ilike '%' || $3 || '%' or number_key=$4/*english*/)
           and ($5='' or provider=$5) and ($6='' or language=$6)
          order by name,provider,language,provider_id limit $7 offset $8
        """


@router.get("/cards")
async def library_cards(request:Request,user:Annotated[AuthenticatedUser,Depends(require_user)],
    system_code:str=Query(max_length=80),set_id:str=Query(default="",max_length=200),
    search:str=Query(default="",max_length=160),provider:str=Query(default="",max_length=80),
    language:str=Query(default="",max_length=40),limit:int=Query(default=50,ge=1,le=100),offset:int=Query(default=0,ge=0)):
    async with user_connection(request.app.state.db_pool,user.user_id,request.state.request_id) as connection:
        # English names find Japanese printings too (19 Dec 2026; english_display, switch off by default).
        english=(" or "+english_display.reference_match_sql("c","'%' || $3 || '%'")
                 if search and await english_display.tables_ready(connection) else "")
        rows=await connection.fetch(LIBRARY_CARDS_SQL.replace("/*english*/",english),
            system_code,set_id,search,number_key(search),provider,language,limit+1,offset)
        rows=[*await english_display.overlay(connection,[dict(r) for r in rows[:limit]]),*rows[limit:]]
    return jsonable_encoder({"items":[dict(r) for r in rows[:limit]],"has_more":len(rows)>limit,"offset":offset,
        "verification":"Provider reference records; not verified physical printing identities."})
