-- One stored "price shown" per catalogue browse row (19 Dec 2026). NOT APPLIED.
--
-- Owner decision: a category, game or set lists the highest value first. For the card library
-- held in the database (Pokemon, One Piece, Dragon Ball, Naruto, sealed) the value order was
-- slow (4.8 s for One Piece on production, 19 Dec 2026: every printing is priced before the
-- page is cut) and ordered by the stored guide, while the row can show a different figure chosen
-- after the page is read (a UK asking average, a shared alias price, a dated last-known amount).
--
--   tcg.catalogue_shown_prices      one row per browse row of the trading-card library (the key
--                                   the browser uses: r:, s: or c:), with the figure that row
--                                   shows, in GBP pence, or NULL when it shows no figure. The
--                                   figure is computed by backend/app/catalogue_shown_prices.py
--                                   through the same functions the browser uses to choose it;
--                                   no price rule lives here. shown_source is a short internal
--                                   code for audit (never sent to a screen). Filter columns are
--                                   the browser's own (system, language, set, product type,
--                                   provider), copied from the row when it was computed.
--   tcg.catalogue_shown_price_runs  one receipt per pass of the fill job.
--
-- Derived display data, rebuilt by every sweep (upsert, then rows the sweep did not see are
-- deleted). Nothing here is a market observation, a store price, a listing price or a settlement
-- input; the observations stay in their own tables.
-- Private tables: RLS forced; tcg_api reads when signed in and writes only as platform admin.
--
-- Rollback (no other object refers to these tables):
--   begin;
--   drop table if exists tcg.catalogue_shown_prices;
--   drop table if exists tcg.catalogue_shown_price_runs;
--   commit;

begin;

create table if not exists tcg.catalogue_shown_price_runs (
 id uuid primary key,
 sweep_id uuid not null,
 actor_user_id uuid not null,
 started_at timestamptz not null,
 finished_at timestamptz not null default clock_timestamp(),
 status text not null check(status in ('COMPLETE','PARTIAL','FAILED')),
 report jsonb not null check(jsonb_typeof(report)='object' and octet_length(report::text)<=65536)
);
create index if not exists catalogue_shown_price_runs_latest
 on tcg.catalogue_shown_price_runs(started_at desc);

create table if not exists tcg.catalogue_shown_prices (
 key text primary key check(key ~ '^(r:[0-9a-f]{32}|s:[0-9a-f]{32}|c:[0-9a-f-]{36})$'),
 system_code text not null,
 language text not null,
 set_id text,
 product_type text not null check(product_type in ('CARD','SEALED')),
 provider text not null default '',
 provider_id text not null default '',
 catalogue_id uuid,
 source_kind text not null check(source_kind in ('REFERENCE','SEALED_REFERENCE','CATALOGUE')),
 sort_name text not null,
 shown_value_minor bigint check(shown_value_minor>0 and shown_value_minor<1000000000),
 shown_source text check(shown_source ~ '^[A-Z_]{1,32}$'),
 sweep_id uuid not null,
 computed_at timestamptz not null,
 expires_at timestamptz not null,
 check((shown_value_minor is null)=(shown_source is null)),
 check(expires_at>computed_at and expires_at<=computed_at+interval '3 days'),
 check(source_kind<>'CATALOGUE' or catalogue_id is not null)
);
-- Value order of one game: priced rows by value, then key (both directions read this index).
create index if not exists catalogue_shown_prices_value
 on tcg.catalogue_shown_prices(system_code,shown_value_minor,key) where shown_value_minor is not null;
-- The unpriced rows that follow, in the browser's name order.
create index if not exists catalogue_shown_prices_unpriced
 on tcg.catalogue_shown_prices(system_code,sort_name,key) where shown_value_minor is null;
-- One set (the set page also sends language and provider; a set has at most a few thousand rows).
create index if not exists catalogue_shown_prices_set
 on tcg.catalogue_shown_prices(system_code,set_id);
-- Rows a finished sweep did not see.
create index if not exists catalogue_shown_prices_sweep
 on tcg.catalogue_shown_prices(sweep_id);

alter table tcg.catalogue_shown_price_runs enable row level security;
alter table tcg.catalogue_shown_price_runs force row level security;
alter table tcg.catalogue_shown_prices enable row level security;
alter table tcg.catalogue_shown_prices force row level security;

drop policy if exists catalogue_shown_price_runs_postgres on tcg.catalogue_shown_price_runs;
create policy catalogue_shown_price_runs_postgres on tcg.catalogue_shown_price_runs
 for all to postgres using(true) with check(true);
drop policy if exists catalogue_shown_prices_postgres on tcg.catalogue_shown_prices;
create policy catalogue_shown_prices_postgres on tcg.catalogue_shown_prices
 for all to postgres using(true) with check(true);

-- Browsing reads the latest receipt to know whether the table is ready.
drop policy if exists catalogue_shown_price_runs_read on tcg.catalogue_shown_price_runs;
create policy catalogue_shown_price_runs_read on tcg.catalogue_shown_price_runs
 for select to tcg_api using((select tcg.current_user_id()) is not null);
drop policy if exists catalogue_shown_price_runs_insert on tcg.catalogue_shown_price_runs;
create policy catalogue_shown_price_runs_insert on tcg.catalogue_shown_price_runs
 for insert to tcg_api with check((select tcg.is_platform_admin())
   and actor_user_id=(select tcg.current_user_id()));

drop policy if exists catalogue_shown_prices_read on tcg.catalogue_shown_prices;
create policy catalogue_shown_prices_read on tcg.catalogue_shown_prices
 for select to tcg_api using((select tcg.current_user_id()) is not null);
drop policy if exists catalogue_shown_prices_insert on tcg.catalogue_shown_prices;
create policy catalogue_shown_prices_insert on tcg.catalogue_shown_prices
 for insert to tcg_api with check((select tcg.is_platform_admin()));
drop policy if exists catalogue_shown_prices_update on tcg.catalogue_shown_prices;
create policy catalogue_shown_prices_update on tcg.catalogue_shown_prices
 for update to tcg_api using((select tcg.is_platform_admin()))
 with check((select tcg.is_platform_admin()));
drop policy if exists catalogue_shown_prices_delete on tcg.catalogue_shown_prices;
create policy catalogue_shown_prices_delete on tcg.catalogue_shown_prices
 for delete to tcg_api using((select tcg.is_platform_admin()));

revoke all on tcg.catalogue_shown_price_runs,tcg.catalogue_shown_prices
 from public,anon,authenticated,service_role,tcg_api;
grant select,insert on tcg.catalogue_shown_price_runs to tcg_api;
grant select,insert,update,delete on tcg.catalogue_shown_prices to tcg_api;

comment on table tcg.catalogue_shown_prices is
 'The figure each trading-card browse row shows, stored only to order "highest value first". Display data, rebuilt by each sweep: never a market observation, inventory value, Store Price, listing price or settlement authority.';
comment on table tcg.catalogue_shown_price_runs is
 'One receipt per pass of the catalogue shown-price fill (catalogue_shown_prices.py).';

commit;
