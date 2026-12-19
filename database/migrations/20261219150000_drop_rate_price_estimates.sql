-- Drop Rate estimates (19 Dec 2026): a home for our own modelled prices. NOT APPLIED.
--
-- Owner: "Where's our pricing engine? ... every item should show a Drop Rate price." An
-- observed price stays where it is (tcg.reference_market_prices, reference_asking_prices,
-- reference_catalogue_prices). An ESTIMATE is a different thing and gets its own table, so no
-- query that reads an observed price, a store price, a listing price or a settlement can pick
-- one up by accident. backend/app/drop_rate_estimates.py is the only writer and reader.
--
--   tcg.drop_rate_price_estimates  one current estimate per library printing (same key and
--                                  foreign key as the other reference price tables). Every row
--                                  says how it was made: method, evidence class, confidence,
--                                  sample size, inputs, the date of the evidence, the run, the
--                                  model version, a low-high band and a two-day expiry.
--                                  Checks: GBP pence, low <= estimate <= high, under GBP 50
--                                  (higher-value cards are left blank by rule), known methods.
--   tcg.drop_rate_estimate_runs    one receipt per daily run with per-line counts and the
--                                  backtest accuracy measured on that day's data.
--
-- The estimates table is replaced by each run (upsert, then this line's rows from earlier runs
-- are deleted): it holds model output, not market observations, and the receipts keep the daily
-- counts and accuracy. Nothing here is history of the market.
-- Private tables: RLS forced; tcg_api reads when signed in and writes only as platform admin.
--
-- Rollback (no other object refers to these tables):
--   begin;
--   drop table if exists tcg.drop_rate_price_estimates;
--   drop table if exists tcg.drop_rate_estimate_runs;
--   commit;

begin;

create table if not exists tcg.drop_rate_estimate_runs (
 id uuid primary key,
 actor_user_id uuid not null,
 started_at timestamptz not null,
 finished_at timestamptz not null default clock_timestamp(),
 status text not null check(status in ('COMPLETE','PARTIAL','FAILED')),
 report jsonb not null check(jsonb_typeof(report)='object' and octet_length(report::text)<=262144)
);
create index if not exists drop_rate_estimate_runs_latest
 on tcg.drop_rate_estimate_runs(started_at desc);

create table if not exists tcg.drop_rate_price_estimates (
 provider text not null,
 system_code text not null,
 language text not null,
 provider_id text not null,
 run_id uuid not null,
 estimate_minor bigint not null check(estimate_minor>0 and estimate_minor<5000),
 low_minor bigint not null check(low_minor>0),
 high_minor bigint not null,
 currency text not null default 'GBP' check(currency='GBP'),
 method text not null check(method in ('OWN_GUIDE','COHORT_MEDIAN')),
 evidence_class text not null check(evidence_class in ('EXACT_ID_CATALOGUE','NAME_MATCH_CATALOGUE',
   'LANGUAGE_POOLED_GUIDE','STALE_OBSERVED','SET_RARITY_PEERS')),
 confidence text not null check(confidence in ('MEDIUM','LOW')),
 sample_size integer not null check(sample_size>=1),
 inputs jsonb not null check(jsonb_typeof(inputs)='object' and octet_length(inputs::text)<=4096),
 evidence_at timestamptz not null,
 computed_at timestamptz not null,
 expires_at timestamptz not null,
 model_version text not null check(model_version='drop-rate-estimate-v1'),
 primary key(provider,system_code,language,provider_id),
 foreign key(provider,system_code,language,provider_id)
   references tcg.reference_cards(provider,system_code,language,provider_id) on delete cascade,
 check(low_minor<=estimate_minor and estimate_minor<=high_minor),
 check(evidence_at<=computed_at and expires_at>computed_at
       and expires_at<=computed_at+interval '2 days'),
 check((method='COHORT_MEDIAN')=(evidence_class='SET_RARITY_PEERS')),
 check(method<>'COHORT_MEDIAN' or (sample_size>=5 and estimate_minor<100))
);
create index if not exists drop_rate_price_estimates_line
 on tcg.drop_rate_price_estimates(system_code,run_id);

alter table tcg.drop_rate_estimate_runs enable row level security;
alter table tcg.drop_rate_estimate_runs force row level security;
alter table tcg.drop_rate_price_estimates enable row level security;
alter table tcg.drop_rate_price_estimates force row level security;

drop policy if exists drop_rate_estimate_runs_postgres on tcg.drop_rate_estimate_runs;
create policy drop_rate_estimate_runs_postgres on tcg.drop_rate_estimate_runs
 for all to postgres using(true) with check(true);
drop policy if exists drop_rate_price_estimates_postgres on tcg.drop_rate_price_estimates;
create policy drop_rate_price_estimates_postgres on tcg.drop_rate_price_estimates
 for all to postgres using(true) with check(true);

drop policy if exists drop_rate_estimate_runs_read on tcg.drop_rate_estimate_runs;
create policy drop_rate_estimate_runs_read on tcg.drop_rate_estimate_runs
 for select to tcg_api using((select tcg.is_platform_admin()));
drop policy if exists drop_rate_estimate_runs_insert on tcg.drop_rate_estimate_runs;
create policy drop_rate_estimate_runs_insert on tcg.drop_rate_estimate_runs
 for insert to tcg_api with check((select tcg.is_platform_admin())
   and actor_user_id=(select tcg.current_user_id()));

drop policy if exists drop_rate_price_estimates_read on tcg.drop_rate_price_estimates;
create policy drop_rate_price_estimates_read on tcg.drop_rate_price_estimates
 for select to tcg_api using((select tcg.current_user_id()) is not null);
drop policy if exists drop_rate_price_estimates_insert on tcg.drop_rate_price_estimates;
create policy drop_rate_price_estimates_insert on tcg.drop_rate_price_estimates
 for insert to tcg_api with check((select tcg.is_platform_admin()));
drop policy if exists drop_rate_price_estimates_update on tcg.drop_rate_price_estimates;
create policy drop_rate_price_estimates_update on tcg.drop_rate_price_estimates
 for update to tcg_api using((select tcg.is_platform_admin()))
 with check((select tcg.is_platform_admin()));
drop policy if exists drop_rate_price_estimates_delete on tcg.drop_rate_price_estimates;
create policy drop_rate_price_estimates_delete on tcg.drop_rate_price_estimates
 for delete to tcg_api using((select tcg.is_platform_admin()));

revoke all on tcg.drop_rate_estimate_runs,tcg.drop_rate_price_estimates
 from public,anon,authenticated,service_role,tcg_api;
grant select,insert on tcg.drop_rate_estimate_runs to tcg_api;
grant select,insert,update,delete on tcg.drop_rate_price_estimates to tcg_api;

comment on table tcg.drop_rate_price_estimates is
 'Drop Rate modelled price estimates for library printings with no observed price. Model output, display only: never an observed market price, inventory value, Store Price, listing price or settlement authority.';
comment on table tcg.drop_rate_estimate_runs is
 'One receipt per Drop Rate estimate run: per-line counts and that day''s backtest accuracy.';

commit;
