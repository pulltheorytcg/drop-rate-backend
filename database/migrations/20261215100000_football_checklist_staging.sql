-- Football card library (owner decision 14 Dec 2026): staging for the Sports Card Checklist loader.
--
-- backend/app/football_checklist.py reads www.sportscardchecklist.com (Soccer, 2018 onwards, Topps
-- and Panini lines) one subset page at a time. Each finished subset page is kept here as ONE row
-- (its cards in a jsonb array), so a crawl of several hundred thousand cards stays a few thousand
-- compact rows instead of a row per card. The staged rows are then published as an R2-first
-- catalogue partition (provider 'sportscardchecklist'), which is what catalogue search, browse,
-- add-a-card and the scanner's reference lookup read. Nothing here is read by sellers directly.
--
-- Provenance per row: source page URL, fetch time, content digest and the parser revision that
-- produced it. A row is replaced only when its content or parser revision changed (idempotent);
-- the loader skips sets already staged with its own parser revision (resumable). Each run's
-- receipt goes to tcg.reference_sync_runs (source 'sportscardchecklist').
--
-- Checklist facts and picture ADDRESSES only: no picture bytes, prices, owners or personal data.
-- Private table: tcg_api may only call the three platform-admin functions below.
-- Rollback: drop the three functions and the table (no other object depends on them).

begin;

create table if not exists tcg_private.football_checklist_sets (
    set_id bigint primary key check (set_id > 0),
    season text not null check (season ~ '^[0-9]{4}(-[0-9]{2})?$'),
    line_slug text not null check (line_slug ~ '^[a-z0-9.\-]{1,160}$'),
    manufacturer text not null check (manufacturer in ('Topps', 'Panini')),
    source_url text not null check (source_url like 'https://www.sportscardchecklist.com/set-%'),
    card_count integer not null check (card_count between 1 and 5000),
    page jsonb not null check (jsonb_typeof(page) = 'object' and jsonb_typeof(page -> 'cards') = 'array'),
    content_sha256 text not null check (content_sha256 ~ '^[a-f0-9]{64}$'),
    parser_revision text not null check (length(parser_revision) between 1 and 64),
    fetched_at timestamptz not null,
    staged_at timestamptz not null default now()
);
create index if not exists football_checklist_sets_season_idx
    on tcg_private.football_checklist_sets (season, set_id);

alter table tcg_private.football_checklist_sets enable row level security;
alter table tcg_private.football_checklist_sets force row level security;
revoke all on tcg_private.football_checklist_sets from public, anon, authenticated, service_role, tcg_api;

-- Set ids already staged by this parser revision (the loader skips them).
create or replace function tcg_private.football_checklist_finished_sets(p_parser_revision text)
returns bigint[]
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return coalesce((select array_agg(s.set_id order by s.set_id)
                       from tcg_private.football_checklist_sets s
                      where s.parser_revision = p_parser_revision), '{}');
end;
$function$;

-- Stage one parsed subset page. Returns INSERTED, UPDATED or UNCHANGED.
create or replace function tcg_private.football_checklist_put_set(
    p_set_id bigint, p_page jsonb, p_content_sha256 text, p_parser_revision text, p_fetched_at timestamptz)
returns text
language plpgsql
security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
declare
    v_old tcg_private.football_checklist_sets%rowtype;
    v_existed boolean;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    if p_page is null or (p_page ->> 'set_id')::bigint is distinct from p_set_id
       or jsonb_array_length(p_page -> 'cards') <> (p_page ->> 'declared_count')::integer
       or p_fetched_at is null or p_fetched_at > now() + interval '5 minutes' then
        raise exception 'Invalid football checklist set' using errcode = '22023';
    end if;
    select * into v_old from tcg_private.football_checklist_sets where set_id = p_set_id for update;
    v_existed := found;
    if v_existed and v_old.content_sha256 = p_content_sha256 and v_old.parser_revision = p_parser_revision then
        return 'UNCHANGED';
    end if;
    insert into tcg_private.football_checklist_sets as s
        (set_id, season, line_slug, manufacturer, source_url, card_count, page,
         content_sha256, parser_revision, fetched_at)
    values (p_set_id, p_page ->> 'season', p_page ->> 'line_slug', p_page ->> 'manufacturer',
            p_page ->> 'source_url', jsonb_array_length(p_page -> 'cards'), p_page,
            p_content_sha256, p_parser_revision, p_fetched_at)
    on conflict (set_id) do update
       set season = excluded.season, line_slug = excluded.line_slug,
           manufacturer = excluded.manufacturer, source_url = excluded.source_url,
           card_count = excluded.card_count, page = excluded.page,
           content_sha256 = excluded.content_sha256, parser_revision = excluded.parser_revision,
           fetched_at = excluded.fetched_at, staged_at = now();
    return case when v_existed then 'UPDATED' else 'INSERTED' end;
end;
$function$;

-- Keyset page of staged sets for publishing (at most 500 per call).
create or replace function tcg_private.football_checklist_staged_page(p_after bigint, p_limit integer)
returns table (set_id bigint, page jsonb)
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return query
        select s.set_id, s.page from tcg_private.football_checklist_sets s
         where s.set_id > coalesce(p_after, 0)
         order by s.set_id
         limit least(greatest(coalesce(p_limit, 200), 1), 500);
end;
$function$;

revoke all on function tcg_private.football_checklist_finished_sets(text)
    from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.football_checklist_put_set(bigint, jsonb, text, text, timestamptz)
    from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.football_checklist_staged_page(bigint, integer)
    from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.football_checklist_finished_sets(text) to tcg_api;
grant execute on function tcg_private.football_checklist_put_set(bigint, jsonb, text, text, timestamptz) to tcg_api;
grant execute on function tcg_private.football_checklist_staged_page(bigint, integer) to tcg_api;

commit;
