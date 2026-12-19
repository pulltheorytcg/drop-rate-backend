# Highest value first when browsing (19 December 2026)

Owner decision: when somebody opens a category, a game or a set, the list runs from the highest
value to the lowest. Items with no price yet come after every priced item, in name order, and move
up as soon as they have a price. Nothing is hidden or removed. Every other order (newest, oldest,
name, card number, value low to high) stays available under "Filter & sort".

## Switches (both default off)

| Switch | Values | Effect |
| --- | --- | --- |
| `TCG_R2_VALUE_SORT_ENABLED` | `false` / `true` | Makes "Value: high to low" and "low to high" real for the file-stored catalogues (Magic, Yu-Gi-Oh!, Lorcana, sports cards, figures). Off: as before, a value order on these lists is silently a name order and the answer says `price_sort_available: false`. |
| `TCG_SQL_VALUE_SORT_ENABLED` | `false` / `true` | Orders the database card library (Pokemon, One Piece, Dragon Ball, Naruto, sealed) by the figure each row shows, read from `tcg.catalogue_shown_prices` with one indexed query. Off: the value order is computed as before. On but the table is missing, not yet filled by a complete sweep, older than two days, or filled under the other setting of `TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED`: as before. |
| `TCG_BROWSE_DEFAULT_VALUE_ORDER` | `off` / `files` / `all` | The order used when the person has not chosen one. `off`: newest first, as before. `files`: highest value first for the file-stored catalogues (needs the first switch). `all`: also the card library held in the database. |

Order of release: apply migration `20261219200000_r2_guides_value_order_index.sql`, turn on
`TCG_R2_VALUE_SORT_ENABLED`, then set `TCG_BROWSE_DEFAULT_VALUE_ORDER=files`. For the database
library: apply `20261219220000_catalogue_shown_prices.sql`, turn on `TCG_SQL_VALUE_SORT_ENABLED` on
the API and on the scheduler (the fill runs in the daily catalogue pass), wait for the first
`tcg.catalogue_shown_price_runs` receipt with `report->>'sweep_complete'='true'`, check a few games,
then set `TCG_BROWSE_DEFAULT_VALUE_ORDER=all`. Until that receipt exists a value order is computed
as before (slow but correct), never an error.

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

## The database library: stored "price shown" (catalogue_shown_prices.py)

- One row per browse row of the trading-card library (key `r:`, `s:` or `c:` as the browser uses
  it) in `tcg.catalogue_shown_prices`: the figure that row shows in pence (NULL: no figure), a short
  internal code for audit (never sent to a screen), and the browser's filter columns.
- The fill reads rows exactly as a name-ordered page does (`catalogue_browser.product_query`
  bounded to the batch's printings, then `catalogue_browser.decorate_rows`, the same function the
  product page calls) and keeps `shown_figure(row)`: the screen's choice (`marketPrice` in
  `static/catalogue-browser.js`) reduced to its first amount: checked UK asking average, sold value,
  UK asking median, regional sales (the lowest when several), guide, dated last-known amount, and the
  Drop Rate estimate when its display switch adds it. `tests/ui/catalogue-shown-price-parity.cjs`
  renders the same fixture rows on the real page and checks the tile shows the same amount.
- The fill runs in the daily catalogue pass after the price jobs: a new sweep 12 hours after the
  last one, or as soon as a daily price job has finished since. 200 rows per transaction, up to
  100,000 rows per pass (`TCG_SQL_VALUE_SORT_PASS_ROWS`); a failed batch keeps the earlier ones and
  the next pass (after an hour) resumes from the receipt's cursor. Rows a complete sweep did not see
  are deleted. Each pass writes a receipt.
- A value page: one query reads the page's keys (priced rows by figure, equal figures by key, then
  unpriced rows by name), then the page's rows are read bounded to their own printings and
  decorated as on any page. A row always shows its fresh figure; if it differs from the stored one
  that placed it, `CATALOGUE_SHOWN_VALUE_DRIFT` is logged with the count.
- Not on this path (previous order kept): a typed search, saved keys, "in my collection" / "not
  in my collection", comics, manga, sports, figures and browse groups.
- A printing added after the last sweep is missing from value pages until the next sweep (at most
  about 12 hours); one removed since is skipped (the page is one row shorter).

Measured 19 Dec 2026. Production, read only: One Piece value page with `category=TCG` as today
4,811 ms (EXPLAIN ANALYZE, 2.5 M buffers, mostly the link join). The new path's row read for a
40-row Pokemon page bounded to its printings: 17.9 ms execution + 19.2 ms planning (3,686
buffers). The fill's population read (76,191 rows) 727 ms. Local PostgreSQL 16 with 76,379 rows
at production counts (Pokemon 37,281 cards + 2,954 sealed): key page for a whole game 0.3-0.8 ms
(Pokemon, One Piece, Naruto, all games, one set, one language); offset 2,000 18 ms; offset 31,000
(the unpriced tail) 106 ms.

## Not done

- Without `TCG_SQL_VALUE_SORT_ENABLED` (or before its first complete sweep) the database library
  still orders by its stored guide or sold value (a UK asking average replaces the guide on about
  670 printings after the page is read, so those rows can look out of place) and takes seconds with
  `category=TCG` (4.8 s for One Piece).
- The screen does not yet show the Drop Rate estimate (`drop_rate_estimate`); with its display
  switch on, such a row is placed by its estimate but its tile still reads "Value unavailable".
- Regional sales fetched on demand into one server's memory are not seen by the fill; only the
  stored ones are.
