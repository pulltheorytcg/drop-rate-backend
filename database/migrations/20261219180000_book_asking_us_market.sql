-- Comic and manga asking prices: keep which eBay market a figure came from (19 Dec 2026).
--
-- Owner decision 19 Dec 2026: where eBay UK has no exact listing for a book's ISBN, the same
-- exact-ISBN look-up may be made on eBay US ("if that's the only place that we can get pricing,
-- that's just what the market is"). The stored figures stay in GBP. These columns keep the origin
-- auditable: the market, the currency the listings were priced in, the middle in that currency and
-- the exchange rate used (ECB reference rate, with its date and source).
--
-- No existing row changes meaning: every row so far is an eBay UK result and takes the defaults.
-- A US price must carry three listings, its source figure and its rate; a UK row carries neither.
-- The app only asks eBay US when TCG_BOOK_ASKING_US_ENABLED is true AND these columns exist.
--
-- Rollback (after switching TCG_BOOK_ASKING_US_ENABLED off):
--   delete nothing; rows with marketplace = 'EBAY_US' lapse by their own expires_at. To drop the
--   columns, first confirm no unexpired EBAY_US row is still shown, then:
--   alter table tcg.book_asking_prices drop constraint book_asking_prices_market_check,
--     drop column fx, drop column source_median_minor, drop column source_currency, drop column marketplace;

begin;

alter table tcg.book_asking_prices
  add column if not exists marketplace text not null default 'EBAY_GB',
  add column if not exists source_currency text not null default 'GBP',
  add column if not exists source_median_minor bigint,
  add column if not exists fx jsonb;

alter table tcg.book_asking_prices drop constraint if exists book_asking_prices_market_check;
alter table tcg.book_asking_prices add constraint book_asking_prices_market_check check (
  marketplace in ('EBAY_GB', 'EBAY_US')
  and (marketplace = 'EBAY_GB') = (source_currency = 'GBP')
  and (marketplace = 'EBAY_US') = (source_currency = 'USD')
  and (source_median_minor is null or source_median_minor > 0)
  -- A UK row carries no conversion.
  and (marketplace <> 'EBAY_GB' or (source_median_minor is null and fx is null))
  -- A US price carries three listings, the USD middle and the rate that converted it.
  and (marketplace <> 'EBAY_US' or status <> 'AVAILABLE'
       or (item_count >= 3 and source_median_minor is not null and jsonb_typeof(fx) = 'object'
           and fx ? 'rate' and fx ? 'source' and fx ? 'effective_at'))
  -- A US "nothing found" row carries no figure.
  and (marketplace <> 'EBAY_US' or status = 'AVAILABLE' or (source_median_minor is null and fx is null))
);

comment on column tcg.book_asking_prices.marketplace is
  'eBay market the row''s result came from. EBAY_US on a NO_EXACT_LISTINGS row means both markets were asked.';
comment on column tcg.book_asking_prices.source_median_minor is
  'Middle listing price in source_currency minor units (item price only, no postage). asking_* are GBP.';
comment on column tcg.book_asking_prices.fx is
  'Rate that converted source_currency to GBP: rate, source, effective_at, retrieved_at.';

commit;
