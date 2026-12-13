-- Plan 31 (13 Dec 2026): the weekly improver's data and its change log.
--
-- 1. tcg.search_console_rows: Google Search Console figures for droprate.co.uk, one row per day, page and
--    search (query '' holds the page's own daily total, which includes searches Google keeps private).
--    Written by the API's daily read (search_console.py) once a Google service-account key is set on the
--    server; empty until then. Search terms are Google's anonymised aggregates; no visitor data.
-- 2. tcg.seo_page_changes: every change the weekly improver makes to a card or set page (search title,
--    search description, which cards the "related cards" row features). The nightly card-page job applies
--    the ACTIVE ones on top of the page it builds from data, so undoing a change is one call
--    (tcg_private.seo_change_revert): the page goes back to the built text that night. Nothing is deleted.
--
-- Both tables are private (row security on, no role may read them directly). The API role tcg_api may only
-- call the fixed functions granted below. The improver's own functions (apply, revert, keep, inputs) are
-- not granted to any API role: only the database owner (the founders' Supabase access used by the weekly
-- Claude task) can run them.
-- Rollback: drop the functions and the two tables (they hold no customer data).

begin;

create table if not exists tcg.search_console_rows (
    day date not null,
    page text not null,
    query text not null default '',
    clicks integer not null default 0,
    impressions integer not null default 0,
    position numeric(7, 2),
    fetched_at timestamptz not null default now(),
    primary key (day, page, query),
    constraint search_console_rows_page_format check (page ~ '^https://'),
    constraint search_console_rows_sane check (clicks >= 0 and impressions >= 0 and length(query) <= 500)
);
create index if not exists search_console_rows_page_day on tcg.search_console_rows (page, day);

alter table tcg.search_console_rows enable row level security;
alter table tcg.search_console_rows force row level security;
revoke all on tcg.search_console_rows from public, anon, authenticated, service_role, tcg_api;

create table if not exists tcg.seo_page_changes (
    id bigint generated always as identity primary key,
    page_kind text not null,
    handle text not null,
    field text not null,
    new_value text not null,
    previous_value text,
    reason text not null,
    expected text,
    made_by text not null default 'weekly-improver',
    made_at timestamptz not null default now(),
    review_after date not null default (current_date + 21),
    status text not null default 'ACTIVE',
    closed_at timestamptz,
    close_reason text,
    constraint seo_page_changes_kind check (page_kind in ('card', 'card_set')),
    constraint seo_page_changes_field check (
        (page_kind = 'card' and field in ('seo_title', 'seo_description', 'related'))
        or (page_kind = 'card_set' and field in ('seo_title', 'seo_description'))),
    constraint seo_page_changes_handle_format check (handle ~ '^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$'),
    constraint seo_page_changes_status check (status in ('ACTIVE', 'KEPT', 'REVERTED', 'SUPERSEDED')),
    constraint seo_page_changes_value_length check (length(new_value) between 1 and 2000),
    constraint seo_page_changes_reason check (length(btrim(reason)) >= 5)
);
-- One live change per page field: KEPT counts as live (it stays applied), the rest are history.
create unique index if not exists seo_page_changes_one_live
    on tcg.seo_page_changes (page_kind, handle, field) where status in ('ACTIVE', 'KEPT');

alter table tcg.seo_page_changes enable row level security;
alter table tcg.seo_page_changes force row level security;
revoke all on tcg.seo_page_changes from public, anon, authenticated, service_role, tcg_api;

-- API: store one batch of Search Console rows (idempotent upsert) and return how many were written.
create or replace function tcg_private.record_search_console_rows(p_rows jsonb)
returns integer
language plpgsql
volatile
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_count integer;
begin
    if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 25000 then
        raise exception 'Expected an array of at most 25000 rows' using errcode = '22023';
    end if;
    insert into tcg.search_console_rows (day, page, query, clicks, impressions, position, fetched_at)
    select (r->>'day')::date, r->>'page', left(coalesce(r->>'query', ''), 500),
           greatest(coalesce((r->>'clicks')::numeric, 0), 0)::integer,
           greatest(coalesce((r->>'impressions')::numeric, 0), 0)::integer,
           round((r->>'position')::numeric, 2), now()
      from jsonb_array_elements(p_rows) r
     where r->>'page' like 'https://%' and r->>'day' is not null
    on conflict (day, page, query) do update
       set clicks = excluded.clicks, impressions = excluded.impressions,
           position = excluded.position, fetched_at = excluded.fetched_at;
    get diagnostics v_count = row_count;
    return v_count;
end;
$function$;

-- API (nightly card pages): the live changes, applied on top of the built pages.
create or replace function tcg_private.seo_page_overrides()
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    select coalesce(jsonb_agg(jsonb_build_object('id', id, 'kind', page_kind, 'handle', handle,
                                                 'field', field, 'value', new_value) order by id), '[]'::jsonb)
      from tcg.seo_page_changes
     where status in ('ACTIVE', 'KEPT');
$function$;

-- Shared summary (not granted to anyone; called by the two functions below).
create or replace function tcg_private.search_console_summary(p_days integer)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_days integer := least(greatest(coalesce(p_days, 28), 7), 180);
    v_last date;
    v_result jsonb;
begin
    select max(day) into v_last from tcg.search_console_rows;
    if v_last is null then
        return jsonb_build_object('connected_data', false, 'days', v_days);
    end if;
    with pages as (
        select page, sum(clicks)::integer as clicks, sum(impressions)::integer as impressions,
               round(sum(position * impressions) / nullif(sum(impressions), 0), 1) as position
          from tcg.search_console_rows
         where query = '' and day > v_last - v_days
         group by page
    ), queries as (
        select query, page, sum(clicks)::integer as clicks, sum(impressions)::integer as impressions,
               round(sum(position * impressions) / nullif(sum(impressions), 0), 1) as position
          from tcg.search_console_rows
         where query <> '' and day > v_last - v_days
         group by query, page
    ), period as (
        select sum(clicks) filter (where day > v_last - v_days)::integer as clicks,
               sum(impressions) filter (where day > v_last - v_days)::integer as impressions,
               sum(clicks) filter (where day <= v_last - v_days and day > v_last - 2 * v_days)::integer as clicks_before,
               sum(impressions) filter (where day <= v_last - v_days and day > v_last - 2 * v_days)::integer as impressions_before
          from tcg.search_console_rows where query = ''
    )
    select jsonb_build_object(
        'connected_data', true,
        'days', v_days,
        'last_day', v_last,
        'totals', (select to_jsonb(period) from period),
        'pages_seen', (select count(*) from pages),
        'top_pages', coalesce((select jsonb_agg(to_jsonb(p) order by p.clicks desc, p.impressions desc)
                                 from (select * from pages order by clicks desc, impressions desc limit 20) p), '[]'),
        -- Close to winning: seen often, on page 1-2, but rarely clicked. Title and description are the lever.
        'near_win_pages', coalesce((select jsonb_agg(to_jsonb(p) order by p.impressions desc)
                                      from (select * from pages
                                             where impressions >= 20 and position <= 20
                                               and clicks::numeric / nullif(impressions, 0) < 0.03
                                             order by impressions desc limit 30) p), '[]'),
        -- Searches just off the top: position 4-20 with real impressions.
        'near_win_queries', coalesce((select jsonb_agg(to_jsonb(q) order by q.impressions desc)
                                        from (select * from queries
                                               where impressions >= 5 and position between 4 and 20
                                               order by impressions desc limit 40) q), '[]'),
        -- Searches we show for whose page is not a card or set page: candidates for a better page.
        'queries_without_card_page', coalesce((select jsonb_agg(to_jsonb(q) order by q.impressions desc)
                                                 from (select * from queries
                                                        where impressions >= 5
                                                          and page not like '%/pages/card/%'
                                                          and page not like '%/pages/set/%'
                                                        order by impressions desc limit 30) q), '[]')
    ) into v_result;
    return v_result;
end;
$function$;

-- API (founders' Search Console panel): the summary, founders only.
create or replace function tcg_private.search_console_report(p_days integer default 28)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Founders only' using errcode = '42501';
    end if;
    return tcg_private.search_console_summary(p_days)
        || jsonb_build_object('live_changes', (select count(*) from tcg.seo_page_changes
                                                where status in ('ACTIVE', 'KEPT')));
end;
$function$;

-- Weekly improver: record a change (supersedes the live change on the same page field). Returns its id.
create or replace function tcg_private.seo_change_apply(
    p_kind text, p_handle text, p_field text, p_value text, p_reason text,
    p_expected text default null, p_previous text default null, p_made_by text default 'weekly-improver')
returns bigint
language plpgsql
volatile
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_id bigint;
begin
    update tcg.seo_page_changes
       set status = 'SUPERSEDED', closed_at = now(), close_reason = 'Replaced by a newer change'
     where page_kind = p_kind and handle = p_handle and field = p_field and status in ('ACTIVE', 'KEPT');
    insert into tcg.seo_page_changes (page_kind, handle, field, new_value, previous_value, reason, expected, made_by)
    values (p_kind, p_handle, p_field, btrim(p_value), p_previous, btrim(p_reason), p_expected,
            coalesce(nullif(btrim(p_made_by), ''), 'weekly-improver'))
    returning id into v_id;
    return v_id;
end;
$function$;

-- Weekly improver: undo a change. The nightly job rebuilds that field from data.
create or replace function tcg_private.seo_change_revert(p_id bigint, p_reason text)
returns boolean
language sql
volatile
security definer
set search_path = pg_catalog, tcg
as $function$
    with done as (
        update tcg.seo_page_changes
           set status = 'REVERTED', closed_at = now(), close_reason = btrim(p_reason)
         where id = p_id and status in ('ACTIVE', 'KEPT')
        returning 1)
    select exists (select 1 from done);
$function$;

-- Weekly improver: keep a change that did what it was meant to (it stays applied, no further review).
create or replace function tcg_private.seo_change_keep(p_id bigint, p_reason text)
returns boolean
language sql
volatile
security definer
set search_path = pg_catalog, tcg
as $function$
    with done as (
        update tcg.seo_page_changes
           set status = 'KEPT', closed_at = now(), close_reason = btrim(p_reason)
         where id = p_id and status = 'ACTIVE'
        returning 1)
    select exists (select 1 from done);
$function$;

-- Weekly improver: everything it reads from the database in one answer.
-- p_site is the store address the page URLs start with.
create or replace function tcg_private.weekly_improver_inputs(p_days integer default 28,
                                                              p_site text default 'https://droprate.co.uk')
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_days integer := least(greatest(coalesce(p_days, 28), 7), 180);
    v_result jsonb;
begin
    with live as (
        select l.owner_id, coalesce(l.synced_price_minor, 0) as price_minor
          from tcg.shopify_inventory_links l
         where l.sync_state = 'PUBLISHED' and not l.test_mode and l.sold_at is null
    ), bands as (
        select case when price_minor < 200 then 'UNDER_2'
                    when price_minor < 1000 then 'FROM_2_TO_10'
                    when price_minor < 5000 then 'FROM_10_TO_50'
                    else 'FROM_50' end as band,
               count(*)::integer as items, coalesce(sum(price_minor), 0)::bigint as value_minor
          from live group by 1
    ), wants as (
        select card_handle, count(*)::integer as wants
          from tcg.store_card_wants
         where wanted_on > current_date - v_days
         group by card_handle
    ), reviews as (
        -- Each live change with the page's search figures for 21 days before and since it was made.
        select c.id, c.page_kind, c.handle, c.field, c.new_value, c.previous_value, c.reason, c.expected,
               c.made_at, c.review_after, c.status,
               (select coalesce(sum(r.clicks), 0) from tcg.search_console_rows r
                 where r.query = '' and r.page = p_site || case c.page_kind when 'card' then '/pages/card/' else '/pages/set/' end || c.handle
                   and r.day between c.made_at::date - 21 and c.made_at::date - 1)::integer as clicks_before,
               (select coalesce(sum(r.impressions), 0) from tcg.search_console_rows r
                 where r.query = '' and r.page = p_site || case c.page_kind when 'card' then '/pages/card/' else '/pages/set/' end || c.handle
                   and r.day between c.made_at::date - 21 and c.made_at::date - 1)::integer as impressions_before,
               (select coalesce(sum(r.clicks), 0) from tcg.search_console_rows r
                 where r.query = '' and r.page = p_site || case c.page_kind when 'card' then '/pages/card/' else '/pages/set/' end || c.handle
                   and r.day >= c.made_at::date)::integer as clicks_since,
               (select coalesce(sum(r.impressions), 0) from tcg.search_console_rows r
                 where r.query = '' and r.page = p_site || case c.page_kind when 'card' then '/pages/card/' else '/pages/set/' end || c.handle
                   and r.day >= c.made_at::date)::integer as impressions_since
          from tcg.seo_page_changes c
         where c.status = 'ACTIVE'
    )
    select jsonb_build_object(
        'generated_at', now(),
        'days', v_days,
        'stock_bands', coalesce((select jsonb_agg(to_jsonb(b) order by b.band) from bands b), '[]'),
        'stock_items', (select count(*)::integer from live),
        'stock_value_minor', (select coalesce(sum(price_minor), 0)::bigint from live),
        'sellers_with_stock', (select count(distinct owner_id)::integer from live),
        'wants', (select coalesce(sum(wants), 0)::integer from wants),
        'top_wanted', coalesce((select jsonb_agg(to_jsonb(w) order by w.wants desc, w.card_handle)
                                  from (select * from wants order by wants desc, card_handle limit 20) w), '[]'),
        'search_console', tcg_private.search_console_summary(v_days),
        'changes_live', (select count(*) from tcg.seo_page_changes where status in ('ACTIVE', 'KEPT')),
        'changes_due_review', coalesce((select jsonb_agg(to_jsonb(r) order by r.id) from reviews r
                                         where r.review_after <= current_date), '[]'),
        'changes_waiting', coalesce((select jsonb_agg(jsonb_build_object('id', r.id, 'handle', r.handle,
                                         'field', r.field, 'review_after', r.review_after) order by r.id)
                                       from reviews r where r.review_after > current_date), '[]'),
        'changes_this_week', (select count(*) from tcg.seo_page_changes where made_at > now() - interval '7 days')
    ) into v_result;
    return v_result;
end;
$function$;

revoke all on function tcg_private.record_search_console_rows(jsonb) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.seo_page_overrides() from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.search_console_summary(integer) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.search_console_report(integer) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.seo_change_apply(text, text, text, text, text, text, text, text) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.seo_change_revert(bigint, text) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.seo_change_keep(bigint, text) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.weekly_improver_inputs(integer, text) from public, anon, authenticated, service_role, tcg_api;

grant execute on function tcg_private.record_search_console_rows(jsonb) to tcg_api;
grant execute on function tcg_private.seo_page_overrides() to tcg_api;
grant execute on function tcg_private.search_console_report(integer) to tcg_api;

commit;
