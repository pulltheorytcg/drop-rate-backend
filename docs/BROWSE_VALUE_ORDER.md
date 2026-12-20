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
- When the fill runs (rescheduled 20 Dec 2026: production swept once, at 19:17 UTC on 19 Dec, and
  not again for over seven hours, because a new sweep waited 12 hours unless one of four guide jobs
  finished, and none of the feeds that ran that evening counted). It is checked by the catalogue
  worker (`catalogue_maintenance.run_loop`) once after boot and straight after every daily pass,
  whether that pass finished, failed or returned early, under its own lock. Whether a sweep is due
  is decided only from the stored receipts, so a restart changes nothing:
  - every 3 hours at the latest (`TCG_SQL_VALUE_SORT_REFRESH_MINUTES`, 60-720);
  - as soon as a price feed has finished since the last sweep began, at most once an hour
    (`TCG_SQL_VALUE_SORT_MIN_GAP_MINUTES`, 15 up to the refresh age). Feeds: the guide, value,
    model, CardTrader exact-link and PokeWallet jobs in `tcg.catalogue_job_runs`, the Drop Rate
    estimates (`tcg.drop_rate_estimate_runs`) and eBay asking runs that made requests
    (`tcg.reference_asking_runs`). A feed that cannot be read is skipped;
  - when the estimate display switch differs from the one the last sweep used.
  When nothing is due the check reads three small receipts, not the library;
  `CATALOGUE_SHOWN_PRICES_SKIPPED reason=...` is logged at most hourly.
  `CATALOGUE_SHOWN_PRICES_STALE` (error) is logged when the last complete sweep is within an hour
  of its two-day life.
- Single flight: one pass per process (asyncio lock) and one across processes (advisory lock
  847220141), so overlapping deployments never sweep together; a pass that finds either held does
  nothing. 200 rows per transaction with a 50 ms pause between batches
  (`TCG_SQL_VALUE_SORT_BATCH_PAUSE_MS`), up to 100,000 rows per pass
  (`TCG_SQL_VALUE_SORT_PASS_ROWS`). The first production sweep took 165 s for 76,191 rows (about
  0.43 s per 200-row batch); with the pause about 3 minutes, on the job pool, not the request pool.
  A failed batch keeps the earlier ones and every row of the previous sweep; pages keep using the
  last complete sweep; the next pass (after an hour) resumes from the receipt's cursor. A process
  killed mid-pass writes no receipt; the next pass starts a new sweep over the same rows. Rows a
  sweep did not see are deleted only when that sweep completes. Each pass writes a receipt.
- A value page: one query reads the page's keys (priced rows by figure, equal figures by key, then
  unpriced rows by name), then the page's rows are read bounded to their own printings and
  decorated as on any page. A row always shows its fresh figure; if it differs from the stored one
  that placed it, `CATALOGUE_SHOWN_VALUE_DRIFT` is logged with the count.
- Not on this path (previous order kept): a typed search, saved keys, "in my collection" / "not
  in my collection", comics, manga, sports, figures and browse groups.
- A printing added after the last sweep is missing from value pages until the next sweep (at most
  about 3 hours); one removed since is skipped (the page is one row shorter).

Measured 19 Dec 2026. Production, read only: One Piece value page with `category=TCG` as today
4,811 ms (EXPLAIN ANALYZE, 2.5 M buffers, mostly the link join). The new path's row read for a
40-row Pokemon page bounded to its printings: 17.9 ms execution + 19.2 ms planning (3,686
buffers). The fill's population read (76,191 rows) 727 ms. Local PostgreSQL 16 with 76,379 rows
at production counts (Pokemon 37,281 cards + 2,954 sealed): key page for a whole game 0.3-0.8 ms
(Pokemon, One Piece, Naruto, all games, one set, one language); offset 2,000 18 ms; offset 31,000
(the unpriced tail) 106 ms.

## Pictured products first (20 December 2026; `browse_pictures.py`)

Owner: products we hold no picture for are not hidden ("They still are on there"); the default order
should lead with what people can see. Switch `TCG_BROWSE_PICTURE_FIRST_ENABLED` (default off).

- **When:** only when nobody chose an order and the default order is a value order
  (`TCG_BROWSE_DEFAULT_VALUE_ORDER`), with no search text, not "in my collection", not saved keys.
  A chosen order, a search, set lists (the set tiles), counts, direct links, add-to-collection and
  scan results are unchanged. Nothing is removed from any list or count.
- **Order:** picture shown, then not known, then none; inside each group exactly the order above
  (priced by value, then unpriced by name).
- **Database library:** the shown-price sweep stores each row's picture state beside its figure
  (`tcg.catalogue_shown_prices.picture_rank`: 0 shown, 1 not measured, 2 none; migration
  `20261220200000_catalogue_shown_picture_rank.sql`, not applied). It is read from the decorated row
  the browser shows (`coalesce(image_url, approved picture)`), so no picture rule lives in SQL and no
  outbound call is made. A page reads one index range per group (`catalogue_shown_prices_picture_value`,
  `..._picture_unpriced`); today's page is 2.2 ms on production (EXPLAIN ANALYZE, Pokemon page one).
  The first sweep after the switch is turned on records the state (`report.picture_rank`); until a
  complete sweep has it, and whenever the stored order is not used, the order is today's.
- **File catalogues:** Magic and Lorcana by their stored Scryfall / Lorcast id, Yu-Gi-Oh! by our stored
  copy list (unreadable: not known), football by a verified stored copy of the card's checklist picture
  (otherwise not known), other files (figures, baseball) none. A set or other list of up to 10,000
  keys is ordered this way throughout. A whole game orders its priced rows this way and keeps its
  unpriced tail in name order after them; if 20,000 guides are read without filling the page with
  pictured rows the page keeps today's order (`BROWSE_PICTURE_FIRST_WALK_LIMIT` is logged).
- **Football and CardSight:** the CardSight display cache is not read for this. Its own table note says
  it is never used as evidence or coverage; using its match and miss rows for ordering needs that
  reading of the terms confirmed first.
- **Sports and figures merged with database rows:** ordered in memory after the merge (at most 5,000
  rows), the same groups.
- **Release order:** apply the migration, turn the switch on for the API and the scheduler, wait for a
  complete sweep receipt with `report->>'picture_rank'='true'`.
- **Tests:** `tests/test_browse_pictures.py` (the stored page SQL and index use on PostgreSQL with
  `CATALOGUE_SHOWN_PRICES_TEST_DSN`; the file catalogue order on real catalogue files, and on
  PostgreSQL with `R2_VALUE_SORT_TEST_DSN`).

## Not done

- Without `TCG_SQL_VALUE_SORT_ENABLED` (or before its first complete sweep) the database library
  still orders by its stored guide or sold value (a UK asking average replaces the guide on about
  670 printings after the page is read, so those rows can look out of place) and takes seconds with
  `category=TCG` (4.8 s for One Piece).
- The screen does not yet show the Drop Rate estimate (`drop_rate_estimate`); with its display
  switch on, such a row is placed by its estimate but its tile still reads "Value unavailable".
- Regional sales fetched on demand into one server's memory are not seen by the fill; only the
  stored ones are.
