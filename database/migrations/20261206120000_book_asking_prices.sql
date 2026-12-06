-- eBay UK asking prices for exact comic and manga editions (6 Dec 2026).
--
-- Comics and manga have had no price since the UK sold feed stopped (1 Nov
-- 2026). The owner's rule is eBay first, then Cardmarket, nothing paid; and
-- Cardmarket does not carry books. A founder-run collector looks up each
-- catalogue edition's ISBN on eBay UK (active fixed-price listings, the same
-- exact-ISBN checks as the book listing context) and keeps the result here.
-- These are ASKING prices: never stored as, mixed with or shown as sold.
-- Filled only by the collector; this migration adds no rows.
--
-- Rollback: drop table tcg.book_asking_prices;

begin;

create table if not exists tcg.book_asking_prices (
  catalogue_id uuid primary key references tcg.catalogue_products(id),
  isbn text not null check (isbn ~ '^[0-9]{13}$'),
  status text not null check (status in ('AVAILABLE','NO_EXACT_LISTINGS')),
  item_count integer not null default 0 check (item_count between 0 and 10),
  asking_low_minor bigint check (asking_low_minor > 0),
  asking_median_minor bigint check (asking_median_minor > 0),
  asking_high_minor bigint check (asking_high_minor > 0),
  currency text not null default 'GBP' check (currency = 'GBP'),
  listings jsonb not null default '[]'::jsonb check (jsonb_typeof(listings) = 'array'),
  checked_at timestamptz not null,
  expires_at timestamptz not null,
  check ((status = 'AVAILABLE') = (item_count > 0 and asking_low_minor is not null
          and asking_median_minor is not null and asking_high_minor is not null)),
  check (asking_low_minor is null or (asking_low_minor <= asking_median_minor
          and asking_median_minor <= asking_high_minor)),
  check (expires_at > checked_at)
);

create index if not exists book_asking_prices_expires_idx on tcg.book_asking_prices (expires_at);

alter table tcg.book_asking_prices enable row level security;

drop policy if exists book_asking_prices_read on tcg.book_asking_prices;
create policy book_asking_prices_read on tcg.book_asking_prices
  for select to tcg_api using ((select tcg.current_user_id()) is not null);

drop policy if exists book_asking_prices_write on tcg.book_asking_prices;
create policy book_asking_prices_write on tcg.book_asking_prices
  for all to tcg_api using ((select tcg.is_platform_admin())) with check ((select tcg.is_platform_admin()));

grant select, insert, update on tcg.book_asking_prices to tcg_api;

commit;
