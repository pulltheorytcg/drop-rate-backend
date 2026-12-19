-- Funko Pop! product list and UK asking prices built from UK eBay listings (19 Dec 2026).
-- NOT APPLIED. Written by backend/app/figure_market.py only when TCG_FIGURE_MARKET_ENABLED and
-- TCG_ASKING_NO_CARDMARKET_FEED_ENABLED are both on; until this is applied the pass reports
-- MIGRATION_MISSING and makes no eBay call.
--
-- Four private tables, RLS forced; tcg_api reads when signed in and writes only as platform admin
-- inside an active admin asking run on the SAME ledger (tcg.reference_asking_runs), so the daily
-- eBay ceiling and its trigger apply unchanged.
--
--  figure_market_products       one row per exact variant (box number + variant marks + exclusive
--                               sticker + character + franchise) that 3 sellers' item specifics
--                               agreed on. Identity columns never change after insert.
--  figure_market_observations   append-only: every accepted live listing of a swept box number,
--                               with the product it is exactly (or null). Raw material for the
--                               Drop Rate price model. Seller names are stored only as a hash.
--  figure_market_price_history  append-only asking estimates (3+ listings, 3+ distinct sellers).
--  figure_market_prices         the current estimate per product; must equal a history row.
--
-- Asking prices only: never sold values, inventory prices, Store Prices or settlement authority.
--
-- Rollback (no other object depends on these):
--   begin;
--   drop table if exists tcg.figure_market_prices;
--   drop table if exists tcg.figure_market_price_history;
--   drop table if exists tcg.figure_market_observations;
--   drop table if exists tcg.figure_market_products;
--   drop function if exists tcg.guard_figure_market_price();
--   drop function if exists tcg.guard_figure_market_append_only();
--   drop function if exists tcg.guard_figure_market_product();
--   commit;

begin;

create table if not exists tcg.figure_market_products (
 product_id text primary key check(length(product_id) between 12 and 200 and product_id like 'funko-pop:%'),
 manufacturer text not null check(manufacturer='Funko'),
 product_line text not null check(product_line='Pop!'),
 box_number text not null check(box_number ~ '^[1-9][0-9]{0,3}$'),
 franchise text not null check(length(btrim(franchise)) between 1 and 120),
 character text not null check(length(btrim(character)) between 1 and 140),
 facets text[] not null default '{}',
 exclusive text check(exclusive is null or length(btrim(exclusive)) between 1 and 80),
 variant_label text not null check(length(variant_label) between 1 and 200),
 name text not null check(length(name) between 1 and 400),
 gtin text check(gtin is null or gtin ~ '^[0-9]{12,14}$'),
 gtin_shared boolean not null default false,
 epid text check(epid is null or epid ~ '^[0-9]{1,20}$'),
 seller_count integer not null check(seller_count>=3),
 status text not null default 'ADMITTED' check(status in ('ADMITTED','HELD')),
 admitted_run_id uuid not null references tcg.reference_asking_runs(id),
 admitted_at timestamptz not null default clock_timestamp(),
 last_seen_at timestamptz not null
);
create index if not exists figure_market_products_box on tcg.figure_market_products(box_number);
create index if not exists figure_market_products_gtin on tcg.figure_market_products(gtin) where gtin is not null;

create table if not exists tcg.figure_market_observations (
 observation_id uuid primary key default gen_random_uuid(),
 run_id uuid not null references tcg.reference_asking_runs(id),
 actor_user_id uuid not null,
 product_id text references tcg.figure_market_products(product_id),
 box_number text not null check(box_number ~ '^[1-9][0-9]{0,3}$'),
 facets text[] not null default '{}',
 exclusive text,
 item_id text not null check(length(item_id) between 1 and 64),
 seller_hash text not null check(seller_hash ~ '^[0-9a-f]{64}$'),
 price_gbp_minor bigint not null check(price_gbp_minor>0),
 shipping_gbp_minor bigint not null check(shipping_gbp_minor>=0),
 delivered_gbp_minor bigint not null check(delivered_gbp_minor=price_gbp_minor+shipping_gbp_minor),
 is_new boolean not null,
 acquisition text not null check(acquisition in ('SEARCH_SUMMARY','GET_ITEM')),
 title text not null check(length(title) between 1 and 120),
 image_url text check(image_url is null or image_url like 'https://i.ebayimg.com/images/g/%'),
 observed_at timestamptz not null,
 recorded_at timestamptz not null default clock_timestamp()
);
create index if not exists figure_market_observations_product
 on tcg.figure_market_observations(product_id,observed_at desc) where product_id is not null;
create index if not exists figure_market_observations_box
 on tcg.figure_market_observations(box_number,observed_at desc);
create index if not exists figure_market_observations_run on tcg.figure_market_observations(run_id);

create table if not exists tcg.figure_market_price_history (
 snapshot_id uuid primary key default gen_random_uuid(),
 run_id uuid not null references tcg.reference_asking_runs(id),
 actor_user_id uuid not null,
 product_id text not null references tcg.figure_market_products(product_id),
 estimate_minor bigint not null check(estimate_minor>0),
 estimate_low_minor bigint not null check(estimate_low_minor>0 and estimate_low_minor<=estimate_minor),
 estimate_high_minor bigint not null check(estimate_high_minor>=estimate_minor),
 currency text not null default 'GBP' check(currency='GBP'),
 listing_count integer not null check(listing_count>=3),
 seller_count integer not null check(seller_count>=3 and seller_count<=listing_count),
 observed_at timestamptz not null,
 checked_at timestamptz not null,
 expires_at timestamptz not null,
 method_version text not null check(method_version='EBAY_UK_NEW_BOXED_ASK_V1'),
 evidence jsonb not null,
 recorded_at timestamptz not null default clock_timestamp(),
 check(checked_at>=observed_at and expires_at>checked_at and expires_at<=observed_at+interval '3 days'),
 constraint figure_market_price_history_evidence_shape check((
   jsonb_typeof(evidence)='object' and octet_length(evidence::text)<=32768
   and evidence->>'source'='EBAY_OFFICIAL_BROWSE'
   and evidence->>'shipping_basis'='ITEM_PLUS_SHIPPING'
   and evidence->>'condition_basis'='NEW_IN_BOX'
   and evidence->>'product_id'=product_id
   and evidence->'physical_valuation_eligible'='false'::jsonb
 ) is true)
);
create index if not exists figure_market_price_history_timeline
 on tcg.figure_market_price_history(product_id,observed_at desc);

create table if not exists tcg.figure_market_prices (
 product_id text primary key references tcg.figure_market_products(product_id),
 snapshot_id uuid not null references tcg.figure_market_price_history(snapshot_id),
 estimate_minor bigint not null check(estimate_minor>0),
 estimate_low_minor bigint not null,
 estimate_high_minor bigint not null check(estimate_high_minor>=estimate_minor),
 currency text not null default 'GBP' check(currency='GBP'),
 listing_count integer not null check(listing_count>=3),
 seller_count integer not null check(seller_count>=3 and seller_count<=listing_count),
 observed_at timestamptz not null,
 checked_at timestamptz not null,
 expires_at timestamptz not null,
 method_version text not null check(method_version='EBAY_UK_NEW_BOXED_ASK_V1'),
 evidence jsonb not null
);
create index if not exists figure_market_prices_expiry on tcg.figure_market_prices(expires_at);

-- Observations and price history: insert only, by a platform admin, inside that admin's RUNNING
-- asking run that has already reserved at least one call.
create or replace function tcg.guard_figure_market_append_only() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
 if TG_OP<>'INSERT' then
   raise exception 'FIGURE_MARKET_HISTORY_IS_APPEND_ONLY' using errcode='42501';
 end if;
 if not coalesce(tcg.is_platform_admin(),false)
    or new.actor_user_id is distinct from tcg.current_user_id()
    or not exists(select 1 from tcg.reference_asking_runs r where r.id=new.run_id
        and r.actor_user_id=new.actor_user_id and r.status='RUNNING' and r.requests>0) then
   raise exception 'FIGURE_MARKET_ACTIVE_ADMIN_RUN_REQUIRED' using errcode='42501';
 end if;
 if new.observed_at>clock_timestamp() then
   raise exception 'FIGURE_MARKET_OBSERVATION_IS_IN_FUTURE';
 end if;
 new.recorded_at:=clock_timestamp();
 return new;
end;$$;
revoke all on function tcg.guard_figure_market_append_only() from public,anon,authenticated,tcg_api;
drop trigger if exists figure_market_observations_guard on tcg.figure_market_observations;
create trigger figure_market_observations_guard before insert or update or delete
 on tcg.figure_market_observations for each row execute function tcg.guard_figure_market_append_only();
drop trigger if exists figure_market_price_history_guard on tcg.figure_market_price_history;
create trigger figure_market_price_history_guard before insert or update or delete
 on tcg.figure_market_price_history for each row execute function tcg.guard_figure_market_append_only();

-- Products: never deleted; what the product IS never changes after insert.
create or replace function tcg.guard_figure_market_product() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
 if TG_OP='DELETE' then
   raise exception 'FIGURE_MARKET_PRODUCTS_ARE_NOT_DELETED' using errcode='42501';
 end if;
 if not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'FIGURE_MARKET_ADMIN_REQUIRED' using errcode='42501';
 end if;
 if TG_OP='UPDATE' and (new.product_id,new.manufacturer,new.product_line,new.box_number,new.franchise,
     new.character,new.facets,new.exclusive,new.variant_label,new.name,new.admitted_run_id,new.admitted_at)
    is distinct from (old.product_id,old.manufacturer,old.product_line,old.box_number,old.franchise,
     old.character,old.facets,old.exclusive,old.variant_label,old.name,old.admitted_run_id,old.admitted_at) then
   raise exception 'FIGURE_MARKET_PRODUCT_IDENTITY_IS_FIXED' using errcode='42501';
 end if;
 if TG_OP='UPDATE' and old.gtin is not null and new.gtin is distinct from old.gtin then
   raise exception 'FIGURE_MARKET_PRODUCT_IDENTITY_IS_FIXED' using errcode='42501';
 end if;
 return new;
end;$$;
revoke all on function tcg.guard_figure_market_product() from public,anon,authenticated,tcg_api;
drop trigger if exists figure_market_products_guard on tcg.figure_market_products;
create trigger figure_market_products_guard before insert or update or delete
 on tcg.figure_market_products for each row execute function tcg.guard_figure_market_product();

-- Current price: must be a copy of a history row of the same product; never deleted; never older.
create or replace function tcg.guard_figure_market_price() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
 if TG_OP='DELETE' then
   raise exception 'FIGURE_MARKET_PRICES_ARE_NOT_DELETED' using errcode='42501';
 end if;
 if not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'FIGURE_MARKET_ADMIN_REQUIRED' using errcode='42501';
 end if;
 if not exists(select 1 from tcg.figure_market_price_history h where h.snapshot_id=new.snapshot_id
     and h.product_id=new.product_id and h.estimate_minor=new.estimate_minor
     and h.estimate_low_minor=new.estimate_low_minor and h.estimate_high_minor=new.estimate_high_minor
     and h.listing_count=new.listing_count and h.seller_count=new.seller_count
     and h.observed_at=new.observed_at and h.checked_at=new.checked_at and h.expires_at=new.expires_at
     and h.method_version=new.method_version and h.evidence=new.evidence) then
   raise exception 'FIGURE_MARKET_PRICE_MUST_EQUAL_ITS_HISTORY_ROW' using errcode='42501';
 end if;
 if TG_OP='UPDATE' and (new.product_id<>old.product_id or new.observed_at<old.observed_at) then
   raise exception 'FIGURE_MARKET_PRICE_CANNOT_GO_BACK' using errcode='42501';
 end if;
 return new;
end;$$;
revoke all on function tcg.guard_figure_market_price() from public,anon,authenticated,tcg_api;
drop trigger if exists figure_market_prices_guard on tcg.figure_market_prices;
create trigger figure_market_prices_guard before insert or update or delete
 on tcg.figure_market_prices for each row execute function tcg.guard_figure_market_price();

alter table tcg.figure_market_products enable row level security;
alter table tcg.figure_market_products force row level security;
alter table tcg.figure_market_observations enable row level security;
alter table tcg.figure_market_observations force row level security;
alter table tcg.figure_market_price_history enable row level security;
alter table tcg.figure_market_price_history force row level security;
alter table tcg.figure_market_prices enable row level security;
alter table tcg.figure_market_prices force row level security;

do $$
declare t text;
begin
 foreach t in array array['figure_market_products','figure_market_observations',
                          'figure_market_price_history','figure_market_prices'] loop
   execute format('drop policy if exists %I on tcg.%I', t||'_postgres', t);
   execute format('create policy %I on tcg.%I for all to postgres using(true) with check(true)', t||'_postgres', t);
   execute format('drop policy if exists %I on tcg.%I', t||'_read', t);
   execute format('create policy %I on tcg.%I for select to tcg_api using((select tcg.current_user_id()) is not null)',
                  t||'_read', t);
   execute format('drop policy if exists %I on tcg.%I', t||'_insert', t);
   execute format('create policy %I on tcg.%I for insert to tcg_api with check((select tcg.is_platform_admin()))',
                  t||'_insert', t);
 end loop;
end $$;
drop policy if exists figure_market_products_update on tcg.figure_market_products;
create policy figure_market_products_update on tcg.figure_market_products
 for update to tcg_api using((select tcg.is_platform_admin())) with check((select tcg.is_platform_admin()));
drop policy if exists figure_market_prices_update on tcg.figure_market_prices;
create policy figure_market_prices_update on tcg.figure_market_prices
 for update to tcg_api using((select tcg.is_platform_admin())) with check((select tcg.is_platform_admin()));

revoke all on tcg.figure_market_products,tcg.figure_market_observations,
 tcg.figure_market_price_history,tcg.figure_market_prices
 from public,anon,authenticated,service_role,tcg_api;
grant select,insert,update on tcg.figure_market_products to tcg_api;
grant select,insert on tcg.figure_market_observations to tcg_api;
grant select,insert on tcg.figure_market_price_history to tcg_api;
grant select,insert,update on tcg.figure_market_prices to tcg_api;

comment on table tcg.figure_market_products is
 'Funko Pop! exact variants admitted from UK eBay listings (3 agreeing sellers). Reference identity only: not inventory, not ownership.';
comment on table tcg.figure_market_observations is
 'Append-only accepted UK eBay asking listings per swept Funko box number. Asking, never sold. Seller names hashed.';
comment on table tcg.figure_market_prices is
 'Current GBP UK eBay asking estimate per exact Funko Pop! variant, new in box; never a sold value, Store Price or settlement authority.';

commit;
