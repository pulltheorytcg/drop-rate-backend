-- Yu-Gi-Oh! catalogue guides: accept the shared-print basis (19 Dec 2026, owner: "90% of pricing").
--
-- r2_first_cardtrader_links.edition_links can show ONE Cardmarket product's guide on the prints of
-- one card that Cardmarket itself keeps as one product (the English and the Portuguese print of an
-- OTS Tournament Pack card: "OP16-EN001" and "OP16-PT001"). Those rows carry their own basis,
-- 'CARDTRADER_CARDMARKET_ID_SHARED_PRINTS', so every reader can tell them from a guide that
-- belongs to one printing only. A product for which Cardmarket holds a further version that
-- CardTrader does not list is never used (the 2021 split of the oldest sets by print version).
--
-- The three existing values stay; nothing is removed and no row changes, so the new constraint
-- validates. One transaction: the table is never without the check.
--
-- Until this is applied the job reads the constraint, sees the value missing and keeps the
-- shared-print rule off (the other rules run), so the code may deploy before or after it.
-- Still catalogue display only: no path into inventory, Store Prices, Shopify, portfolio totals
-- or settlements. RLS, grants and policies are untouched.
--
-- Reverse: switch TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED off, let one pass rewrite the rows
-- (or delete rows with match_basis='CARDTRADER_CARDMARKET_ID_SHARED_PRINTS'; they are re-creatable
-- display guides), then drop the constraint and add it back with the first three values only.

begin;

alter table tcg.r2_first_cardmarket_guides
  drop constraint if exists r2_first_cardmarket_guides_match_basis_check;

alter table tcg.r2_first_cardmarket_guides
  add constraint r2_first_cardmarket_guides_match_basis_check
  check (match_basis in ('MTGJSON_MCM_ID', 'UNIQUE_NAME_IN_ANCHORED_EXPANSION', 'CARDTRADER_CARDMARKET_ID',
                         'CARDTRADER_CARDMARKET_ID_SHARED_PRINTS'));

commit;
