# Highest value first when browsing (19 December 2026)

Owner decision: when somebody opens a category, a game or a set, the list runs from the highest
value to the lowest. Items with no price yet come after every priced item, in name order, and move
up as soon as they have a price. Nothing is hidden or removed. Every other order (newest, oldest,
name, card number, value low to high) stays available under "Filter & sort".

## Switches (both default off)

| Switch | Values | Effect |
| --- | --- | --- |
| `TCG_R2_VALUE_SORT_ENABLED` | `false` / `true` | Makes "Value: high to low" and "low to high" real for the file-stored catalogues (Magic, Yu-Gi-Oh!, Lorcana, sports cards, figures). Off: as before, a value order on these lists is silently a name order and the answer says `price_sort_available: false`. |
| `TCG_BROWSE_DEFAULT_VALUE_ORDER` | `off` / `files` / `all` | The order used when the person has not chosen one. `off`: newest first, as before. `files`: highest value first for the file-stored catalogues (needs the first switch). `all`: also the card library held in the database. |

Order of release: apply migration `20261219130000_r2_guides_value_order_index.sql`, turn on
`TCG_R2_VALUE_SORT_ENABLED`, then set `TCG_BROWSE_DEFAULT_VALUE_ORDER=files`. Hold `all` until the
database library's value order is fast and ordered by the shown price (see "Not done").

## Rules

- A typed search keeps its order: exact card number, then exact name, then newest. The best match
  belongs at the top, not the dearest card. A slab suggestion pool keeps its order too.
- The page sends no order until the person picks one. The server answers with the order it used
  (`sort` in the answer) and the page shows it as the current order.
- File-stored catalogues are ordered by the stored guide (`tcg.r2_first_cardmarket_guides`) under
  exactly the rule that decides whether the row shows that guide
  (`r2_first_cardmarket.SHOWN_GUIDE_RULE`, same file generation). An expired guide, a guide older
  than seven days and a guide for another file generation count as "no price".
- A list of up to 10,000 matches (a set, a search, a collection) is ranked in one query on the
  table's primary key; equal values keep name order. A larger list (a whole game) is read in value
  order through the value index, a chunk at a time; equal values are ordered by key.
- Sports cards and figures merge database rows with file-stored rows: each side is read in name
  order and the merged rows are ordered once by the price on the row.
- Set lists are unchanged: newest release first for the database library, name order for the
  file-stored catalogues. A set has no single value, so no value order is defined for it.
- Read only. No guide is given to another printing; the order reads the guide stored against the
  row's own key.

## Measured

Production, 19 Dec 2026 (read only): Magic has 146,606 shown guides. Without the value index the
whole-game read sorts all of them: 469 ms. Ranking 2,000 keys by primary key: about 20 ms.

Local PostgreSQL 16 with 154,008 file rows and 146,612 guides: whole game, page one, 26 ms with the
index (name order: 24 ms) and 89 ms without; one set of 308 cards 10 ms; offset 10,000 157 ms.

## Not done

- The database library (Pokemon, One Piece, Dragon Ball, Naruto) orders by its stored guide or sold
  value. The row can show a different figure chosen afterwards (a UK asking average from three or
  more sellers replaces the guide on about 670 printings), so about 1% of rows can look slightly
  out of place, and a handful that only have an asking average sit with the unpriced rows.
- The same value order takes seconds on the database path when the page sends `category=TCG`
  (4.5 s measured for One Piece on production, 19 Dec 2026).
- Both need one stored "price shown" per printing with an index, which is the pricing-engine work.
