-- Page improver (30 Dec 2026): tests of search titles and descriptions on card and set price pages, with holdouts.
--
-- NOT APPLIED by its author.
--
-- tcg.seo_page_changes (20261213235000) already holds each live change and the nightly card-page job
-- applies it. Until now only the database owner could write to it, by hand. This file lets the backend's
-- page improver (backend/app/page_improver.py, TCG_PAGE_IMPROVER_ENABLED, default off) run tests:
--
-- * tcg.page_improver_tests       one test: one wording (variant) on a group of pages, against a holdout group
-- * tcg.page_improver_test_pages  the pages of each test: TREATED (with its change) or HOLDOUT (left alone)
-- * tcg.page_improver_decisions   every keep, revert and extension with the numbers behind it (append only)
-- * tcg.page_improver_passes      when each weekly pass ran and what it reported
--
-- Existing objects: nothing is altered, dropped or widened. The functions below read
-- tcg.search_console_rows, add rows to tcg.seo_page_changes and close only the rows their own tests made
-- (made_by = 'page-improver'). The one-live-change-per-field index stays as it is and is relied on: a test
-- never supersedes a live change; it is refused. seo_change_apply / revert / keep stay ungranted.
-- page_improver_test_pages.change_id is deliberately not a foreign key, so that no trigger is added to
-- tcg.seo_page_changes; the functions here are its only writer and changes are never deleted.
--
-- Tables: row security enabled and forced, every direct grant revoked. tcg_api may only execute the five
-- granted functions, and each checks that the caller is a platform admin and is the actor it names.
-- Idempotent: safe to run twice. Holds only page addresses, search totals and page wording.
--
-- Rollback: set TCG_PAGE_IMPROVER_ENABLED off first. Changes already made stay on their pages until closed:
--   select tcg_private.seo_change_revert(id, 'Page improver rolled back') from tcg.seo_page_changes
--    where made_by = 'page-improver' and status in ('ACTIVE', 'KEPT');
-- then
--   begin;
--   drop function if exists tcg_private.page_improver_pass_record(uuid, jsonb);
--   drop function if exists tcg_private.page_improver_decide(uuid, bigint, text, text, text, jsonb, text[], date);
--   drop function if exists tcg_private.page_improver_start(uuid, text, text, text, jsonb, jsonb, date, date, text, jsonb);
--   drop function if exists tcg_private.page_improver_figures(uuid, bigint, text, date, date, date, date);
--   drop function if exists tcg_private.page_improver_inputs(uuid, text);
--   drop function if exists tcg_private.page_improver_require_actor(uuid);
--   drop table if exists tcg.page_improver_passes, tcg.page_improver_decisions,
--                        tcg.page_improver_test_pages, tcg.page_improver_tests;
--   commit;
-- (this loses the test history, so copy it first if it matters).

begin;

create table if not exists tcg.page_improver_tests (
    id bigint generated always as identity primary key,
    variant text not null,
    page_kind text not null,
    field text not null,
    status text not null default 'RUNNING',
    started_on date not null,
    review_after date not null,
    extended_at timestamptz,
    closed_at timestamptz,
    close_code text,
    start_numbers jsonb not null default '{}'::jsonb,
    created_by uuid not null,
    created_at timestamptz not null default now(),
    constraint page_improver_tests_variant check (variant ~ '^[a-z0-9][a-z0-9-]{2,60}$'),
    constraint page_improver_tests_kind check (page_kind in ('card', 'card_set')),
    constraint page_improver_tests_field check (field in ('seo_title', 'seo_description')),
    constraint page_improver_tests_status check (status in ('RUNNING', 'KEPT', 'REVERTED')),
    constraint page_improver_tests_closed check (
        (status = 'RUNNING') = (closed_at is null) and (status = 'RUNNING') = (close_code is null)),
    constraint page_improver_tests_review check (review_after > started_on),
    constraint page_improver_tests_numbers check (jsonb_typeof(start_numbers) = 'object')
);
create index if not exists page_improver_tests_running on tcg.page_improver_tests (review_after) where status = 'RUNNING';

create table if not exists tcg.page_improver_test_pages (
    test_id bigint not null references tcg.page_improver_tests (id),
    handle text not null,
    role text not null,
    change_id bigint,
    primary key (test_id, handle),
    constraint page_improver_test_pages_handle check (handle ~ '^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$'),
    constraint page_improver_test_pages_role check (role in ('TREATED', 'HOLDOUT')),
    constraint page_improver_test_pages_change check ((role = 'TREATED') = (change_id is not null))
);
create unique index if not exists page_improver_test_pages_change_once
    on tcg.page_improver_test_pages (change_id) where change_id is not null;

create table if not exists tcg.page_improver_decisions (
    id bigint generated always as identity primary key,
    test_id bigint not null references tcg.page_improver_tests (id),
    decision text not null,
    code text not null,
    reason text not null,
    numbers jsonb not null,
    decided_by uuid not null,
    decided_at timestamptz not null default now(),
    constraint page_improver_decisions_decision check (decision in ('KEEP', 'REVERT', 'EXTEND')),
    constraint page_improver_decisions_code check (code in (
        'CLEAR_WIN', 'CLEAR_LOSS', 'NO_CLEAR_DIFFERENCE', 'NOT_ENOUGH_DATA', 'PAGES_GONE', 'SEARCH_DATA_STOPPED')),
    constraint page_improver_decisions_keep_is_a_win check ((decision = 'KEEP') = (code = 'CLEAR_WIN')),
    constraint page_improver_decisions_reason check (length(btrim(reason)) between 5 and 1000),
    constraint page_improver_decisions_numbers check (jsonb_typeof(numbers) = 'object')
);
create index if not exists page_improver_decisions_test on tcg.page_improver_decisions (test_id, id);

create table if not exists tcg.page_improver_passes (
    id bigint generated always as identity primary key,
    ran_at timestamptz not null default now(),
    ran_by uuid not null,
    report jsonb not null,
    constraint page_improver_passes_report check (jsonb_typeof(report) = 'object')
);

alter table tcg.page_improver_tests enable row level security;
alter table tcg.page_improver_tests force row level security;
alter table tcg.page_improver_test_pages enable row level security;
alter table tcg.page_improver_test_pages force row level security;
alter table tcg.page_improver_decisions enable row level security;
alter table tcg.page_improver_decisions force row level security;
alter table tcg.page_improver_passes enable row level security;
alter table tcg.page_improver_passes force row level security;
revoke all on tcg.page_improver_tests from public, anon, authenticated, service_role, tcg_api;
revoke all on tcg.page_improver_test_pages from public, anon, authenticated, service_role, tcg_api;
revoke all on tcg.page_improver_decisions from public, anon, authenticated, service_role, tcg_api;
revoke all on tcg.page_improver_passes from public, anon, authenticated, service_role, tcg_api;

-- Shared check (granted to no role): the caller is a platform admin and is the actor named.
create or replace function tcg_private.page_improver_require_actor(p_actor uuid)
returns void
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
begin
    if p_actor is null or tcg.current_user_id() is distinct from p_actor
       or not coalesce(tcg.is_platform_admin(), false) then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
end;
$function$;

-- Everything a pass reads: search figures per page for the last 28 days of data, recent changes on those
-- pages, running tests, results per variant, how many pages this loop changed in the last 7 days.
create or replace function tcg_private.page_improver_inputs(p_actor uuid, p_site text)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_first date;
    v_last date;
    v_result jsonb;
begin
    perform tcg_private.page_improver_require_actor(p_actor);
    if p_site is null or p_site !~ '^https://[a-z0-9.-]+$' then
        raise exception 'Invalid site address' using errcode = '22023';
    end if;
    select min(day), max(day) into v_first, v_last from tcg.search_console_rows where query = '';
    with seen as (
        select case when r.page like p_site || '/pages/card/%' then 'card' else 'card_set' end as kind,
               regexp_replace(r.page, '^https://[^/]+/pages/(card|set)/', '') as handle,
               r.clicks, r.impressions, r.position
          from tcg.search_console_rows r
         where r.query = '' and r.day > v_last - 28
           and (r.page like p_site || '/pages/card/%' or r.page like p_site || '/pages/set/%')
    ), pages as (
        select kind, handle, sum(clicks)::integer as clicks, sum(impressions)::integer as impressions,
               round(sum(position * impressions) filter (where position >= 1)
                     / nullif(sum(impressions) filter (where position >= 1), 0), 1) as position
          from seen
         where handle ~ '^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$'
         group by kind, handle
    ), changes as (
        select page_kind as kind, handle, field, status,
               greatest(made_at, case when status in ('REVERTED', 'SUPERSEDED') then closed_at end)::date as changed_on
          from tcg.seo_page_changes
         where status in ('ACTIVE', 'KEPT') or made_at > now() - interval '120 days'
            or closed_at > now() - interval '120 days'
    ), variants as (
        select variant,
               count(*) filter (where status = 'RUNNING')::integer as running,
               count(*) filter (where close_code = 'CLEAR_WIN')::integer as wins,
               count(*) filter (where close_code = 'CLEAR_LOSS')::integer as losses,
               count(*) filter (where close_code = 'NO_CLEAR_DIFFERENCE')::integer as no_difference,
               count(*) filter (where close_code in ('NOT_ENOUGH_DATA', 'PAGES_GONE', 'SEARCH_DATA_STOPPED'))::integer
                   as undecided
          from tcg.page_improver_tests group by variant
    )
    select jsonb_build_object(
        'today', current_date,
        'first_day', v_first,
        'last_day', v_last,
        'days_with_data', (select count(distinct day) from tcg.search_console_rows
                            where query = '' and day > v_last - 28),
        'pages_seen', (select count(*) from pages),
        'pages', coalesce((select jsonb_agg(to_jsonb(p) order by p.impressions desc, p.kind, p.handle)
                             from (select * from pages order by impressions desc, kind, handle limit 2000) p), '[]'),
        'changes', coalesce((select jsonb_agg(to_jsonb(c)) from changes c), '[]'),
        'running', coalesce((select jsonb_agg(jsonb_build_object(
                                 'id', t.id, 'variant', t.variant, 'kind', t.page_kind, 'field', t.field,
                                 'started_on', t.started_on, 'review_after', t.review_after,
                                 'extended', t.extended_at is not null) order by t.id)
                               from tcg.page_improver_tests t where t.status = 'RUNNING'), '[]'),
        'variants', coalesce((select jsonb_agg(to_jsonb(v) order by v.variant) from variants v), '[]'),
        'changed_last_7_days', (select count(*) from tcg.seo_page_changes
                                 where made_by = 'page-improver' and made_at > now() - interval '7 days'),
        'last_pass_at', (select max(ran_at) from tcg.page_improver_passes),
        'pass_due', not exists (select 1 from tcg.page_improver_passes where ran_at > now() - interval '7 days')
    ) into v_result;
    return v_result;
end;
$function$;

-- One running test's pages with their search totals in two windows of the same length.
-- "disturbed": another change was made to, or taken off, that page inside the windows.
create or replace function tcg_private.page_improver_figures(
    p_actor uuid, p_test_id bigint, p_site text,
    p_before_from date, p_before_to date, p_after_from date, p_after_to date)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_test tcg.page_improver_tests%rowtype;
begin
    perform tcg_private.page_improver_require_actor(p_actor);
    if p_site is null or p_site !~ '^https://[a-z0-9.-]+$' then
        raise exception 'Invalid site address' using errcode = '22023';
    end if;
    select * into v_test from tcg.page_improver_tests where id = p_test_id;
    if not found then
        raise exception 'Unknown test' using errcode = '22023';
    end if;
    if p_before_from is null or p_before_to is null or p_after_from is null or p_after_to is null
       or p_before_from > p_before_to or p_before_to - p_before_from <> p_after_to - p_after_from
       or p_before_to - p_before_from > 90
       or p_before_to >= v_test.started_on or p_after_from <= v_test.started_on then
        raise exception 'Windows must be the same length, one before the change and one after' using errcode = '22023';
    end if;
    return jsonb_build_object(
        'days_before', (select count(distinct day) from tcg.search_console_rows
                         where query = '' and day between p_before_from and p_before_to),
        'days_after', (select count(distinct day) from tcg.search_console_rows
                        where query = '' and day between p_after_from and p_after_to),
        'pages', coalesce((
            select jsonb_agg(jsonb_build_object(
                       'handle', m.handle, 'role', m.role, 'value', own.new_value,
                       'live', m.role = 'HOLDOUT' or coalesce(own.status = 'ACTIVE', false),
                       'disturbed', exists (
                           select 1 from tcg.seo_page_changes c
                            where c.page_kind = v_test.page_kind and c.handle = m.handle
                              and c.id is distinct from m.change_id
                              and (c.made_at::date between p_before_from and p_after_to
                                   or (c.status in ('REVERTED', 'SUPERSEDED')
                                       and c.closed_at::date between p_before_from and p_after_to))),
                       'before_clicks', f.before_clicks, 'before_impressions', f.before_impressions,
                       'after_clicks', f.after_clicks, 'after_impressions', f.after_impressions)
                   order by m.role, m.handle)
              from tcg.page_improver_test_pages m
              left join tcg.seo_page_changes own on own.id = m.change_id
              cross join lateral (
                  select coalesce(sum(r.clicks) filter (where r.day <= p_before_to), 0)::integer as before_clicks,
                         coalesce(sum(r.impressions) filter (where r.day <= p_before_to), 0)::integer as before_impressions,
                         coalesce(sum(r.clicks) filter (where r.day >= p_after_from), 0)::integer as after_clicks,
                         coalesce(sum(r.impressions) filter (where r.day >= p_after_from), 0)::integer as after_impressions
                    from tcg.search_console_rows r
                   where r.query = ''
                     and r.page = p_site || case v_test.page_kind when 'card' then '/pages/card/' else '/pages/set/' end
                                  || m.handle
                     and (r.day between p_before_from and p_before_to or r.day between p_after_from and p_after_to)) f
             where m.test_id = p_test_id), '[]'::jsonb));
end;
$function$;

-- Start one test: the treated pages' changes and the holdouts, all or nothing.
-- p_treated: [{"handle", "value", "previous"}]; p_holdouts: ["handle", ...].
create or replace function tcg_private.page_improver_start(
    p_actor uuid, p_variant text, p_kind text, p_field text, p_treated jsonb, p_holdouts jsonb,
    p_started_on date, p_review_after date, p_reason text, p_numbers jsonb)
returns bigint
language plpgsql
volatile
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_test bigint;
    v_change bigint;
    v_item jsonb;
    v_recent integer;
begin
    perform tcg_private.page_improver_require_actor(p_actor);
    if jsonb_typeof(p_treated) is distinct from 'array' or jsonb_typeof(p_holdouts) is distinct from 'array'
       or jsonb_typeof(coalesce(p_numbers, '{}'::jsonb)) <> 'object' then
        raise exception 'Invalid test' using errcode = '22023';
    end if;
    if jsonb_array_length(p_treated) not between 1 and 20 or jsonb_array_length(p_holdouts) not between 1 and 60 then
        raise exception 'A test needs 1 to 20 changed pages and 1 to 60 holdout pages' using errcode = '22023';
    end if;
    if p_started_on is null or abs(p_started_on - current_date) > 1
       or p_review_after is null or p_review_after not between p_started_on + 28 and p_started_on + 120 then
        raise exception 'Invalid test dates' using errcode = '22023';
    end if;
    if exists (select 1 from jsonb_array_elements(p_treated) t
                where t->>'handle' is null or t->>'value' is null
                   or length(btrim(t->>'value')) not between 20 and 340
                   -- A price is only ever the token the nightly page job fills, never a stored figure.
                   or replace(t->>'value', '{price:£0.00}', '') ~ '[£{}]')
       or exists (select 1 from jsonb_array_elements(p_holdouts) h where jsonb_typeof(h) <> 'string') then
        raise exception 'Invalid page or wording' using errcode = '22023';
    end if;
    if (select count(*) <> count(distinct handle) from (
            select t->>'handle' as handle from jsonb_array_elements(p_treated) t
            union all select h from jsonb_array_elements_text(p_holdouts) h) pages) then
        raise exception 'A page may appear once in a test' using errcode = '22023';
    end if;
    -- One start at a time, so the weekly ceiling and the checks below cannot be passed twice at once.
    perform pg_advisory_xact_lock(hashtextextended('tcg.page_improver_start', 0));
    select count(*) into v_recent from tcg.seo_page_changes
     where made_by = 'page-improver' and made_at > now() - interval '7 days';
    if v_recent + jsonb_array_length(p_treated) > 50 then
        raise exception 'Weekly ceiling of 50 changed pages reached' using errcode = '22023';
    end if;
    if exists (select 1 from tcg.seo_page_changes c
                where c.page_kind = p_kind
                  and (c.status = 'ACTIVE' or (c.status = 'KEPT' and c.field = p_field))
                  and c.handle in (select t->>'handle' from jsonb_array_elements(p_treated) t))
       or exists (select 1 from tcg.seo_page_changes c
                   where c.page_kind = p_kind and c.status = 'ACTIVE'
                     and c.handle in (select h from jsonb_array_elements_text(p_holdouts) h))
       or exists (select 1 from tcg.page_improver_test_pages m
                    join tcg.page_improver_tests t on t.id = m.test_id
                   where t.status = 'RUNNING' and t.page_kind = p_kind and m.role = 'HOLDOUT'
                     and m.handle in (select x->>'handle' from jsonb_array_elements(p_treated) x)) then
        raise exception 'A page already has a live change or is a holdout' using errcode = '23505';
    end if;
    insert into tcg.page_improver_tests (variant, page_kind, field, started_on, review_after, start_numbers, created_by)
    values (p_variant, p_kind, p_field, p_started_on, p_review_after, coalesce(p_numbers, '{}'::jsonb), p_actor)
    returning id into v_test;
    for v_item in select value from jsonb_array_elements(p_treated) loop
        insert into tcg.seo_page_changes (page_kind, handle, field, new_value, previous_value, reason, expected,
                                          made_by, review_after)
        values (p_kind, v_item->>'handle', p_field, btrim(v_item->>'value'), v_item->>'previous', btrim(p_reason),
                'More clicks per impression than the holdout pages (test ' || v_test || ')', 'page-improver',
                p_review_after)
        returning id into v_change;
        insert into tcg.page_improver_test_pages (test_id, handle, role, change_id)
        values (v_test, v_item->>'handle', 'TREATED', v_change);
    end loop;
    insert into tcg.page_improver_test_pages (test_id, handle, role)
    select v_test, h, 'HOLDOUT' from jsonb_array_elements_text(p_holdouts) h;
    return v_test;
end;
$function$;

-- Keep, revert or extend (once) a running test, recording the numbers. p_drop: treated pages to put back
-- even when the test is kept (gone, no longer indexable, or never showed the wording).
create or replace function tcg_private.page_improver_decide(
    p_actor uuid, p_test_id bigint, p_decision text, p_code text, p_reason text, p_numbers jsonb,
    p_drop text[], p_review_after date)
returns text
language plpgsql
volatile
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_test tcg.page_improver_tests%rowtype;
begin
    perform tcg_private.page_improver_require_actor(p_actor);
    if p_decision is null or p_decision not in ('KEEP', 'REVERT', 'EXTEND') or p_code is null then
        raise exception 'Invalid decision' using errcode = '22023';
    end if;
    select * into v_test from tcg.page_improver_tests where id = p_test_id for update;
    if not found then
        raise exception 'Unknown test' using errcode = '22023';
    end if;
    if v_test.status <> 'RUNNING' then
        return 'ALREADY_DECIDED';
    end if;
    if current_date < v_test.review_after then
        raise exception 'This test is not due for review yet' using errcode = '22023';
    end if;
    if p_decision = 'EXTEND' then
        if v_test.extended_at is not null then
            raise exception 'A test is extended once only' using errcode = '22023';
        end if;
        if p_review_after is null or p_review_after <= v_test.review_after
           or p_review_after > v_test.started_on + 120 then
            raise exception 'Invalid review date' using errcode = '22023';
        end if;
    end if;
    insert into tcg.page_improver_decisions (test_id, decision, code, reason, numbers, decided_by)
    values (p_test_id, p_decision, p_code, btrim(p_reason), p_numbers, p_actor);
    if p_decision = 'EXTEND' then
        update tcg.page_improver_tests set extended_at = now(), review_after = p_review_after where id = p_test_id;
        update tcg.seo_page_changes c set review_after = p_review_after
          from tcg.page_improver_test_pages m
         where m.test_id = p_test_id and c.id = m.change_id and c.status = 'ACTIVE' and c.made_by = 'page-improver';
        return 'EXTENDED';
    end if;
    -- Only this test's own changes that are still ACTIVE; one replaced or closed by hand is left alone.
    update tcg.seo_page_changes c
       set status = case when p_decision = 'KEEP' and not (c.handle = any (coalesce(p_drop, '{}')))
                         then 'KEPT' else 'REVERTED' end,
           closed_at = now(), close_reason = btrim(p_reason)
      from tcg.page_improver_test_pages m
     where m.test_id = p_test_id and c.id = m.change_id and c.status = 'ACTIVE' and c.made_by = 'page-improver';
    update tcg.page_improver_tests
       set status = case when p_decision = 'KEEP' then 'KEPT' else 'REVERTED' end,
           closed_at = now(), close_code = p_code
     where id = p_test_id;
    return case when p_decision = 'KEEP' then 'KEPT' else 'REVERTED' end;
end;
$function$;

-- Record that a weekly pass finished (the loop reads this, so a restart neither repeats nor skips a week).
create or replace function tcg_private.page_improver_pass_record(p_actor uuid, p_report jsonb)
returns bigint
language plpgsql
volatile
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_id bigint;
begin
    perform tcg_private.page_improver_require_actor(p_actor);
    if jsonb_typeof(p_report) is distinct from 'object' or length(p_report::text) > 200000 then
        raise exception 'Invalid pass report' using errcode = '22023';
    end if;
    insert into tcg.page_improver_passes (ran_by, report) values (p_actor, p_report) returning id into v_id;
    return v_id;
end;
$function$;

revoke all on function tcg_private.page_improver_require_actor(uuid) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.page_improver_inputs(uuid, text) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.page_improver_figures(uuid, bigint, text, date, date, date, date) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.page_improver_start(uuid, text, text, text, jsonb, jsonb, date, date, text, jsonb) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.page_improver_decide(uuid, bigint, text, text, text, jsonb, text[], date) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.page_improver_pass_record(uuid, jsonb) from public, anon, authenticated, service_role, tcg_api;

grant execute on function tcg_private.page_improver_inputs(uuid, text) to tcg_api;
grant execute on function tcg_private.page_improver_figures(uuid, bigint, text, date, date, date, date) to tcg_api;
grant execute on function tcg_private.page_improver_start(uuid, text, text, text, jsonb, jsonb, date, date, text, jsonb) to tcg_api;
grant execute on function tcg_private.page_improver_decide(uuid, bigint, text, text, text, jsonb, text[], date) to tcg_api;
grant execute on function tcg_private.page_improver_pass_record(uuid, jsonb) to tcg_api;

commit;
