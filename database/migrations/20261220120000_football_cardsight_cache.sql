-- Football pictures, card matches and price figures from CardSight, kept briefly for cards people
-- have viewed (owner decision 20 Dec 2026). Code: backend/app/football_cardsight_live.py.
-- Doc: docs/FOOTBALL_CARDSIGHT_LIVE_20261220.md.
--
-- CardSight's terms (https://cardsight.ai/terms, 29 Nov 2026) allow "Cached Data" on a limited,
-- short-term basis to improve performance (3(c)): regularly purged or refreshed, strictly what is
-- necessary, never the whole of a database or an entire genre subset, deleted when the
-- subscription ends; and forbid storing data or pictures to build a database or dataset
-- (3(b)(xiii)-(xiv)). This table therefore:
--   * is written only when a person views one card (the API route), never by a job;
--   * keeps a row at most 30 days (pictures and matches default 7, price figures at most 1 day);
--   * refuses to hold more than half of the cards of any one of our checklist subsets, per kind,
--     and has total caps (rows per kind; picture bytes), evicting the oldest first;
--   * keeps a price FIGURE only (our rule's answer), never CardSight's listing records;
--   * records provenance on every row (source CARDSIGHT, fetched_at, expires_at);
--   * is emptied by one founder action (football_cardsight_cache_purge_all) at subscription end.
-- These rows are display cache only: never recognition, fingerprint or training evidence,
-- never coverage counts, never exported, never prices on file. No owner or personal data.
--
-- tcg_api may only call the functions below. Read/write: any signed-in user (the viewing person's
-- request); purge-all and stats: platform admin.
-- Rollback (deletes every cached CardSight row, which is also what subscription end requires):
--   drop function tcg_private.football_cardsight_cache_get(text, text);
--   drop function tcg_private.football_cardsight_cache_put(text, text, bigint, bigint, jsonb, bytea, text, integer, integer, bigint);
--   drop function tcg_private.football_cardsight_cache_purge_expired(integer);
--   drop function tcg_private.football_cardsight_cache_purge_all(text);
--   drop function tcg_private.football_cardsight_cache_stats();
--   drop table tcg_private.football_cardsight_cache;

begin;

create table if not exists tcg_private.football_cardsight_cache (
    kind text not null check (kind in ('PICTURE', 'RESOLUTION', 'PRICE')),
    cache_key text not null check (cache_key ~ '^[a-f0-9]{64}$'),
    subset_set_id bigint not null check (subset_set_id > 0),
    checklist_id bigint not null check (checklist_id > 0),
    source text not null default 'CARDSIGHT' check (source = 'CARDSIGHT'),
    payload jsonb check (payload is null or (jsonb_typeof(payload) = 'object' and octet_length(payload::text) <= 2000)),
    picture bytea check (picture is null or octet_length(picture) between 1 and 2000000),
    content_type text check (content_type is null or content_type in ('image/jpeg', 'image/png')),
    size_bytes integer not null default 0 check (size_bytes between 0 and 2000000),
    fetched_at timestamptz not null default now(),
    expires_at timestamptz not null,
    primary key (kind, cache_key),
    check (expires_at > fetched_at and expires_at <= fetched_at + interval '30 days'),
    check (kind <> 'PRICE' or expires_at <= fetched_at + interval '1 day'),
    check ((kind = 'PICTURE') or (picture is null and content_type is null)),
    check ((picture is null) = (content_type is null))
);

create index if not exists football_cardsight_cache_expires_idx
    on tcg_private.football_cardsight_cache (expires_at);
create index if not exists football_cardsight_cache_group_idx
    on tcg_private.football_cardsight_cache (kind, subset_set_id);
create index if not exists football_cardsight_cache_oldest_idx
    on tcg_private.football_cardsight_cache (kind, fetched_at);

alter table tcg_private.football_cardsight_cache enable row level security;
alter table tcg_private.football_cardsight_cache force row level security;
revoke all on tcg_private.football_cardsight_cache from public, anon, authenticated, service_role, tcg_api;

comment on table tcg_private.football_cardsight_cache is
    'Short-lived CardSight display cache for football cards people viewed (terms 3(c)). Never evidence, '
    'coverage, prices on file or exports. Emptied by football_cardsight_cache_purge_all at subscription end.';

-- One unexpired row, or nothing.
create or replace function tcg_private.football_cardsight_cache_get(p_kind text, p_cache_key text)
returns table (payload jsonb, picture bytea, content_type text, fetched_at timestamptz, expires_at timestamptz)
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    return query
        select c.payload, c.picture, c.content_type, c.fetched_at, c.expires_at
          from tcg_private.football_cardsight_cache c
         where c.kind = p_kind and c.cache_key = p_cache_key and c.expires_at > now();
end;
$function$;

-- Store one viewed card's row. Returns STORED, GROUP_CAP (would hold half or more of that subset),
-- NOT_A_CHECKLIST_CARD or INVALID. Removes a few expired rows on the way and evicts the oldest
-- rows of the kind past the total caps.
create or replace function tcg_private.football_cardsight_cache_put(
    p_kind text, p_cache_key text, p_set_id bigint, p_checklist_id bigint, p_payload jsonb,
    p_picture bytea, p_content_type text, p_ttl_seconds integer, p_max_entries integer, p_max_bytes bigint)
returns text
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
declare
    v_subset_size integer;
    v_group integer;
    v_ttl interval;
    v_max_entries integer := least(greatest(coalesce(p_max_entries, 0), 0), 20000);
    v_max_bytes bigint := least(greatest(coalesce(p_max_bytes, 0), 0), 500000000);
    v_exists boolean;
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    if p_kind not in ('PICTURE', 'RESOLUTION', 'PRICE') or p_cache_key !~ '^[a-f0-9]{64}$'
       or p_set_id is null or p_checklist_id is null or p_ttl_seconds is null or p_ttl_seconds < 60
       or (p_kind <> 'PICTURE' and p_picture is not null) or v_max_entries = 0 then
        return 'INVALID';
    end if;
    v_ttl := make_interval(secs => least(p_ttl_seconds,
                 case when p_kind = 'PRICE' then 86400 else 30 * 86400 end));

    delete from tcg_private.football_cardsight_cache
     where ctid in (select ctid from tcg_private.football_cardsight_cache
                     where expires_at <= now() limit 200);

    -- The card must be on our staged checklist, in that subset; the subset's size bounds the group.
    select count(*) filter (where (c ->> 'checklist_id')::bigint is not null),
           count(*) filter (where (c ->> 'checklist_id')::bigint = p_checklist_id)
      into v_subset_size, v_group
      from tcg_private.football_checklist_lines l,
           jsonb_array_elements(l.line -> 'subsets') s,
           jsonb_array_elements(s -> 'cards') c
     where l.set_ids @> array[p_set_id] and (s ->> 'set_id')::bigint = p_set_id;
    if coalesce(v_group, 0) = 0 then
        return 'NOT_A_CHECKLIST_CARD';
    end if;

    select exists (select 1 from tcg_private.football_cardsight_cache
                    where kind = p_kind and cache_key = p_cache_key) into v_exists;
    if not v_exists then
        select count(*) into v_group from tcg_private.football_cardsight_cache
         where kind = p_kind and subset_set_id = p_set_id and expires_at > now();
        -- Never half or more of a subset (terms 3(c): never an entire genre subset).
        if (v_group + 1) * 2 > v_subset_size then
            return 'GROUP_CAP';
        end if;
    end if;

    insert into tcg_private.football_cardsight_cache as c
        (kind, cache_key, subset_set_id, checklist_id, payload, picture, content_type, size_bytes,
         fetched_at, expires_at)
    values (p_kind, p_cache_key, p_set_id, p_checklist_id, p_payload, p_picture, p_content_type,
            coalesce(octet_length(p_picture), 0), now(), now() + v_ttl)
    on conflict (kind, cache_key) do update
       set subset_set_id = excluded.subset_set_id, checklist_id = excluded.checklist_id,
           payload = excluded.payload, picture = excluded.picture, content_type = excluded.content_type,
           size_bytes = excluded.size_bytes, fetched_at = excluded.fetched_at, expires_at = excluded.expires_at;

    -- Total caps: the oldest rows of this kind go first.
    delete from tcg_private.football_cardsight_cache
     where kind = p_kind and cache_key in (
        select cache_key from (
            select cache_key, row_number() over (order by fetched_at desc, cache_key) as n,
                   sum(size_bytes) over (order by fetched_at desc, cache_key) as total
              from tcg_private.football_cardsight_cache where kind = p_kind) ranked
         where n > v_max_entries or (p_kind = 'PICTURE' and total > v_max_bytes));
    return 'STORED';
end;
$function$;

create or replace function tcg_private.football_cardsight_cache_purge_expired(p_limit integer)
returns integer
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
declare
    v_count integer;
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    delete from tcg_private.football_cardsight_cache
     where ctid in (select ctid from tcg_private.football_cardsight_cache
                     where expires_at <= now() limit least(greatest(coalesce(p_limit, 1000), 1), 10000));
    get diagnostics v_count = row_count;
    return v_count;
end;
$function$;

-- Subscription end (or the owner's choice): every cached CardSight row goes.
create or replace function tcg_private.football_cardsight_cache_purge_all(p_confirm text)
returns integer
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
declare
    v_count integer;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    if p_confirm is distinct from 'DELETE_ALL_CARDSIGHT_CACHE' then
        raise exception 'Confirmation required' using errcode = '22023';
    end if;
    delete from tcg_private.football_cardsight_cache;
    get diagnostics v_count = row_count;
    return v_count;
end;
$function$;

create or replace function tcg_private.football_cardsight_cache_stats()
returns jsonb
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return coalesce((select jsonb_object_agg(kind, jsonb_build_object(
                         'rows', n, 'live_rows', live, 'bytes', bytes, 'oldest_fetch', oldest))
                       from (select kind, count(*) as n, count(*) filter (where expires_at > now()) as live,
                                    sum(size_bytes) as bytes, min(fetched_at) as oldest
                               from tcg_private.football_cardsight_cache group by kind) k), '{}'::jsonb);
end;
$function$;

do $$
declare
    f text;
begin
    foreach f in array array[
        'tcg_private.football_cardsight_cache_get(text, text)',
        'tcg_private.football_cardsight_cache_put(text, text, bigint, bigint, jsonb, bytea, text, integer, integer, bigint)',
        'tcg_private.football_cardsight_cache_purge_expired(integer)',
        'tcg_private.football_cardsight_cache_purge_all(text)',
        'tcg_private.football_cardsight_cache_stats()'
    ] loop
        execute format('revoke all on function %s from public, anon, authenticated, service_role, tcg_api', f);
        execute format('grant execute on function %s to tcg_api', f);
    end loop;
end $$;

commit;
