-- Plan 31 (14 Dec 2026): the nightly card-pages pass resumes after a deploy instead of starting over.
--
-- The pass prices about 10,000 card printings and writes their Shopify pages; that takes longer than
-- the gap between deploys on a busy day, and every deploy restarts the API, so on 14 Dec no pass
-- finished. The pass now works a few sets at a time and records each finished set here; after a
-- restart it skips the sets already done today. Each set's price coverage is kept too, because the
-- monthly UK price index needs it for every set at the end of the pass.
--
-- One row per UTC day. Only set addresses, counts and the pass report are stored (no prices, stock,
-- owners or personal data). Private table: tcg_api may only call the three fixed functions below.
-- Rollback: drop the three functions and the table.

begin;

create table if not exists tcg.card_pages_progress (
    pass_on date primary key,
    done_sets text[] not null default '{}',
    coverage jsonb not null default '{}'::jsonb,
    started_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    finished_at timestamptz,
    report jsonb,
    constraint card_pages_progress_sets_bounded check (cardinality(done_sets) <= 5000),
    constraint card_pages_progress_coverage_object check (jsonb_typeof(coverage) = 'object')
);

alter table tcg.card_pages_progress enable row level security;
alter table tcg.card_pages_progress force row level security;
revoke all on tcg.card_pages_progress from public, anon, authenticated, service_role, tcg_api;

-- Today's progress: {"done": [set handles], "coverage": {...}, "finished_at": ts|null}. Reads only.
create or replace function tcg_private.card_pages_progress_get(p_on date)
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    select coalesce(
        (select jsonb_build_object('done', to_jsonb(p.done_sets), 'coverage', p.coverage,
                                   'finished_at', p.finished_at, 'started_at', p.started_at)
           from tcg.card_pages_progress p where p.pass_on = p_on),
        jsonb_build_object('done', '[]'::jsonb, 'coverage', '{}'::jsonb, 'finished_at', null, 'started_at', null));
$function$;

-- Record sets finished today (added to the list; their coverage merged in). Returns the count done.
create or replace function tcg_private.card_pages_progress_mark(p_on date, p_sets text[], p_coverage jsonb)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_done integer;
begin
    if p_on is null or p_on > current_date + 1 or p_on < current_date - 2
       or cardinality(coalesce(p_sets, '{}')) > 1000
       or jsonb_typeof(coalesce(p_coverage, '{}'::jsonb)) <> 'object' then
        raise exception 'Invalid card pages progress' using errcode = '22023';
    end if;
    insert into tcg.card_pages_progress as p (pass_on, done_sets, coverage)
    values (p_on, coalesce(p_sets, '{}'), coalesce(p_coverage, '{}'::jsonb))
    on conflict (pass_on) do update
       set done_sets = (select array(select distinct x from unnest(p.done_sets || excluded.done_sets) x order by x)),
           coverage = p.coverage || excluded.coverage,
           updated_at = now()
    returning cardinality(done_sets) into v_done;
    return v_done;
end;
$function$;

-- Mark today's pass finished, with its counts.
create or replace function tcg_private.card_pages_progress_finish(p_on date, p_report jsonb)
returns void
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
begin
    if p_on is null or p_on > current_date + 1 or p_on < current_date - 2
       or jsonb_typeof(coalesce(p_report, '{}'::jsonb)) <> 'object' then
        raise exception 'Invalid card pages progress' using errcode = '22023';
    end if;
    insert into tcg.card_pages_progress as p (pass_on, finished_at, report)
    values (p_on, now(), p_report)
    on conflict (pass_on) do update set finished_at = now(), report = excluded.report, updated_at = now();
end;
$function$;

revoke all on function tcg_private.card_pages_progress_get(date)
    from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.card_pages_progress_mark(date, text[], jsonb)
    from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.card_pages_progress_finish(date, jsonb)
    from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.card_pages_progress_get(date) to tcg_api;
grant execute on function tcg_private.card_pages_progress_mark(date, text[], jsonb) to tcg_api;
grant execute on function tcg_private.card_pages_progress_finish(date, jsonb) to tcg_api;

commit;
