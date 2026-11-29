-- Owner decision 29 Nov 2026: a "worth grading" marker for raw stock, built on
-- eBay ("you should build on Ebay, and when there's no ebay you should build on
-- cardmarket, none of these others"). eBay's official API offers asking prices
-- only, so this table holds UK eBay ASKING estimates for graded copies of one
-- exact catalogue printing: PSA 10, PSA 9, BGS 10, BGS 10 Black Label, CGC 10.
--
-- It is never sold evidence. It does not feed Market Value, Store Price,
-- portfolio totals, Shopify or settlement. One current row per printing and
-- language; each lookup's Browse calls are charged to the shared daily ledger
-- (tcg.reference_asking_runs), so the 4,500-call day is unchanged.
--
-- Rollback: drop table tcg.graded_asking_checks;

begin;

create table tcg.graded_asking_checks (
 catalogue_id uuid not null references tcg.catalogue_products(id),
 language text not null check(language in ('English','Japanese')),
 status text not null check(status in ('CHECKED','PRINTING_UNSUPPORTED')),
 basis text not null default 'ASKING_PRICE_ESTIMATE' check(basis='ASKING_PRICE_ESTIMATE'),
 method_version text not null check(method_version<>''),
 checked_at timestamptz not null,
 reference_identity jsonb not null check(jsonb_typeof(reference_identity)='object'),
 grades jsonb not null default '{}'::jsonb
   check(jsonb_typeof(grades)='object' and octet_length(grades::text)<=32768),
 rejections jsonb not null default '{}'::jsonb
   check(jsonb_typeof(rejections)='object' and octet_length(rejections::text)<=4096),
 same_number_printings integer not null default 1 check(same_number_printings>=0),
 requests integer not null check(requests between 0 and 10),
 run_id uuid references tcg.reference_asking_runs(id),
 actor_user_id uuid not null,
 primary key(catalogue_id,language),
 check(status='CHECKED' or grades='{}'::jsonb)
);
create index graded_asking_checks_checked_at on tcg.graded_asking_checks(checked_at);

alter table tcg.graded_asking_checks enable row level security;
alter table tcg.graded_asking_checks force row level security;

create policy graded_asking_checks_postgres on tcg.graded_asking_checks
 for all to postgres using(true) with check(true);
create policy graded_asking_checks_read on tcg.graded_asking_checks
 for select to tcg_api using((select tcg.current_user_id()) is not null);
create policy graded_asking_checks_insert on tcg.graded_asking_checks
 for insert to tcg_api with check((select tcg.is_platform_admin())
   and actor_user_id=(select tcg.current_user_id()));
create policy graded_asking_checks_update on tcg.graded_asking_checks
 for update to tcg_api using((select tcg.is_platform_admin()))
 with check((select tcg.is_platform_admin()) and actor_user_id=(select tcg.current_user_id()));

revoke all on tcg.graded_asking_checks from public,anon,authenticated,service_role,tcg_api;
grant select,insert,update on tcg.graded_asking_checks to tcg_api;

comment on table tcg.graded_asking_checks is
 'UK eBay ASKING estimates for graded copies of one exact printing, for the worth-grading marker. Never sold values, inventory prices, Store Prices or settlement authority.';

commit;
