-- Highest value first for Magic, Yu-Gi-Oh! and Lorcana (19 Dec 2026, owner: "we display each card
-- or each category from the highest value to the lowest").
--
-- r2_first_value_sort.py lists a whole game by reading tcg.r2_first_cardmarket_guides in value
-- order, one game at a time, a page-sized chunk at a time. This index is that order:
-- (system_code, market_value_minor, reference_key), read backwards for highest first and forwards
-- for lowest first. Without it the same query still answers correctly but sorts every guide of the
-- game (measured on production, 19 Dec: 469 ms for Magic's 146,606 guides).
--
-- An index only: no row, column, constraint, grant or RLS policy changes. About 173,000 rows, so
-- the build takes well under a second inside the transaction; writers wait for that moment only.
-- The code may deploy before or after this migration.
--
-- Reverse: drop index tcg.r2_first_cardmarket_guides_value_idx;

begin;

create index if not exists r2_first_cardmarket_guides_value_idx
  on tcg.r2_first_cardmarket_guides (system_code, market_value_minor, reference_key);

commit;
