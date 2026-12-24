-- Football prices: allow a two-seller figure (24 December 2026).
--
-- Owner decision (24 Dec 2026): "Let's change that rule then to have pricing for football".
-- tcg.football_listing_prices stored only figures backed by three or more UK sellers
-- (check seller_count>=3). With TCG_FOOTBALL_MIN_SELLERS=2 the job (football_prices.py) may store a
-- figure backed by exactly two sellers: the lower of the two delivered asks, and only when the higher
-- is at most 25% or GBP 1.00 above it (method_version FOOTBALL_EBAY_UK_ASK_2S_V1, confidence LOW).
--
-- Only the seller-count check changes. No row is touched, no policy, grant or function changes, so
-- RLS and the SECURITY DEFINER write path stay exactly as in 20261220100000. The display decides at
-- read time from the setting in force: with the setting at 3 (default) no two-seller row is shown.
-- The job checks for the named constraint below before it prices with two sellers; until this file
-- is applied a run with the setting at 2 prices with three and says so in its receipt.
--
-- Reverse (only once no two-seller row exists, or after deleting them under owner approval):
--   alter table tcg.football_listing_prices drop constraint football_listing_prices_seller_count_min2;
--   alter table tcg.football_listing_prices add constraint football_listing_prices_seller_count_check
--     check(seller_count>=3);

alter table tcg.football_listing_prices drop constraint if exists football_listing_prices_seller_count_check;
alter table tcg.football_listing_prices drop constraint if exists football_listing_prices_seller_count_min2;
alter table tcg.football_listing_prices add constraint football_listing_prices_seller_count_min2
  check(seller_count>=2);
