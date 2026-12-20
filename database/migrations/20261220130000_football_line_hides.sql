-- Football product lines hidden as outside the UK scope (owner decision 20 Dec 2026:
-- "fix duplicates and hide non-UK product"). NOT APPLIED by its author.
--
-- Approved categories: MLS, K League, NWSL, Copa America / CONMEBOL, Panini Instant
-- (backend/app/football_line_hides.py, explicit name rules, tested). This file seeds NOTHING:
-- hide rows are written by a platform admin through the founder route
-- POST /api/v1/founder/football-checklist/line-hides/apply (dry run first, confirm word), so each
-- hide has its own audit trail (who, when, why, how many rows at the time).
--
-- Nothing is deleted, ever: a hide is restored by setting restored_at (and restored_by); hiding the
-- same line again afterwards adds a new row. The staged checklist, the sweep state, the listing
-- observations and the prices are not touched by any of this. Publishing leaves a hidden line out
-- only while TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED is on (default off).
--
-- A line with a seller's card linked to it (tcg_private.r2_first_catalogue_links, which is what a
-- seller add creates) or with inventory on such a card is refused by the put function itself.
--
-- RLS forced; tcg_api has no table privilege, only EXECUTE on the four functions below
-- (active list: any signed-in user, public product-line facts only; put / restore / holdings:
-- platform admin). Idempotent: safe to run twice.
--
-- Rollback (drops only what this file creates; nothing else refers to it):
--   begin;
--   drop function if exists tcg_private.football_line_hide_restore(text,text,text);
--   drop function if exists tcg_private.football_line_hide_put(text,text,text,text,integer);
--   drop function if exists tcg_private.football_line_holdings(jsonb);
--   drop function if exists tcg_private.football_line_hides_active();
--   drop table if exists tcg_private.football_line_hides;
--   commit;
-- Turning TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED off (and letting the job republish) shows the
-- lines again without touching this table.

begin;

create table if not exists tcg_private.football_line_hides (
    hide_id uuid primary key default gen_random_uuid(),
    season text not null check (season ~ '^[0-9]{4}(-[0-9]{2})?$'),
    line_slug text not null check (line_slug ~ '^[a-z0-9.\-]{1,160}$'),
    category text not null check (category in ('MLS', 'K_LEAGUE', 'NWSL', 'COPA_AMERICA', 'PANINI_INSTANT')),
    reason text not null check (length(reason) between 1 and 200),
    rows_at_hide integer not null check (rows_at_hide >= 0),
    hidden_at timestamptz not null default now(),
    hidden_by uuid not null,
    restored_at timestamptz,
    restored_by uuid,
    restore_note text check (restore_note is null or length(restore_note) <= 200),
    check ((restored_at is null) = (restored_by is null))
);
-- At most one active hide per line.
create unique index if not exists football_line_hides_active_line
    on tcg_private.football_line_hides (season, line_slug) where restored_at is null;

comment on table tcg_private.football_line_hides is
    'Football product lines hidden from the published catalogue as non-UK product (owner, 20 Dec 2026). Restore by setting restored_at; never deleted.';

alter table tcg_private.football_line_hides enable row level security;
alter table tcg_private.football_line_hides force row level security;
revoke all on tcg_private.football_line_hides from public, anon, authenticated, service_role, tcg_api;

-- Active hides (public product-line facts: which lines are not shown and why).
create or replace function tcg_private.football_line_hides_active()
returns jsonb
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    return coalesce((select jsonb_agg(jsonb_build_object(
                         'season', h.season, 'line_slug', h.line_slug, 'category', h.category,
                         'reason', h.reason, 'rows_at_hide', h.rows_at_hide, 'hidden_at', h.hidden_at)
                         order by h.season, h.line_slug)
                       from tcg_private.football_line_hides h
                      where h.restored_at is null), '[]'::jsonb);
end;
$function$;

-- Seller links / stock on the cards of each given line: [{season, line_slug, holdings}].
create or replace function tcg_private.football_line_holdings(p_lines jsonb)
returns jsonb
language plpgsql stable security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    if jsonb_typeof(p_lines) <> 'array' then
        raise exception 'Invalid line list' using errcode = '22023';
    end if;
    return coalesce((
        select jsonb_agg(jsonb_build_object('season', x.season, 'line_slug', x.line_slug,
               'holdings', (
                   select count(*) from tcg_private.r2_first_catalogue_links k
                    where k.provider = 'sportscardchecklist' and k.system_code = 'SPORTS_CARDS'
                      and k.provider_id in (
                          select 'sportscardchecklist:' || (c ->> 'checklist_id')
                            from tcg_private.football_checklist_lines l,
                                 jsonb_array_elements(l.line -> 'subsets') s,
                                 jsonb_array_elements(s -> 'cards') c
                           where l.season = x.season and l.line_slug = x.line_slug))
               + (select count(*) from tcg.inventory_items i
                    join tcg_private.r2_first_catalogue_links k on k.catalogue_id = i.catalogue_id
                   where k.provider = 'sportscardchecklist' and k.system_code = 'SPORTS_CARDS'
                     and k.provider_id in (
                          select 'sportscardchecklist:' || (c ->> 'checklist_id')
                            from tcg_private.football_checklist_lines l,
                                 jsonb_array_elements(l.line -> 'subsets') s,
                                 jsonb_array_elements(s -> 'cards') c
                           where l.season = x.season and l.line_slug = x.line_slug))))
          from jsonb_to_recordset(p_lines) as x(season text, line_slug text)), '[]'::jsonb);
end;
$function$;

-- Hide one line (platform admin). An active hide is left as it is ('UNCHANGED').
create or replace function tcg_private.football_line_hide_put(
    p_season text, p_line_slug text, p_category text, p_reason text, p_rows integer)
returns text
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
declare
    v_held jsonb;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    if not exists (select 1 from tcg_private.football_checklist_lines
                    where season = p_season and line_slug = p_line_slug) then
        raise exception 'Unknown football line' using errcode = '22023';
    end if;
    v_held := tcg_private.football_line_holdings(
        jsonb_build_array(jsonb_build_object('season', p_season, 'line_slug', p_line_slug)));
    if coalesce((v_held -> 0 ->> 'holdings')::integer, 0) > 0 then
        raise exception 'A seller holds a card of this line' using errcode = '22023';
    end if;
    if exists (select 1 from tcg_private.football_line_hides
                where season = p_season and line_slug = p_line_slug and restored_at is null) then
        return 'UNCHANGED';
    end if;
    insert into tcg_private.football_line_hides (season, line_slug, category, reason, rows_at_hide, hidden_by)
    values (p_season, p_line_slug, p_category, p_reason, greatest(coalesce(p_rows, 0), 0), tcg.current_user_id());
    return 'HIDDEN';
end;
$function$;

-- Restore one line (platform admin): the hide row stays, with who restored it and when.
create or replace function tcg_private.football_line_hide_restore(p_season text, p_line_slug text, p_note text)
returns boolean
language plpgsql security definer
set search_path = pg_catalog, tcg, tcg_private
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    update tcg_private.football_line_hides
       set restored_at = now(), restored_by = tcg.current_user_id(), restore_note = left(p_note, 200)
     where season = p_season and line_slug = p_line_slug and restored_at is null;
    return found;
end;
$function$;

do $grants$
declare
    f text;
begin
    foreach f in array array[
        'tcg_private.football_line_hides_active()',
        'tcg_private.football_line_holdings(jsonb)',
        'tcg_private.football_line_hide_put(text, text, text, text, integer)',
        'tcg_private.football_line_hide_restore(text, text, text)'
    ] loop
        execute format('revoke all on function %s from public, anon, authenticated, service_role', f);
        execute format('grant execute on function %s to tcg_api', f);
    end loop;
end
$grants$;

commit;
