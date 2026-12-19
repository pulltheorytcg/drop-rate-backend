-- Yu-Gi-Oh! and Lorcana catalogue guides: accept the exact link read from CardTrader (19 Dec 2026,
-- owner: "get pictures and pricing closer to 90%").
--
-- tcg.r2_first_cardmarket_guides.match_basis says which rule tied a catalogue printing to its
-- Cardmarket product. r2_first_cardtrader_links.py adds a third rule: the printing CardTrader's
-- export ties to exactly one Cardmarket product by number, name and rarity
-- ('CARDTRADER_CARDMARKET_ID'). The two existing values stay; nothing is removed and no row
-- changes, so the new constraint validates. One transaction: the table is never without the check.
--
-- Until this is applied the job keeps the name-only rule (it reads this constraint first), so the
-- code may deploy before or after it. Still catalogue display only: no path into inventory, Store
-- Prices, Shopify, portfolio totals or settlements. RLS, grants and policies are untouched.
--
-- Reverse: switch TCG_R2_CARDTRADER_LINKS_ENABLED off, let one pass rewrite the rows (or delete rows
-- with match_basis='CARDTRADER_CARDMARKET_ID'; they are re-creatable display guides), then drop the
-- constraint and add it back with the first two values only.

begin;

alter table tcg.r2_first_cardmarket_guides
  drop constraint if exists r2_first_cardmarket_guides_match_basis_check;

alter table tcg.r2_first_cardmarket_guides
  add constraint r2_first_cardmarket_guides_match_basis_check
  check (match_basis in ('MTGJSON_MCM_ID', 'UNIQUE_NAME_IN_ANCHORED_EXPANSION', 'CARDTRADER_CARDMARKET_ID'));

commit;
