begin;
-- Cardmarket daily guide prices for R2-first catalogue cards (Magic: The
-- Gathering, Yu-Gi-Oh!, Disney Lorcana). Owner decision, 28 Nov 2026: use
-- Cardmarket much more, through exact links only.
-- Catalogue display only. No foreign key or write path into inventory, Store
-- Prices, Shopify, portfolio totals or settlements.
create table tcg.r2_first_cardmarket_guides (
 reference_key text primary key check(reference_key ~ '^x:[a-f0-9]{64}$'),
 system_code text not null check(system_code in ('MAGIC_THE_GATHERING','YUGIOH','DISNEY_LORCANA')),
 source_manifest_sha256 text not null check(source_manifest_sha256 ~ '^[a-f0-9]{64}$'),
 cardmarket_product_id bigint not null check(cardmarket_product_id>0),
 match_basis text not null check(match_basis in (
   'MTGJSON_MCM_ID','UNIQUE_NAME_IN_ANCHORED_EXPANSION')),
 market_value_minor bigint not null check(market_value_minor>0),
 market_value_high_minor bigint check(market_value_high_minor is null or market_value_high_minor>=market_value_minor),
 quotes jsonb not null check(jsonb_typeof(quotes)='array' and octet_length(quotes::text)<=16384),
 observed_at timestamptz not null,
 checked_at timestamptz not null default clock_timestamp(),
 expires_at timestamptz not null,
 check(expires_at>observed_at)
);
create index r2_first_cardmarket_guides_system_idx on tcg.r2_first_cardmarket_guides(system_code,checked_at);
alter table tcg.r2_first_cardmarket_guides enable row level security;
alter table tcg.r2_first_cardmarket_guides force row level security;
revoke all on tcg.r2_first_cardmarket_guides from public,anon,authenticated,service_role,tcg_api;
grant select,insert,update,delete on tcg.r2_first_cardmarket_guides to tcg_api;
-- Any signed-in catalogue reader may read. Only the platform maintenance actor
-- may write, as for the other catalogue reference prices.
create policy r2_first_cardmarket_guides_read on tcg.r2_first_cardmarket_guides
 for select to tcg_api using(tcg.current_user_id() is not null);
create policy r2_first_cardmarket_guides_insert on tcg.r2_first_cardmarket_guides
 for insert to tcg_api with check(tcg.is_platform_admin());
create policy r2_first_cardmarket_guides_update on tcg.r2_first_cardmarket_guides
 for update to tcg_api using(tcg.is_platform_admin()) with check(tcg.is_platform_admin());
create policy r2_first_cardmarket_guides_delete on tcg.r2_first_cardmarket_guides
 for delete to tcg_api using(tcg.is_platform_admin());
comment on table tcg.r2_first_cardmarket_guides is 'Exact Cardmarket daily guide prices for R2-first catalogue cards; catalogue display only, never physical Market Value, Store Price, portfolio or settlement input.';
commit;
