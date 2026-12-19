-- Catalogue guide dates: two small indexes so "the newest date" is one index read (19 Dec 2026).
--
-- Measured on production (pg_stat_statements, 29 Nov to 19 Dec, read only):
--   select max(checked_at) from tcg.r2_first_cardmarket_guides   4,241 calls, 1.35 s each on average
-- The table is 173,000 rows / 285 MB and its only date index starts with system_code, so the newest
-- date over all games scans the whole table. The price-file freshness watch (source_freshness.py)
-- reads max(observed_at) the same way every hour. Both run in the background, not inside a page
-- request; they take database time that page requests then wait behind.
--
-- Index only: no row, constraint, grant, policy or RLS setting changes. Building each index holds a
-- write lock on this one table for about a second (guide rows are written by the daily job only;
-- reads are not blocked). Nothing depends on these indexes: code may deploy before or after.
--
-- Reverse: drop index tcg.r2_first_cardmarket_guides_checked_at_idx;
--          drop index tcg.r2_first_cardmarket_guides_observed_at_idx;

begin;

create index if not exists r2_first_cardmarket_guides_checked_at_idx
  on tcg.r2_first_cardmarket_guides (checked_at);

create index if not exists r2_first_cardmarket_guides_observed_at_idx
  on tcg.r2_first_cardmarket_guides (observed_at);

commit;
