-- Plan 31 engine 2 (13 Dec 2026): the wanted list.
--
-- A demand score per card printing, refreshed nightly by the API (card_demand.py) from signals that cost nothing:
--   * "Want this card" presses on store card pages (tcg.store_card_wants, 20261213190000);
--   * card-page views (new: tcg.store_card_views, recorded when a card page loads its boost.js extras);
--   * store searches that did not lead to a click (Shopify's own analytics, read by the API);
--   * store copies of the card that sold and were not replaced (tcg.shopify_inventory_links);
--   * the card's price movement (eBay asking history, and this table's own nightly price points).
-- Cards we do not hold, ranked by demand and price, are the wanted list: shown to sellers in the app, on a
-- public "Cards we want" list, and as a note at scan time. Nothing here is personal data: views, like wants,
-- are keyed by a daily hash of the connection (no email, no IP, no cookie).
--
-- All tables are private (browser roles cannot reach them). tcg_api only calls the fixed functions below.
-- Scores are derived data: the nightly run overwrites them in place and readers only see the latest run, so
-- nothing is ever deleted. Rollback: drop the functions and the three tables (they hold only derived counts).

begin;

-- Card-page views: one row per card, per visitor, per day.
create table if not exists tcg.store_card_views (
    id bigint generated always as identity primary key,
    card_handle text not null,
    visitor_key text not null,
    viewed_on date not null default current_date,
    created_at timestamptz not null default now(),
    constraint store_card_views_handle_format check (card_handle ~ '^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$'),
    constraint store_card_views_visitor_format check (visitor_key ~ '^[0-9a-f]{64}$')
);
create unique index if not exists store_card_views_once_a_day
    on tcg.store_card_views (card_handle, visitor_key, viewed_on);
create index if not exists store_card_views_by_visitor_day
    on tcg.store_card_views (visitor_key, viewed_on);
create index if not exists store_card_views_recent
    on tcg.store_card_views (viewed_on, card_handle);
alter table tcg.store_card_views enable row level security;
alter table tcg.store_card_views force row level security;
revoke all on tcg.store_card_views from public, anon, authenticated, service_role, tcg_api;

-- The scores: one row per card printing (provider|system|language|printing id), overwritten each night.
create table if not exists tcg.card_demand_scores (
    card_key text primary key,
    system_code text not null,
    language text not null,
    provider_id text not null,
    card_handle text,
    name text not null,
    card_number text,
    set_name text,
    catalogue_ids uuid[] not null default '{}',
    price_minor bigint,
    price_label text,
    in_stock boolean not null default false,
    wants integer not null default 0,
    views integer not null default 0,
    searches numeric(10, 2) not null default 0,
    sold_out integer not null default 0,
    price_change_pct numeric(8, 2),
    demand_score numeric(10, 2) not null default 0,
    rank_score numeric(12, 2) not null default 0,
    reasons jsonb not null default '[]'::jsonb,
    refreshed_at timestamptz not null default now(),
    constraint card_demand_scores_key_format check (card_key ~ '^[^|]+\|[^|]+\|[^|]+\|[^|]+$'),
    constraint card_demand_scores_counts check (wants >= 0 and views >= 0 and searches >= 0 and sold_out >= 0
                                                and demand_score >= 0 and rank_score >= 0)
);
create index if not exists card_demand_scores_catalogue_ids on tcg.card_demand_scores using gin (catalogue_ids);
create index if not exists card_demand_scores_rank on tcg.card_demand_scores (refreshed_at, rank_score desc);
alter table tcg.card_demand_scores enable row level security;
alter table tcg.card_demand_scores force row level security;
revoke all on tcg.card_demand_scores from public, anon, authenticated, service_role, tcg_api;

-- Nightly price per card, so price movement can be measured once a week of points exists.
create table if not exists tcg.card_demand_price_points (
    card_key text not null,
    day date not null,
    price_minor bigint not null check (price_minor > 0),
    primary key (card_key, day)
);
alter table tcg.card_demand_price_points enable row level security;
alter table tcg.card_demand_price_points force row level security;
revoke all on tcg.card_demand_price_points from public, anon, authenticated, service_role, tcg_api;

-- Record one view (idempotent per card, visitor and day; at most 300 cards a visitor a day).
create or replace function tcg_private.record_store_card_view(p_card_handle text, p_visitor_key text)
returns void
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_handle text := lower(btrim(coalesce(p_card_handle, '')));
    v_today_count integer;
begin
    if v_handle !~ '^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$'
       or coalesce(p_visitor_key, '') !~ '^[0-9a-f]{64}$' then
        raise exception 'Invalid card view' using errcode = '22023';
    end if;
    select count(*) into v_today_count
      from tcg.store_card_views
     where visitor_key = p_visitor_key and viewed_on = current_date;
    if v_today_count < 300 then
        insert into tcg.store_card_views (card_handle, visitor_key)
        values (v_handle, p_visitor_key)
        on conflict (card_handle, visitor_key, viewed_on) do nothing;
    end if;
end;
$function$;

-- Founders / the nightly job: wants and views per card page over the last p_days days.
create or replace function tcg_private.store_card_signal_counts(p_days integer default 30)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_days integer := least(greatest(coalesce(p_days, 30), 1), 365);
begin
    if not tcg.is_platform_admin() then
        raise exception 'Founders only' using errcode = '42501';
    end if;
    return jsonb_build_object(
        'wants', coalesce((select jsonb_object_agg(card_handle, n) from (
            select card_handle, count(*)::integer as n from tcg.store_card_wants
             where wanted_on > current_date - v_days group by card_handle) w), '{}'::jsonb),
        'views', coalesce((select jsonb_object_agg(card_handle, n) from (
            select card_handle, count(*)::integer as n from tcg.store_card_views
             where viewed_on > current_date - v_days group by card_handle) v), '{}'::jsonb));
end;
$function$;

-- Founders / the nightly job: each card's price on a day from p_from to p_to (the earliest one in that range).
create or replace function tcg_private.card_demand_past_prices(p_from date, p_to date)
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
    return coalesce((select jsonb_object_agg(card_key, price_minor) from (
        select distinct on (card_key) card_key, price_minor
          from tcg.card_demand_price_points
         where day between p_from and p_to
         order by card_key, day) p), '{}'::jsonb);
end;
$function$;

-- The nightly job: write every card's score and today's price point (upsert; never deletes).
create or replace function tcg_private.store_card_demand(p_rows jsonb, p_refreshed_at timestamptz)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_count integer;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Founders only' using errcode = '42501';
    end if;
    if jsonb_typeof(p_rows) is distinct from 'array' or p_refreshed_at is null then
        raise exception 'Invalid demand rows' using errcode = '22023';
    end if;

    insert into tcg.card_demand_scores as s (
        card_key, system_code, language, provider_id, card_handle, name, card_number, set_name, catalogue_ids,
        price_minor, price_label, in_stock, wants, views, searches, sold_out, price_change_pct,
        demand_score, rank_score, reasons, refreshed_at)
    select r.card_key, r.system_code, r.language, r.provider_id, r.card_handle, r.name, r.card_number, r.set_name,
           coalesce(r.catalogue_ids, '{}'), r.price_minor, r.price_label, coalesce(r.in_stock, false),
           coalesce(r.wants, 0), coalesce(r.views, 0), coalesce(r.searches, 0), coalesce(r.sold_out, 0),
           r.price_change_pct, coalesce(r.demand_score, 0), coalesce(r.rank_score, 0),
           coalesce(r.reasons, '[]'::jsonb), p_refreshed_at
      from jsonb_to_recordset(p_rows) as r(
           card_key text, system_code text, language text, provider_id text, card_handle text, name text,
           card_number text, set_name text, catalogue_ids uuid[], price_minor bigint, price_label text,
           in_stock boolean, wants integer, views integer, searches numeric, sold_out integer,
           price_change_pct numeric, demand_score numeric, rank_score numeric, reasons jsonb)
    on conflict (card_key) do update set
        system_code = excluded.system_code, language = excluded.language, provider_id = excluded.provider_id,
        card_handle = excluded.card_handle, name = excluded.name, card_number = excluded.card_number,
        set_name = excluded.set_name, catalogue_ids = excluded.catalogue_ids, price_minor = excluded.price_minor,
        price_label = excluded.price_label, in_stock = excluded.in_stock, wants = excluded.wants,
        views = excluded.views, searches = excluded.searches, sold_out = excluded.sold_out,
        price_change_pct = excluded.price_change_pct, demand_score = excluded.demand_score,
        rank_score = excluded.rank_score, reasons = excluded.reasons, refreshed_at = excluded.refreshed_at;
    get diagnostics v_count = row_count;

    insert into tcg.card_demand_price_points (card_key, day, price_minor)
    select r.card_key, (p_refreshed_at at time zone 'UTC')::date, r.price_minor
      from jsonb_to_recordset(p_rows) as r(card_key text, price_minor bigint)
     where r.price_minor > 0
    on conflict (card_key, day) do update set price_minor = excluded.price_minor;

    return v_count;
end;
$function$;

-- The wanted list: cards from the latest run that we do not hold, buyers want, and that sell for £1 or more.
create or replace function tcg_private.wanted_cards(p_limit integer default 50, p_offset integer default 0)
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    with latest as (select max(refreshed_at) as at from tcg.card_demand_scores),
    rows as (
        select s.* from tcg.card_demand_scores s, latest
         where s.refreshed_at >= latest.at - interval '1 hour'
           and not s.in_stock and s.demand_score > 0 and coalesce(s.price_minor, 0) >= 100
    )
    select jsonb_build_object(
        'refreshed_at', (select at from latest),
        'total', (select count(*) from rows),
        'cards', coalesce((select jsonb_agg(jsonb_build_object(
            'card_key', card_key, 'handle', card_handle, 'name', name, 'number', card_number,
            'set_name', set_name, 'language', language, 'price_minor', price_minor, 'price_label', price_label,
            'wants', wants, 'views', views, 'searches', searches, 'sold_out', sold_out,
            'price_change_pct', price_change_pct, 'demand_score', demand_score, 'reasons', reasons,
            'catalogue_id', catalogue_ids[1]) order by rank_score desc, card_key)
          from (select * from rows order by rank_score desc, card_key
                 limit least(greatest(coalesce(p_limit, 50), 1), 200)
                offset greatest(coalesce(p_offset, 0), 0)) t), '[]'::jsonb));
$function$;

-- Is this catalogue card on the wanted list? (the scan-time note). Null when it is not.
create or replace function tcg_private.wanted_for_catalogue(p_catalogue_id uuid)
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    select jsonb_build_object('card_key', s.card_key, 'name', s.name, 'number', s.card_number,
                              'price_minor', s.price_minor, 'price_label', s.price_label, 'wants', s.wants,
                              'views', s.views, 'searches', s.searches, 'sold_out', s.sold_out,
                              'demand_score', s.demand_score, 'reasons', s.reasons)
      from tcg.card_demand_scores s
     where p_catalogue_id = any (s.catalogue_ids)
       and s.refreshed_at >= (select max(refreshed_at) from tcg.card_demand_scores) - interval '1 hour'
       and not s.in_stock and s.demand_score > 0 and coalesce(s.price_minor, 0) >= 100
     order by s.rank_score desc
     limit 1;
$function$;

revoke all on function tcg_private.record_store_card_view(text, text) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.store_card_signal_counts(integer) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.card_demand_past_prices(date, date) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.store_card_demand(jsonb, timestamptz) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.wanted_cards(integer, integer) from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.wanted_for_catalogue(uuid) from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.record_store_card_view(text, text) to tcg_api;
grant execute on function tcg_private.store_card_signal_counts(integer) to tcg_api;
grant execute on function tcg_private.card_demand_past_prices(date, date) to tcg_api;
grant execute on function tcg_private.store_card_demand(jsonb, timestamptz) to tcg_api;
grant execute on function tcg_private.wanted_cards(integer, integer) to tcg_api;
grant execute on function tcg_private.wanted_for_catalogue(uuid) to tcg_api;

commit;
