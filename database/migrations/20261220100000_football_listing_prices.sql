-- Football card prices from matched UK eBay listings (20 Dec 2026). NOT APPLIED.
-- Written only by backend/app/football_prices.py (TCG_FOOTBALL_PRICES_ENABLED, default off).
-- Until this migration is applied the job reports MIGRATION_MISSING and writes nothing, and the
-- display (TCG_FOOTBALL_PRICES_DISPLAY_ENABLED, default off) leaves every page as it was.
--
-- tcg.football_listing_prices: one current figure per exact football printing:
--   checklist card (provider_card_id sportscardchecklist:<id>) + parallel + print run, RAW only
--   (grade_key 'RAW'; graded copies are never mixed in). A parallel is never priced from its base
--   card or the other way round: each is its own row, from its own listings only.
--   The figure is the shared card asking rule (reference_asking_estimator.aggregate_comparables):
--   one listing per seller, outliers removed, three or more independent sellers left, spread
--   limits, evidence no older than the card asking life (three days). Display/reference only:
--   never a Market Value, Store Price, listing price, prefill, total, settlement or payout input.
--   Rows are upserted by each run and never deleted: a printing that no longer qualifies keeps its
--   last row until expires_at passes, after which no screen shows it.
-- tcg.football_price_runs: one receipt per run. At most one RUNNING run at a time (unique index),
--   a RUNNING run older than 30 minutes is marked ABANDONED by the next open.
-- The observations (tcg.football_listing_observations) are only read; history is never touched.
-- RLS forced on both tables. tcg_api reads prices when signed in (catalogue display, like
-- tcg.r2_first_cardmarket_guides) and runs only as platform admin; writes go only through the
-- three security-definer functions below (platform admin, own RUNNING run).
--
-- Rollback (drops only what this file creates; no other object refers to these):
--   begin;
--   drop function if exists tcg.finish_football_price_run(uuid,text,jsonb);
--   drop function if exists tcg.record_football_listing_prices(uuid,jsonb);
--   drop function if exists tcg.open_football_price_run(uuid,timestamptz);
--   drop table if exists tcg.football_listing_prices;
--   drop table if exists tcg.football_price_runs;
--   drop index if exists tcg.football_listing_observations_observed;
--   commit;

begin;

create table if not exists tcg.football_price_runs (
 id uuid primary key,
 actor_user_id uuid not null,
 started_at timestamptz not null,
 finished_at timestamptz,
 status text not null check(status in ('RUNNING','COMPLETE','PARTIAL','FAILED','ABANDONED')),
 report jsonb not null default '{}'::jsonb
   check(jsonb_typeof(report)='object' and octet_length(report::text)<=65536),
 check((status='RUNNING')=(finished_at is null))
);
create index if not exists football_price_runs_latest on tcg.football_price_runs(started_at desc);
-- Single flight across processes and deployments.
create unique index if not exists football_price_runs_one_running
 on tcg.football_price_runs((true)) where status='RUNNING';

create table if not exists tcg.football_listing_prices (
 provider_card_id text not null check(provider_card_id ~ '^sportscardchecklist:[1-9][0-9]{0,11}$'),
 parallel_key text not null check(length(parallel_key)<=200),
 print_run_key integer not null check(print_run_key>=0),
 grade_key text not null default 'RAW' check(grade_key='RAW'),
 checklist_id bigint not null check(checklist_id>0),
 reference_key text not null check(reference_key ~ '^x:[a-f0-9]{64}$'),
 parallel text check(parallel is null or length(parallel) between 1 and 200),
 print_run integer check(print_run is null or print_run>0),
 price_gbp_minor bigint not null check(price_gbp_minor>0 and price_gbp_minor<100000000),
 low_minor bigint not null check(low_minor>0),
 high_minor bigint not null check(high_minor>=low_minor),
 observed_low_minor bigint not null check(observed_low_minor>0),
 observed_high_minor bigint not null check(observed_high_minor>=observed_low_minor),
 seller_count integer not null check(seller_count>=3),
 sellers_before_outliers integer not null check(sellers_before_outliers>=seller_count),
 confidence text not null check(confidence in ('LOW','MEDIUM')),
 basis text not null check(basis='RAW_UK_EBAY_ASKING_DELIVERED'),
 method_version text not null check(method_version ~ '^[A-Z0-9_]{1,40}$'),
 currency text not null default 'GBP' check(currency='GBP'),
 evidence_from timestamptz not null,
 evidence_to timestamptz not null,
 evidence jsonb not null check(jsonb_typeof(evidence)='object' and octet_length(evidence::text)<=16384),
 run_id uuid not null references tcg.football_price_runs(id),
 computed_at timestamptz not null,
 expires_at timestamptz not null,
 primary key(provider_card_id,parallel_key,print_run_key,grade_key),
 check(provider_card_id='sportscardchecklist:'||checklist_id::text),
 check((parallel is null)=(parallel_key='')),
 check(parallel is null or parallel_key=parallel),
 check(coalesce(print_run,0)=print_run_key),
 check(low_minor<=price_gbp_minor and price_gbp_minor<=high_minor),
 check(evidence_from<=evidence_to and evidence_to<=computed_at and expires_at>computed_at)
);
-- Display: a page's rows by key (the catalogue row is the card's own printing, parallel_key '').
create index if not exists football_listing_prices_row
 on tcg.football_listing_prices(reference_key) where parallel_key='';
-- Value order: the shown figures in value order, walked through this index.
create index if not exists football_listing_prices_value
 on tcg.football_listing_prices(price_gbp_minor,reference_key) where parallel_key='';
create index if not exists football_listing_prices_run on tcg.football_listing_prices(run_id);
-- The job reads the last three days of observations each hour: an index, not a whole-table read.
create index if not exists football_listing_observations_observed
 on tcg.football_listing_observations(observed_at);

alter table tcg.football_price_runs enable row level security;
alter table tcg.football_price_runs force row level security;
alter table tcg.football_listing_prices enable row level security;
alter table tcg.football_listing_prices force row level security;

drop policy if exists football_price_runs_postgres on tcg.football_price_runs;
create policy football_price_runs_postgres on tcg.football_price_runs
 for all to postgres using(true) with check(true);
drop policy if exists football_listing_prices_postgres on tcg.football_listing_prices;
create policy football_listing_prices_postgres on tcg.football_listing_prices
 for all to postgres using(true) with check(true);
drop policy if exists football_price_runs_read on tcg.football_price_runs;
create policy football_price_runs_read on tcg.football_price_runs
 for select to tcg_api using((select tcg.is_platform_admin()));
drop policy if exists football_listing_prices_read on tcg.football_listing_prices;
create policy football_listing_prices_read on tcg.football_listing_prices
 for select to tcg_api using((select tcg.current_user_id()) is not null);

revoke all on tcg.football_price_runs,tcg.football_listing_prices
 from public,anon,authenticated,service_role,tcg_api;
grant select on tcg.football_price_runs,tcg.football_listing_prices to tcg_api;

-- Open a run. Platform admin only. One RUNNING run at a time: a second open while one is running
-- raises FOOTBALL_PRICE_RUN_BUSY (the unique index decides, so two processes cannot both win).
create or replace function tcg.open_football_price_run(p_run_id uuid, p_started_at timestamptz)
returns uuid language plpgsql security definer set search_path=pg_catalog as $$
begin
 if tcg.current_user_id() is null or not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'FOOTBALL_PRICE_ADMIN_REQUIRED' using errcode='42501';
 end if;
 if p_run_id is null or p_started_at is null or p_started_at>clock_timestamp()+interval '1 minute' then
   raise exception 'FOOTBALL_PRICE_RUN_INVALID';
 end if;
 update tcg.football_price_runs set status='ABANDONED',finished_at=clock_timestamp(),
   report=report||jsonb_build_object('abandoned_by',p_run_id::text)
  where status='RUNNING' and started_at<clock_timestamp()-interval '30 minutes';
 begin
   insert into tcg.football_price_runs(id,actor_user_id,started_at,status)
   values(p_run_id,tcg.current_user_id(),p_started_at,'RUNNING');
 exception when unique_violation then
   raise exception 'FOOTBALL_PRICE_RUN_BUSY' using errcode='55P03';
 end;
 return p_run_id;
end;$$;

-- Store a batch of computed printings for an own RUNNING run. An existing row is replaced only by
-- a newer computation (a slower, older run never overwrites a newer figure). Returns rows written.
create or replace function tcg.record_football_listing_prices(p_run_id uuid, p_rows jsonb)
returns integer language plpgsql security definer set search_path=pg_catalog as $$
declare written integer:=0;
begin
 if tcg.current_user_id() is null or not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'FOOTBALL_PRICE_ADMIN_REQUIRED' using errcode='42501';
 end if;
 if not exists(select 1 from tcg.football_price_runs r where r.id=p_run_id and r.status='RUNNING'
               and r.actor_user_id=tcg.current_user_id()) then
   raise exception 'FOOTBALL_PRICE_RUNNING_RUN_REQUIRED' using errcode='42501';
 end if;
 if p_rows is null or jsonb_typeof(p_rows)<>'array' or jsonb_array_length(p_rows)>1000 then
   raise exception 'FOOTBALL_PRICE_BATCH_INVALID';
 end if;
 insert into tcg.football_listing_prices(provider_card_id,parallel_key,print_run_key,grade_key,
   checklist_id,reference_key,parallel,print_run,price_gbp_minor,low_minor,high_minor,
   observed_low_minor,observed_high_minor,seller_count,sellers_before_outliers,confidence,basis,
   method_version,evidence_from,evidence_to,evidence,run_id,computed_at,expires_at)
 select x.provider_card_id,coalesce(x.parallel,''),coalesce(x.print_run,0),'RAW',x.checklist_id,
   x.reference_key,x.parallel,x.print_run,x.price_gbp_minor,x.low_minor,x.high_minor,
   x.observed_low_minor,x.observed_high_minor,x.seller_count,x.sellers_before_outliers,x.confidence,
   x.basis,x.method_version,x.evidence_from,x.evidence_to,x.evidence,p_run_id,x.computed_at,x.expires_at
 from jsonb_to_recordset(p_rows) as x(provider_card_id text,checklist_id bigint,reference_key text,
   parallel text,print_run integer,price_gbp_minor bigint,low_minor bigint,high_minor bigint,
   observed_low_minor bigint,observed_high_minor bigint,seller_count integer,
   sellers_before_outliers integer,confidence text,basis text,method_version text,
   evidence_from timestamptz,evidence_to timestamptz,evidence jsonb,computed_at timestamptz,
   expires_at timestamptz)
 on conflict (provider_card_id,parallel_key,print_run_key,grade_key) do update set
   checklist_id=excluded.checklist_id,reference_key=excluded.reference_key,
   price_gbp_minor=excluded.price_gbp_minor,low_minor=excluded.low_minor,high_minor=excluded.high_minor,
   observed_low_minor=excluded.observed_low_minor,observed_high_minor=excluded.observed_high_minor,
   seller_count=excluded.seller_count,sellers_before_outliers=excluded.sellers_before_outliers,
   confidence=excluded.confidence,basis=excluded.basis,method_version=excluded.method_version,
   evidence_from=excluded.evidence_from,evidence_to=excluded.evidence_to,evidence=excluded.evidence,
   run_id=excluded.run_id,computed_at=excluded.computed_at,expires_at=excluded.expires_at
 where tcg.football_listing_prices.computed_at<=excluded.computed_at;
 get diagnostics written=row_count;
 return written;
end;$$;

-- Close an own RUNNING run with its receipt.
create or replace function tcg.finish_football_price_run(p_run_id uuid, p_status text, p_report jsonb)
returns void language plpgsql security definer set search_path=pg_catalog as $$
begin
 if tcg.current_user_id() is null or not coalesce(tcg.is_platform_admin(),false) then
   raise exception 'FOOTBALL_PRICE_ADMIN_REQUIRED' using errcode='42501';
 end if;
 if p_status not in ('COMPLETE','PARTIAL','FAILED') or p_report is null or jsonb_typeof(p_report)<>'object' then
   raise exception 'FOOTBALL_PRICE_RUN_INVALID';
 end if;
 update tcg.football_price_runs set status=p_status,finished_at=clock_timestamp(),report=p_report
  where id=p_run_id and status='RUNNING' and actor_user_id=tcg.current_user_id();
 if not found then
   raise exception 'FOOTBALL_PRICE_RUNNING_RUN_REQUIRED' using errcode='42501';
 end if;
end;$$;

revoke all on function tcg.open_football_price_run(uuid,timestamptz) from public,anon,authenticated,service_role;
revoke all on function tcg.record_football_listing_prices(uuid,jsonb) from public,anon,authenticated,service_role;
revoke all on function tcg.finish_football_price_run(uuid,text,jsonb) from public,anon,authenticated,service_role;
grant execute on function tcg.open_football_price_run(uuid,timestamptz) to tcg_api;
grant execute on function tcg.record_football_listing_prices(uuid,jsonb) to tcg_api;
grant execute on function tcg.finish_football_price_run(uuid,text,jsonb) to tcg_api;

comment on table tcg.football_listing_prices is
 'Football card figures per exact printing from UK eBay ASKING listings (three or more sellers); catalogue display/reference only, never Market Value, Store Price, listing price, totals, settlement or payout input.';

commit;
