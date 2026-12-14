-- Football card library (owner decision 14 Dec 2026): staging for the Sports Card Checklist loader.
--
-- backend/app/football_checklist.py reads www.sportscardchecklist.com (Soccer, 2018 onwards, Topps
-- and Panini lines), newest season first. Each finished product line is kept here as ONE row: its
-- base and insert cards, and its parallels as a short list (name, print run, source page, which
-- card numbers) - never one row per parallel card. One row per season records whether all its
-- lines are staged and whether it has been published as the R2-first catalogue partition
-- 'sportscardchecklist' (what catalogue search, browse, add-a-card and scan lookup read).
--
-- Provenance per line: source URL, fetch time, content digest and parser revision. A line is
-- replaced only when its content or parser revision changed (idempotent). Run receipts go to
-- tcg.reference_sync_runs (source 'sportscardchecklist').
--
-- On-demand pictures: when a seller adds or opens one football card, that one card's front
-- picture is copied into our storage and recorded in tcg.reference_image_mirrors (provider
-- 'sportscardchecklist'). The recording functions below accept only the picture address the
-- staged checklist holds for exactly that card. Never bulk.
--
-- Checklist facts and picture ADDRESSES only: no prices, owners or personal data.
-- tcg_api may only call the functions below (staging: platform admin; parallels and the one-card
-- picture record: any signed-in user).
-- Rollback: drop the eleven functions and the two tables; delete reference_image_mirrors rows
-- where provider = 'sportscardchecklist' only if the pictures are to be forgotten as well.

begin;

create table if not exists tcg_private.football_checklist_lines (
    season text not null check (season ~ '^[0-9]{4}(-[0-9]{2})?$'),
    line_slug text not null check (line_slug ~ '^[a-z0-9.\-]{1,160}$'),
    manufacturer text not null check (manufacturer in ('Topps', 'Panini')),
    source_url text not null check (source_url like 'https://www.sportscardchecklist.com/sport-soccer/%'),
    set_ids bigint[] not null check (cardinality(set_ids) between 1 and 2000),
    row_count integer not null check (row_count between 0 and 100000),
    parallel_count integer not null check (parallel_count between 0 and 2000),
    failed_count integer not null check (failed_count >= 0),
    attempts integer not null default 0 check (attempts between 0 and 1000),
    line jsonb not null check (jsonb_typeof(line) = 'object'
        and jsonb_typeof(line -> 'subsets') = 'array' and jsonb_typeof(line -> 'parallels') = 'array'),
    content_sha256 text not null check (content_sha256 ~ '^[a-f0-9]{64}$'),
    parser_revision text not null check (length(parser_revision) between 1 and 64),
    fetched_at timestamptz not null,
    staged_at timestamptz not null default now(),
    primary key (season, line_slug)
);
-- Parallel lists and picture checks look a subset up by its id.
create index if not exists football_checklist_lines_set_ids_idx
    on tcg_private.football_checklist_lines using gin (set_ids);

create table if not exists tcg_private.football_checklist_seasons (
    season text primary key check (season ~ '^[0-9]{4}(-[0-9]{2})?$'),
    raw_season text not null check (raw_season ~ '^[0-9]{4}(-{1,2}[0-9]{2})?$'),
    line_slugs text[] not null check (cardinality(line_slugs) <= 500),
    status text not null default 'STAGING'
        check (status in ('STAGING', 'COMPLETE', 'PUBLISHED', 'OVER_BUDGET')),
    note text check (note is null or length(note) <= 200),
    published_revision text check (published_revision is null or length(published_revision) <= 200),
    checked_at timestamptz,
    updated_at timestamptz not null default now()
);

alter table tcg_private.football_checklist_lines enable row level security;
alter table tcg_private.football_checklist_lines force row level security;
alter table tcg_private.football_checklist_seasons enable row level security;
alter table tcg_private.football_checklist_seasons force row level security;
revoke all on tcg_private.football_checklist_lines from public, anon, authenticated, service_role, tcg_api;
revoke all on tcg_private.football_checklist_seasons from public, anon, authenticated, service_role, tcg_api;

-- ---------------------------------------------------------------- staging (platform admin)

create or replace function tcg_private.football_checklist_finished_lines(p_parser_revision text)
returns jsonb
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return coalesce((select jsonb_agg(jsonb_build_object('season', l.season, 'line_slug', l.line_slug,
                       'set_ids', to_jsonb(l.set_ids), 'failed_sets', l.line -> 'failed_sets',
                       'attempts', l.attempts) order by l.season, l.line_slug)
                       from tcg_private.football_checklist_lines l
                      where l.parser_revision = p_parser_revision), '[]'::jsonb);
end;
$function$;

-- Stage one classified product line. Returns INSERTED, UPDATED or UNCHANGED.
create or replace function tcg_private.football_checklist_put_line(
    p_line jsonb, p_content_sha256 text, p_parser_revision text, p_fetched_at timestamptz)
returns text
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
declare
    v_old tcg_private.football_checklist_lines%rowtype;
    v_existed boolean;
    v_failed integer;
    v_rows integer;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    if p_line is null or jsonb_typeof(p_line -> 'subsets') <> 'array'
       or jsonb_typeof(p_line -> 'parallels') <> 'array' or jsonb_typeof(p_line -> 'set_ids') <> 'array'
       or p_fetched_at is null or p_fetched_at > now() + interval '5 minutes' then
        raise exception 'Invalid football checklist line' using errcode = '22023';
    end if;
    v_failed := jsonb_array_length(coalesce(p_line -> 'failed_sets', '[]'::jsonb));
    select coalesce(sum(jsonb_array_length(s -> 'cards')), 0) into v_rows
      from jsonb_array_elements(p_line -> 'subsets') s;
    select * into v_old from tcg_private.football_checklist_lines
     where season = p_line ->> 'season' and line_slug = p_line ->> 'line_slug' for update;
    v_existed := found;
    if v_existed and v_old.content_sha256 = p_content_sha256 and v_old.parser_revision = p_parser_revision then
        update tcg_private.football_checklist_lines
           set attempts = case when v_failed > 0 then least(attempts + 1, 1000) else 0 end
         where season = v_old.season and line_slug = v_old.line_slug;
        return 'UNCHANGED';
    end if;
    insert into tcg_private.football_checklist_lines as l
        (season, line_slug, manufacturer, source_url, set_ids, row_count, parallel_count, failed_count,
         attempts, line, content_sha256, parser_revision, fetched_at)
    values (p_line ->> 'season', p_line ->> 'line_slug', p_line ->> 'manufacturer', p_line ->> 'source_url',
            array(select jsonb_array_elements_text(p_line -> 'set_ids')::bigint), v_rows,
            jsonb_array_length(p_line -> 'parallels'), v_failed,
            case when v_failed > 0 then coalesce(v_old.attempts, 0) + 1 else 0 end,
            p_line, p_content_sha256, p_parser_revision, p_fetched_at)
    on conflict (season, line_slug) do update
       set manufacturer = excluded.manufacturer, source_url = excluded.source_url,
           set_ids = excluded.set_ids, row_count = excluded.row_count,
           parallel_count = excluded.parallel_count, failed_count = excluded.failed_count,
           attempts = excluded.attempts, line = excluded.line, content_sha256 = excluded.content_sha256,
           parser_revision = excluded.parser_revision, fetched_at = excluded.fetched_at, staged_at = now();
    return case when v_existed then 'UPDATED' else 'INSERTED' end;
end;
$function$;

create or replace function tcg_private.football_checklist_staged_lines(p_season text, p_after text, p_limit integer)
returns table (line_slug text, line jsonb)
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return query
        select l.line_slug, l.line from tcg_private.football_checklist_lines l
         where l.season = p_season and l.line_slug > coalesce(p_after, '')
         order by l.line_slug
         limit least(greatest(coalesce(p_limit, 50), 1), 200);
end;
$function$;

create or replace function tcg_private.football_checklist_seasons_get()
returns jsonb
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return coalesce((select jsonb_agg(jsonb_build_object('season', s.season, 'raw_season', s.raw_season,
                       'line_slugs', to_jsonb(s.line_slugs), 'status', s.status, 'note', s.note,
                       'published_revision', s.published_revision, 'checked_at', s.checked_at)
                       order by s.season desc)
                       from tcg_private.football_checklist_seasons s), '[]'::jsonb);
end;
$function$;

-- A season's line list. A changed list sends the season back to STAGING.
create or replace function tcg_private.football_checklist_season_put(p_season text, p_raw_season text, p_line_slugs text[])
returns void
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    insert into tcg_private.football_checklist_seasons as s (season, raw_season, line_slugs)
    values (p_season, p_raw_season, coalesce(p_line_slugs, '{}'))
    on conflict (season) do update
       set raw_season = excluded.raw_season, line_slugs = excluded.line_slugs,
           status = 'STAGING', note = null, updated_at = now()
     where s.line_slugs is distinct from excluded.line_slugs;
end;
$function$;

create or replace function tcg_private.football_checklist_season_mark(
    p_season text, p_status text, p_note text, p_revision text)
returns void
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    update tcg_private.football_checklist_seasons
       set status = p_status, note = left(p_note, 200),
           published_revision = coalesce(left(p_revision, 200), published_revision),
           checked_at = case when p_status = 'STAGING' then checked_at else now() end,
           updated_at = now()
     where season = p_season;
    if not found then
        raise exception 'Unknown football checklist season' using errcode = '22023';
    end if;
end;
$function$;

-- ---------------------------------------------------------------- sellers (signed in)

-- The parallels listed for one subset (a base or insert set id). Public checklist facts only.
create or replace function tcg_private.football_checklist_parallels(p_set_id bigint)
returns jsonb
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    return coalesce((select jsonb_agg(p order by (p ->> 'set_id')::bigint)
                       from tcg_private.football_checklist_lines l,
                            jsonb_array_elements(l.line -> 'parallels') p
                      where l.set_ids @> array[p_set_id]
                        and (p ->> 'parent_set_id')::bigint = p_set_id), '[]'::jsonb);
end;
$function$;

-- The picture address the staged checklist holds for exactly this card (or null).
create or replace function tcg_private.football_checklist_picture_source(p_set_id bigint, p_checklist_id bigint)
returns text
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    return (select c ->> 'image_url'
              from tcg_private.football_checklist_lines l,
                   jsonb_array_elements(l.line -> 'subsets') s,
                   jsonb_array_elements(s -> 'cards') c
             where l.set_ids @> array[p_set_id] and (s ->> 'set_id')::bigint = p_set_id
               and (c ->> 'checklist_id')::bigint = p_checklist_id
             limit 1);
end;
$function$;

create or replace function tcg_private.football_checklist_picture_get(p_checklist_id bigint)
returns jsonb
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    return (select jsonb_build_object('status', m.status, 'source_url', m.source_url,
                   'object_key', m.object_key, 'content_sha256', m.content_sha256,
                   'size_bytes', m.size_bytes, 'next_retry_at', m.next_retry_at)
              from tcg.reference_image_mirrors m
             where (m.provider, m.system_code, m.language, m.provider_id)
                 = ('sportscardchecklist', 'SPORTS_CARDS', 'English', 'sportscardchecklist:' || p_checklist_id));
end;
$function$;

-- Record one card's copied picture (VERIFIED) or a failed copy (RETRY, retried after 6 hours).
-- Only the address the staged checklist holds for exactly this card is accepted.
create or replace function tcg_private.football_checklist_picture_record(
    p_set_id bigint, p_checklist_id bigint, p_source_url text,
    p_object_key text, p_content_sha256 text, p_size_bytes integer, p_error_code text)
returns text
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
declare
    v_expected text;
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    v_expected := tcg_private.football_checklist_picture_source(p_set_id, p_checklist_id);
    if v_expected is null or v_expected <> p_source_url then
        raise exception 'Not this card''s checklist picture' using errcode = '22023';
    end if;
    if p_object_key is not null then
        insert into tcg.reference_image_mirrors as m
            (provider, system_code, language, provider_id, source_url, object_key,
             content_sha256, size_bytes, status, failure_count, verified_at)
        values ('sportscardchecklist', 'SPORTS_CARDS', 'English', 'sportscardchecklist:' || p_checklist_id,
                p_source_url, p_object_key, p_content_sha256, p_size_bytes, 'VERIFIED', 0, clock_timestamp())
        on conflict (provider, system_code, language, provider_id) do update
           set source_url = excluded.source_url, object_key = excluded.object_key,
               content_sha256 = excluded.content_sha256, size_bytes = excluded.size_bytes,
               status = 'VERIFIED', failure_count = 0, next_retry_at = null, last_error_code = null,
               verified_at = clock_timestamp(), updated_at = clock_timestamp()
         where m.status = 'RETRY' or m.source_url is distinct from excluded.source_url;
        return 'VERIFIED';
    end if;
    insert into tcg.reference_image_mirrors as m
        (provider, system_code, language, provider_id, source_url, status,
         failure_count, next_retry_at, last_error_code)
    values ('sportscardchecklist', 'SPORTS_CARDS', 'English', 'sportscardchecklist:' || p_checklist_id,
            p_source_url, 'RETRY', 1, clock_timestamp() + interval '6 hours', left(coalesce(p_error_code, 'FAILED'), 64))
    on conflict (provider, system_code, language, provider_id) do update
       set failure_count = least(m.failure_count + 1, 1000000),
           next_retry_at = clock_timestamp() + interval '6 hours',
           last_error_code = excluded.last_error_code, updated_at = clock_timestamp()
     where m.status = 'RETRY';
    return 'RETRY';
end;
$function$;

-- Link a seller-added football card to the checklist reference it was picked from (the caller
-- must own a copy of it). Only adds the key; never changes the seller-entered identity.
create or replace function tcg_private.football_checklist_link_reference(p_catalogue_id uuid, p_reference_key text)
returns boolean
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    if p_reference_key !~ '^x:[a-f0-9]{64}$' then
        raise exception 'Invalid reference key' using errcode = '22023';
    end if;
    update tcg.catalogue_product_profiles cp
       set attributes = cp.attributes || jsonb_build_object('reference_key', p_reference_key,
                                                             'reference_provider', 'sportscardchecklist')
     where cp.catalogue_id = p_catalogue_id and cp.system_code = 'SPORTS_CARDS'
       and not (cp.attributes ? 'reference_key')
       and exists (select 1 from tcg.inventory_items i
                     join tcg.owner_memberships om on om.owner_id = i.owner_id and om.active
                    where i.catalogue_id = p_catalogue_id and om.user_id = tcg.current_user_id());
    return found;
end;
$function$;

do $$
declare
    f text;
begin
    foreach f in array array[
        'tcg_private.football_checklist_finished_lines(text)',
        'tcg_private.football_checklist_put_line(jsonb, text, text, timestamptz)',
        'tcg_private.football_checklist_staged_lines(text, text, integer)',
        'tcg_private.football_checklist_seasons_get()',
        'tcg_private.football_checklist_season_put(text, text, text[])',
        'tcg_private.football_checklist_season_mark(text, text, text, text)',
        'tcg_private.football_checklist_parallels(bigint)',
        'tcg_private.football_checklist_picture_source(bigint, bigint)',
        'tcg_private.football_checklist_picture_get(bigint)',
        'tcg_private.football_checklist_picture_record(bigint, bigint, text, text, text, integer, text)',
        'tcg_private.football_checklist_link_reference(uuid, text)'
    ] loop
        execute format('revoke all on function %s from public, anon, authenticated, service_role, tcg_api', f);
        execute format('grant execute on function %s to tcg_api', f);
    end loop;
end $$;

commit;
