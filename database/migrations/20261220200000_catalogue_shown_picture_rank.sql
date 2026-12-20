-- Pictured products first in the default value order (20 Dec 2026). NOT APPLIED.
--
-- Owner (20 Dec): products we hold no picture for are not hidden; they stay in the catalogue,
-- in search, set pages, counts and direct links, but the default browse order shows products with
-- a picture first. backend/app/browse_pictures.py, switch TCG_BROWSE_PICTURE_FIRST_ENABLED
-- (default off).
--
--   tcg.catalogue_shown_prices.picture_rank   0 = the row shows a picture, 2 = it shows none,
--                                             1 = not measured (rows written before this column,
--                                             or by an older fill). Written by the shown-price
--                                             sweep (catalogue_shown_prices.py) from the same
--                                             decorated row the browser shows, so no picture
--                                             rule lives here and no outbound call is made.
--
-- Derived display data, rebuilt by every sweep, like the rest of the table. RLS and policies are
-- unchanged (the table keeps its forced RLS; tcg_api reads when signed in, writes as platform
-- admin). The default makes the column metadata-only on PostgreSQL 11+ (no table rewrite).
--
-- Rollback:
--   begin;
--   drop index if exists tcg.catalogue_shown_prices_picture_value;
--   drop index if exists tcg.catalogue_shown_prices_picture_unpriced;
--   alter table tcg.catalogue_shown_prices drop column if exists picture_rank;
--   commit;

begin;

alter table tcg.catalogue_shown_prices
  add column if not exists picture_rank smallint not null default 1
  check (picture_rank in (0, 1, 2));

-- Value order within one picture group of one game (both directions read this index).
create index if not exists catalogue_shown_prices_picture_value
  on tcg.catalogue_shown_prices(system_code, picture_rank, shown_value_minor, key)
  where shown_value_minor is not null;

-- Name order of the unpriced rows within one picture group of one game.
create index if not exists catalogue_shown_prices_picture_unpriced
  on tcg.catalogue_shown_prices(system_code, picture_rank, sort_name, key)
  where shown_value_minor is null;

commit;
