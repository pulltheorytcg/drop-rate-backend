-- NO_CARDMARKET asking feed (14 Dec 2026): a home for UK eBay asking prices of catalogue-only
-- products (sports cards and figures). NOT APPLIED; nothing writes these tables yet.
--
-- Naruto references are priced through tcg.reference_asking_prices like every other card game.
-- Sports cards and figures have no tcg.reference_cards row: their identity lives in
-- tcg.catalogue_product_profiles.attributes (sports_card / figure_details), and
-- tcg.reference_asking_history / reference_asking_prices both carry a foreign key to
-- tcg.reference_cards, so a price for them cannot be stored there. These two tables mirror the
-- reference pair column for column, keyed by catalogue_id instead of the reference key, with the
-- same rules: history is append-only and written only inside an active admin asking run (the SAME
-- tcg.reference_asking_runs ledger, so the 4,500-call daily ceiling and its trigger still apply);
-- the cache row must equal a history row written in the same transaction; at least 3 listings
-- from 3 distinct sellers; GBP; three-day expiry; every cache write audited.
--
-- catalogue_identity is the profile identity the eBay query was built from
-- (no_cardmarket_asking.sports_card_query / figure_query) plus that query, so a later profile
-- edit is visible against the stored price. Only SPORTS_CARDS and FIGURES are accepted.
-- Private tables: RLS forced; tcg_api reads when signed in and writes only as platform admin.
--
-- Rollback:
--   begin;
--   drop trigger if exists catalogue_asking_price_audit on tcg.catalogue_asking_prices;
--   drop trigger if exists catalogue_asking_price_guard on tcg.catalogue_asking_prices;
--   drop trigger if exists catalogue_asking_history_guard on tcg.catalogue_asking_history;
--   drop table if exists tcg.catalogue_asking_prices;
--   drop table if exists tcg.catalogue_asking_history;
--   drop function if exists tcg.audit_catalogue_asking_price();
--   drop function if exists tcg.guard_catalogue_asking_price();
--   drop function if exists tcg.guard_catalogue_asking_history();
--   commit;

begin;

create table if not exists tcg.catalogue_asking_history (
 snapshot_id uuid primary key default gen_random_uuid(),
 run_id uuid not null references tcg.reference_asking_runs(id),
 actor_user_id uuid not null,
 catalogue_id uuid not null references tcg.catalogue_products(id),
 system_code text not null check(system_code in ('SPORTS_CARDS','FIGURES')),
 catalogue_identity jsonb not null,
 estimate_minor bigint not null check(estimate_minor>0),
 estimate_high_minor bigint not null check(estimate_high_minor>=estimate_minor),
 currency text not null default 'GBP' check(currency='GBP'),
 listing_count integer not null check(listing_count>=3),
 seller_count integer not null check(seller_count>=3 and seller_count<=listing_count),
 observed_at timestamptz not null,
 checked_at timestamptz not null,
 expires_at timestamptz not null,
 method_version text not null check(method_version='EBAY_UK_RAW_ASK_V1'),
 evidence jsonb not null,
 recorded_at timestamptz not null default clock_timestamp(),
 recorded_txid bigint not null default txid_current(),
 check(checked_at>=observed_at and expires_at>checked_at
       and expires_at<=observed_at+interval '3 days'),
 constraint catalogue_asking_history_identity_shape check((
   jsonb_typeof(catalogue_identity)='object'
   and jsonb_typeof(catalogue_identity->'query')='string'
   and length(catalogue_identity->>'query') between 3 and 100
   and octet_length(catalogue_identity::text)<=4096
 ) is true),
 constraint catalogue_asking_history_evidence_shape check((
   jsonb_typeof(evidence)='object' and octet_length(evidence::text)<=32768
   and evidence->>'source'='EBAY_OFFICIAL_BROWSE'
   and evidence->>'shipping_basis'='ITEM_PLUS_SHIPPING'
   and evidence->>'shipping_context'='CONFIGURED_SHOP_POSTCODE_BENCHMARK'
   and jsonb_typeof(evidence->'confidence')='string'
   and length(btrim(evidence->>'confidence')) between 1 and 32
   and evidence->'physical_valuation_eligible'='false'::jsonb
 ) is true)
);
create index if not exists catalogue_asking_history_timeline
 on tcg.catalogue_asking_history(catalogue_id,observed_at desc);
create index if not exists catalogue_asking_history_run on tcg.catalogue_asking_history(run_id);

create or replace function tcg.guard_catalogue_asking_history() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
 if TG_OP<>'INSERT' then
   raise exception 'ASKING_HISTORY_IS_APPEND_ONLY' using errcode='42501';
 end if;
 if not coalesce(tcg.is_platform_admin(),false)
    or new.actor_user_id is distinct from tcg.current_user_id()
    or not exists(select 1 from tcg.reference_asking_runs r where r.id=new.run_id
        and r.actor_user_id=new.actor_user_id and r.status='RUNNING' and r.requests>0) then
   raise exception 'ASKING_HISTORY_ACTIVE_ADMIN_RUN_REQUIRED' using errcode='42501';
 end if;
 if not exists(select 1 from tcg.catalogue_product_profiles pr
     where pr.catalogue_id=new.catalogue_id and pr.system_code=new.system_code) then
   raise exception 'ASKING_CATALOGUE_PROFILE_MISSING';
 end if;
 if new.observed_at>clock_timestamp() then
   raise exception 'ASKING_OBSERVATION_IS_IN_FUTURE';
 end if;
 new.recorded_at:=clock_timestamp();
 new.recorded_txid:=txid_current();
 return new;
end;$$;
revoke all on function tcg.guard_catalogue_asking_history() from public,anon,authenticated,tcg_api;
drop trigger if exists catalogue_asking_history_guard on tcg.catalogue_asking_history;
create trigger catalogue_asking_history_guard before insert or update or delete
 on tcg.catalogue_asking_history for each row execute function tcg.guard_catalogue_asking_history();

create table if not exists tcg.catalogue_asking_prices (
 catalogue_id uuid primary key references tcg.catalogue_products(id),
 system_code text not null check(system_code in ('SPORTS_CARDS','FIGURES')),
 snapshot_id uuid not null references tcg.catalogue_asking_history(snapshot_id),
 catalogue_identity jsonb not null,
 estimate_minor bigint not null check(estimate_minor>0),
 estimate_high_minor bigint not null check(estimate_high_minor>=estimate_minor),
 currency text not null default 'GBP' check(currency='GBP'),
 listing_count integer not null check(listing_count>=3),
 seller_count integer not null check(seller_count>=3 and seller_count<=listing_count),
 observed_at timestamptz not null,
 checked_at timestamptz not null,
 expires_at timestamptz not null,
 method_version text not null check(method_version='EBAY_UK_RAW_ASK_V1'),
 evidence jsonb not null,
 check(checked_at>=observed_at and expires_at>checked_at
       and expires_at<=observed_at+interval '3 days')
);
create index if not exists catalogue_asking_prices_expiry on tcg.catalogue_asking_prices(expires_at);

-- History must be inserted FIRST in the SAME transaction; every cache field must equal it.
create or replace function tcg.guard_catalogue_asking_price() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
declare prior tcg.catalogue_asking_history%rowtype;
begin
 if not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'ASKING_PRICE_ADMIN_REQUIRED' using errcode='42501';
 end if;
 select * into prior from tcg.catalogue_asking_history where snapshot_id=new.snapshot_id;
 if not found or prior.recorded_txid<>txid_current()
    or prior.actor_user_id is distinct from tcg.current_user_id()
    or to_jsonb(new) is distinct from
       (to_jsonb(prior)-array['run_id','actor_user_id','recorded_at','recorded_txid']) then
   raise exception 'ASKING_PRICE_REQUIRES_MATCHING_TRANSACTION_HISTORY';
 end if;
 if TG_OP='UPDATE' and (new.catalogue_id is distinct from old.catalogue_id
     or new.observed_at<old.observed_at or new.checked_at<old.checked_at) then
   raise exception 'ASKING_PRICE_IDENTITY_OR_FRESHNESS_REGRESSION';
 end if;
 return new;
end;$$;
revoke all on function tcg.guard_catalogue_asking_price() from public,anon,authenticated,tcg_api;
drop trigger if exists catalogue_asking_price_guard on tcg.catalogue_asking_prices;
create trigger catalogue_asking_price_guard before insert or update on tcg.catalogue_asking_prices
 for each row execute function tcg.guard_catalogue_asking_price();

create or replace function tcg.audit_catalogue_asking_price() returns trigger
language plpgsql security definer set search_path=pg_catalog as $$
begin
 if tcg.current_user_id() is null or not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'ASKING_PRICE_AUDIT_ADMIN_REQUIRED' using errcode='42501';
 end if;
 insert into tcg.audit_events(actor,request_id,action,entity_type,entity_id,old_values,new_values)
 values(tcg.current_user_id()::text,current_setting('tcg.request_id',true),
   'CATALOGUE_ASKING_PRICE_CACHED','catalogue_asking_prices',new.snapshot_id,
   case when TG_OP='UPDATE' then jsonb_build_object('snapshot_id',old.snapshot_id,
       'estimate_minor',old.estimate_minor,'estimate_high_minor',old.estimate_high_minor,
       'observed_at',old.observed_at) else null end,
   jsonb_build_object('snapshot_id',new.snapshot_id,'catalogue_id',new.catalogue_id,
       'system_code',new.system_code,'estimate_minor',new.estimate_minor,
       'estimate_high_minor',new.estimate_high_minor,'observed_at',new.observed_at,
       'method_version',new.method_version));
 return new;
end;$$;
revoke all on function tcg.audit_catalogue_asking_price() from public,anon,authenticated,tcg_api;
drop trigger if exists catalogue_asking_price_audit on tcg.catalogue_asking_prices;
create trigger catalogue_asking_price_audit after insert or update on tcg.catalogue_asking_prices
 for each row execute function tcg.audit_catalogue_asking_price();

alter table tcg.catalogue_asking_history enable row level security;
alter table tcg.catalogue_asking_history force row level security;
alter table tcg.catalogue_asking_prices enable row level security;
alter table tcg.catalogue_asking_prices force row level security;

drop policy if exists catalogue_asking_history_postgres on tcg.catalogue_asking_history;
create policy catalogue_asking_history_postgres on tcg.catalogue_asking_history
 for all to postgres using(true) with check(true);
drop policy if exists catalogue_asking_prices_postgres on tcg.catalogue_asking_prices;
create policy catalogue_asking_prices_postgres on tcg.catalogue_asking_prices
 for all to postgres using(true) with check(true);
drop policy if exists catalogue_asking_history_read on tcg.catalogue_asking_history;
create policy catalogue_asking_history_read on tcg.catalogue_asking_history
 for select to tcg_api using((select tcg.current_user_id()) is not null);
drop policy if exists catalogue_asking_history_insert on tcg.catalogue_asking_history;
create policy catalogue_asking_history_insert on tcg.catalogue_asking_history
 for insert to tcg_api with check((select tcg.is_platform_admin())
   and actor_user_id=(select tcg.current_user_id()));
drop policy if exists catalogue_asking_prices_read on tcg.catalogue_asking_prices;
create policy catalogue_asking_prices_read on tcg.catalogue_asking_prices
 for select to tcg_api using((select tcg.current_user_id()) is not null);
drop policy if exists catalogue_asking_prices_insert on tcg.catalogue_asking_prices;
create policy catalogue_asking_prices_insert on tcg.catalogue_asking_prices
 for insert to tcg_api with check((select tcg.is_platform_admin()));
drop policy if exists catalogue_asking_prices_update on tcg.catalogue_asking_prices;
create policy catalogue_asking_prices_update on tcg.catalogue_asking_prices
 for update to tcg_api using((select tcg.is_platform_admin()))
 with check((select tcg.is_platform_admin()));

revoke all on tcg.catalogue_asking_history,tcg.catalogue_asking_prices
 from public,anon,authenticated,service_role,tcg_api;
grant select,insert on tcg.catalogue_asking_history to tcg_api;
grant select,insert,update on tcg.catalogue_asking_prices to tcg_api;

comment on table tcg.catalogue_asking_prices is
 'Raw GBP UK eBay asking estimates for catalogue-only products (sports cards, figures); never sold values, inventory prices, Store Prices or settlement authority.';

commit;
