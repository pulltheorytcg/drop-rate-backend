-- Football card listing observations for the own-price model (19 Dec 2026). NOT APPLIED.
-- Written only by backend/app/football_listing_sweep.py (TCG_FOOTBALL_LISTING_SWEEP_ENABLED,
-- default off). Until this migration is applied the job reports MIGRATION_MISSING and asks nothing.
--
-- tcg.football_listing_observations: one row per live UK eBay fixed-price listing per day, tied
-- to the exact football checklist card (provider id sportscardchecklist:<checklist id>), with the
-- parallel, print run and grade its title names. ASKING prices, not sold prices: never a displayed
-- price, a Store Price, an inventory price or settlement authority by itself.
--   * Append-only (CLAUDE.md: historical market observations are never deleted or rewritten).
--   * Written only by a platform admin inside a RUNNING run on the shared asking ledger
--     (tcg.reference_asking_runs) that has already reserved a call, so the 4,500-call daily ceiling
--     and its trigger cover every page this job reads.
--   * (item_id, observed_on) is unique: a retried page or a second sweep the same day adds nothing.
--   * The seller is stored only as the same salted hash the asking collector uses.
-- tcg.football_listing_sweep_state: where each product line's paged search has got to.
-- Private tables: RLS forced; tcg_api (platform admin only) reads them and writes only through
-- tcg.record_football_listing_page(...), one page and the line's position in one call.
--
-- Rollback (drops only what this file creates; no other table is touched):
--   begin;
--   drop function if exists tcg.record_football_listing_page(uuid,timestamptz,jsonb,text,text,integer,boolean,integer,boolean,integer,integer);
--   drop trigger if exists football_listing_observations_guard on tcg.football_listing_observations;
--   drop trigger if exists football_listing_sweep_state_guard on tcg.football_listing_sweep_state;
--   drop table if exists tcg.football_listing_sweep_state;
--   drop table if exists tcg.football_listing_observations;
--   drop function if exists tcg.guard_football_listing_observation();
--   drop function if exists tcg.guard_football_listing_sweep_state();
--   commit;

begin;

create table if not exists tcg.football_listing_observations (
 observation_id uuid primary key default gen_random_uuid(),
 run_id uuid not null references tcg.reference_asking_runs(id),
 actor_user_id uuid not null,
 observed_at timestamptz not null,
 observed_on date not null,
 provider_card_id text not null check(provider_card_id ~ '^sportscardchecklist:[1-9][0-9]{0,11}$'),
 checklist_id bigint not null check(checklist_id>0),
 scc_set_id bigint not null check(scc_set_id>0),
 season text not null check(season ~ '^(19|20)[0-9]{2}(-[0-9]{2})?$'),
 line_slug text not null check(length(line_slug) between 1 and 200),
 manufacturer text not null check(length(manufacturer) between 1 and 60),
 product_line text not null check(length(product_line) between 1 and 200),
 subset text check(subset is null or length(subset) between 1 and 200),
 player text not null check(length(player) between 1 and 512),
 card_number text not null check(length(card_number) between 1 and 40),
 parallel text check(parallel is null or length(parallel) between 1 and 200),
 parallel_set_id bigint check(parallel_set_id is null or parallel_set_id>0),
 print_run integer check(print_run is null or print_run>0),
 is_rookie boolean not null,
 is_autograph boolean not null,
 is_memorabilia boolean not null,
 grade_company text check(grade_company is null or grade_company in ('PSA','BGS','SGC','CGC','ACE','TAG')),
 grade text check(grade is null or grade ~ '^(10|[1-9](\.5)?)$'),
 item_id text not null check(length(item_id) between 1 and 64),
 seller_hash text not null check(seller_hash ~ '^[0-9a-f]{64}$'),
 title text not null check(length(title) between 1 and 160),
 condition text check(condition is null or length(condition)<=60),
 price_gbp_minor bigint not null check(price_gbp_minor>0),
 shipping_gbp_minor bigint not null check(shipping_gbp_minor>=0),
 currency text not null default 'GBP' check(currency='GBP'),
 price_basis text not null default 'ASKING' check(price_basis='ASKING'),
 match_basis text not null check(match_basis='EBAY_UK_TITLE_V1'),
 recorded_at timestamptz not null default clock_timestamp(),
 check((grade_company is null)=(grade is null)),
 check(parallel is not null or parallel_set_id is null),
 check(provider_card_id='sportscardchecklist:'||checklist_id::text),
 constraint football_listing_observations_once_a_day unique(item_id,observed_on)
);
create index if not exists football_listing_observations_card
 on tcg.football_listing_observations(provider_card_id,observed_at desc);
create index if not exists football_listing_observations_tier
 on tcg.football_listing_observations(season,line_slug,scc_set_id,parallel,observed_on);
create index if not exists football_listing_observations_run on tcg.football_listing_observations(run_id);

create or replace function tcg.guard_football_listing_observation() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
 if TG_OP<>'INSERT' then
   raise exception 'FOOTBALL_LISTING_OBSERVATIONS_ARE_APPEND_ONLY' using errcode='42501';
 end if;
 if not coalesce(tcg.is_platform_admin(),false)
    or new.actor_user_id is distinct from tcg.current_user_id()
    or not exists(select 1 from tcg.reference_asking_runs r where r.id=new.run_id
        and r.actor_user_id=new.actor_user_id and r.status='RUNNING' and r.requests>0) then
   raise exception 'FOOTBALL_LISTING_ACTIVE_ADMIN_RUN_REQUIRED' using errcode='42501';
 end if;
 if new.observed_at>clock_timestamp() then
   raise exception 'FOOTBALL_LISTING_OBSERVATION_IS_IN_FUTURE';
 end if;
 if new.observed_on is distinct from (new.observed_at at time zone 'UTC')::date then
   raise exception 'FOOTBALL_LISTING_OBSERVATION_DAY_MISMATCH';
 end if;
 new.recorded_at:=clock_timestamp();
 return new;
end;$$;
revoke all on function tcg.guard_football_listing_observation() from public,anon,authenticated,tcg_api;
drop trigger if exists football_listing_observations_guard on tcg.football_listing_observations;
create trigger football_listing_observations_guard before insert or update or delete
 on tcg.football_listing_observations for each row execute function tcg.guard_football_listing_observation();

create table if not exists tcg.football_listing_sweep_state (
 season text not null,
 line_slug text not null,
 next_offset integer not null default 0 check(next_offset>=0 and next_offset<10000 and next_offset%200=0),
 last_page_at timestamptz not null,
 last_completed_at timestamptz,
 last_total integer not null default 0 check(last_total>=0),
 truncated boolean not null default false,
 listings_seen bigint not null default 0 check(listings_seen>=0),
 listings_matched bigint not null default 0 check(listings_matched>=0 and listings_matched<=listings_seen),
 last_run_id uuid not null references tcg.reference_asking_runs(id),
 primary key(season,line_slug)
);

create or replace function tcg.guard_football_listing_sweep_state() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
 if TG_OP='DELETE' then
   raise exception 'FOOTBALL_LISTING_SWEEP_STATE_IS_NOT_DELETED' using errcode='42501';
 end if;
 if not coalesce(tcg.is_platform_admin(),false)
    or not exists(select 1 from tcg.reference_asking_runs r where r.id=new.last_run_id
        and r.actor_user_id=tcg.current_user_id() and r.status='RUNNING' and r.requests>0) then
   raise exception 'FOOTBALL_LISTING_ACTIVE_ADMIN_RUN_REQUIRED' using errcode='42501';
 end if;
 return new;
end;$$;
revoke all on function tcg.guard_football_listing_sweep_state() from public,anon,authenticated,tcg_api;
drop trigger if exists football_listing_sweep_state_guard on tcg.football_listing_sweep_state;
create trigger football_listing_sweep_state_guard before insert or update or delete
 on tcg.football_listing_sweep_state for each row execute function tcg.guard_football_listing_sweep_state();

alter table tcg.football_listing_observations enable row level security;
alter table tcg.football_listing_observations force row level security;
alter table tcg.football_listing_sweep_state enable row level security;
alter table tcg.football_listing_sweep_state force row level security;

drop policy if exists football_listing_observations_postgres on tcg.football_listing_observations;
create policy football_listing_observations_postgres on tcg.football_listing_observations
 for all to postgres using(true) with check(true);
drop policy if exists football_listing_sweep_state_postgres on tcg.football_listing_sweep_state;
create policy football_listing_sweep_state_postgres on tcg.football_listing_sweep_state
 for all to postgres using(true) with check(true);
drop policy if exists football_listing_observations_read on tcg.football_listing_observations;
create policy football_listing_observations_read on tcg.football_listing_observations
 for select to tcg_api using((select tcg.is_platform_admin()));
drop policy if exists football_listing_sweep_state_read on tcg.football_listing_sweep_state;
create policy football_listing_sweep_state_read on tcg.football_listing_sweep_state
 for select to tcg_api using((select tcg.is_platform_admin()));

revoke all on tcg.football_listing_observations,tcg.football_listing_sweep_state
 from public,anon,authenticated,service_role,tcg_api;
grant select on tcg.football_listing_observations,tcg.football_listing_sweep_state to tcg_api;

-- The only way the app writes: one page of matched listings and the line's new position, together.
-- Returns how many listings were new today. The table guards above still run for every row.
create or replace function tcg.record_football_listing_page(
 p_run_id uuid, p_observed_at timestamptz, p_rows jsonb, p_season text, p_line_slug text,
 p_next_offset integer, p_completed boolean, p_total integer, p_truncated boolean,
 p_listings integer, p_matched integer) returns integer
language plpgsql security definer set search_path=pg_catalog as $$
declare stored integer:=0;
begin
 if tcg.current_user_id() is null or not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'FOOTBALL_LISTING_ADMIN_REQUIRED' using errcode='42501';
 end if;
 if p_rows is null or jsonb_typeof(p_rows)<>'array' or jsonb_array_length(p_rows)>200
    or p_listings is null or p_matched is null or p_listings<0 or p_listings>200
    or p_matched<>jsonb_array_length(p_rows) or p_matched>p_listings
    or p_completed is null or p_truncated is null or p_total is null or p_next_offset is null then
   raise exception 'FOOTBALL_LISTING_PAGE_INVALID';
 end if;
 insert into tcg.football_listing_observations(run_id,actor_user_id,observed_at,observed_on,
   provider_card_id,checklist_id,scc_set_id,season,line_slug,manufacturer,product_line,subset,player,
   card_number,parallel,parallel_set_id,print_run,is_rookie,is_autograph,is_memorabilia,grade_company,
   grade,item_id,seller_hash,title,condition,price_gbp_minor,shipping_gbp_minor,match_basis)
 select p_run_id,tcg.current_user_id(),p_observed_at,(p_observed_at at time zone 'UTC')::date,
   x.provider_card_id,x.checklist_id,x.scc_set_id,p_season,p_line_slug,x.manufacturer,x.product_line,
   x.subset,x.player,x.card_number,x.parallel,x.parallel_set_id,x.print_run,x.is_rookie,x.is_autograph,
   x.is_memorabilia,x.grade_company,x.grade,x.item_id,x.seller_hash,x.title,x.condition,
   x.price_gbp_minor,x.shipping_gbp_minor,x.match_basis
 from jsonb_to_recordset(p_rows) as x(provider_card_id text,checklist_id bigint,scc_set_id bigint,
   manufacturer text,product_line text,subset text,player text,card_number text,parallel text,
   parallel_set_id bigint,print_run integer,is_rookie boolean,is_autograph boolean,
   is_memorabilia boolean,grade_company text,grade text,item_id text,seller_hash text,title text,
   condition text,price_gbp_minor bigint,shipping_gbp_minor bigint,match_basis text)
 on conflict (item_id,observed_on) do nothing;
 get diagnostics stored=row_count;
 insert into tcg.football_listing_sweep_state(season,line_slug,next_offset,last_page_at,
   last_completed_at,last_total,truncated,listings_seen,listings_matched,last_run_id)
 values(p_season,p_line_slug,p_next_offset,p_observed_at,case when p_completed then p_observed_at end,
   p_total,p_truncated,p_listings,p_matched,p_run_id)
 on conflict (season,line_slug) do update set next_offset=excluded.next_offset,
   last_page_at=excluded.last_page_at,
   last_completed_at=coalesce(excluded.last_completed_at,tcg.football_listing_sweep_state.last_completed_at),
   last_total=excluded.last_total,truncated=excluded.truncated,
   listings_seen=tcg.football_listing_sweep_state.listings_seen+excluded.listings_seen,
   listings_matched=tcg.football_listing_sweep_state.listings_matched+excluded.listings_matched,
   last_run_id=excluded.last_run_id;
 return stored;
end;$$;
revoke all on function tcg.record_football_listing_page(uuid,timestamptz,jsonb,text,text,integer,boolean,
 integer,boolean,integer,integer) from public,anon,authenticated,service_role;
grant execute on function tcg.record_football_listing_page(uuid,timestamptz,jsonb,text,text,integer,boolean,
 integer,boolean,integer,integer) to tcg_api;

comment on table tcg.football_listing_observations is
 'UK eBay ASKING listings matched by title to exact football checklist cards, for the own-price model; never sold values, displayed prices, Store Prices or settlement authority.';

commit;
