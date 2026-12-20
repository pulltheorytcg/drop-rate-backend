# Football prices from matched UK eBay listings (20 Dec 2026)

Owner request (20 Dec 2026): "okay so with football, lets get the prices". Standing decisions
applied: we build our own prices from eBay listings; a price is a bare figure on collector and
seller screens; founder screens may show source, method and date; browse is highest value first
with unpriced last; cards come first on the eBay allowance.

Status: code and tests in the repository, every switch off, migration
`20261220100000_football_listing_prices.sql` **not applied**. Nothing has been written to
production. Pictures for football are a separate workstream.

## What existed

`football_listing_sweep.py` stores every live UK fixed-price listing it can tie to one exact
checklist card (title rule in `docs/FOOTBALL_LISTING_SWEEP_20261219.md`) in
`tcg.football_listing_observations`. Nothing read them: no price store, no display path. Every
football card showed no value; the coverage receipt counted the line as `pricing_feed: NONE`.

## The rule (`backend/app/football_prices.py`, `price_printings`)

Per exact printing: checklist card (`sportscardchecklist:<id>`) + parallel + print run, raw only.
A parallel is its own printing and is never priced from its base card or the other way round; two
print runs of one parallel are two printings. The figure is the **existing card asking rule**,
`reference_asking_estimator.aggregate_comparables`, unchanged: one listing per seller (that
seller's lowest delivered price), MAD/20% outlier cut, three or more independent sellers left, the
spread limits (range over 50% and over £3, or middle half over 35% and over £3, is no price),
middle delivered price (item + postage). Inputs:

* observations from the last three days only (`reference_asking_estimator.TTL`, the card asking
  life); a listing seen on several days counts once, at its newest price;
* graded listings never count (slabs are a later, separate tier);
* condition: the sweep keeps search summaries, which carry eBay's condition ("Ungraded", "New",
  "Used") but no card-condition item specific. A listing counts when eBay says Ungraded or New and
  its title names no worse condition (the card rule's played / good / excellent / poor / damaged
  words, crease words, "not mint"). **Difference from the card rule:** trading cards also need a
  positive "Near Mint/Mint" word; football titles almost never carry one, so it is not required.
  Lead decision if this is not acceptable (see "Decisions" below);
* malformed rows (bad ids, prices, seller hash, times in the future or without a time zone, print
  run 0) are refused and counted, never repaired;
* a card whose own printing appears under two print runs is left blank (`AMBIGUOUS_OWN_PRINTING`).

Stored per printing in `tcg.football_listing_prices`: price (GBP pence), middle-half range, observed
low/high, seller count (before and after outliers), confidence, basis
`RAW_UK_EBAY_ASKING_DELIVERED`, method `FOOTBALL_EBAY_UK_ASK_V1`, evidence window, up to 40 item ids
with their delivered prices, run id, `computed_at`, and `expires_at` = oldest kept listing's
sighting + three days. A shown price is never older than the card asking life.

## Replay on today's data (production, read only, 20 Dec 2026 ~13:30 UTC)

The rule above written as one SELECT (same order of steps; `percentile_cont` = the Python median
and quartiles) over `tcg.football_listing_observations` (5,253 rows, 19 Dec 19:03 → 20 Dec 13:25):

| Step | Count |
|---|---|
| Raw observations in the 3-day window | 5,237 (16 graded left out) |
| After the condition rule | 5,222 (14 "Used", 1 "Unspecified" refused) |
| Exact printings seen | 3,422 |
| Printings with 3+ sellers before outliers | 364 |
| 3+ sellers after outliers | 277 |
| **Priced (spread limits passed)** | **237 printings on 231 cards** |
| of which the card's own printing (a catalogue row shows it) | 227 |
| of which parallels (stored, not yet shown: parallels are not catalogue rows) | 10 |
| Held back by the spread limits | 40 |
| Median price of the priced printings | £2.41 |

227 catalogue rows of 130,378 is **0.17%** of the football checklist. With the sweep as it runs
today these prices also expire three days after the line was read, and a fully swept line rests
seven days, so without the change below a priced row would show its figure at most 3 days in 7.

## Display (`TCG_FOOTBALL_PRICES_DISPLAY_ENABLED`)

* **Catalogue browse, search and the details sheet** (`r2_first_service.browse` →
  `football_prices.attach_prices`): one indexed read per page (`reference_key = any(page keys)`,
  partial index `football_listing_prices_row`). The row's own printing (no parallel, print run
  equal to the row's) fills `market_value_minor` exactly as a Cardmarket guide or a Funko asking
  price does, so `catalogue-browser.js` prints the bare figure ("£64.99"), the sheet's
  "Price basis" says "Raw", and the value order ranks it. A row that already has a value is never
  overwritten. `market_value_source` (`DROP_RATE_FOOTBALL_UK_ASKING_V1`) and the
  `football_price` object (basis, sellers, dates) stay in the payload for founder screens.
* **Collection, inventory and scan suggestions** (`football_prices.add_to_held_items`, called
  beside the Drop Rate estimate in `owner_inventory.py`, `owner_portal_api.py`, `api.py`,
  `recognition.py`): a raw football copy whose catalogue row is linked to its checklist card
  (`tcg_private.r2_first_catalogue_links`) gets the separate object `football_price` when the row's
  own parallel and print run name exactly one stored printing (base: no parallel; a parallel: the
  same name and print run). `reference-value-display.js` (`footballFigure`, reached through
  `dropRateFigure`) prints it as the bare figure; `marketMinor` and `recommendedMinor` never read it.
  Founder screens (`reference-value-source.js`) say "UK asking (football, 3+ sellers): £X · N
  sellers" and give method and computed date. Production today has **no** held football copies, so
  this path is untested on real rows.
* **Value order**: file-stored value order (`r2_first_value_sort`) adds the football figure to its
  keyed page (a `left join` on the same index) and its walk (`union all` over the partial index
  `football_listing_prices_value`), using the same shown rule as the display. The whole football
  line (no set, no search) was served in name order by the paged browse; with the display switch
  and `TCG_R2_VALUE_SORT_ENABLED` on it is now priced rows by value, then the rest by name
  (`r2_collectible_browse.football_value_sort`). If more priced rows exist than one exclusion list
  holds (10,000), it falls back to name order rather than fail. Cost: one index walk over the
  priced rows (hundreds today), the existing name page for the tail; measured on a local Postgres
  16 the walk uses `Index Scan Backward using football_listing_prices_value`. Not measured on
  production (table not created). A set or search (at most 5,000 rows) was already merged and
  value-sorted in memory and now just has the figures.
* Never used for: Store Price, Shopify/eBay/Whatnot listings, settlement, payout, stock Market
  Value, portfolio or collection totals, coverage-free paths, sell or quick-sell prefill. Tests
  assert no money module imports it and the totals functions in the screens never read it.

## Coverage receipt

`catalogue_coverage_context`: while either football switch is on (and the table exists), the
`sportscardchecklist` source reports `pricing_feed: FOOTBALL_UK_ASKING_3_SELLERS`,
`market_value_coverage: EXACT_PRINTING_UK_ASKING`, `exact_prices` (current own-printing figures,
capped at released rows) and the rest as `NO_SOURCE`; `coverage_by_line` adds them to the line's
`exact` tier. Off: the receipt is unchanged.

## More volume within the allowance

Measured from the sweep's own receipts (read only, 19 Dec 19:03 → 20 Dec 13:25): 94,092 listings
read in about 470 calls, 5,409 matched (5.7%). Rejections: LINE_NOT_WRITTEN 34,068,
SEASON_NOT_WRITTEN 18,032, MULTI_ITEM_OR_NOT_THE_CARD 17,102, CARD_NUMBER_NOT_WRITTEN 9,216,
PARALLEL_MISMATCH 2,606, PLAYER_NOT_FOUND 2,271, SEASON_MISMATCH 2,212, SUBSET_NOT_NAMED 1,552,
others under 1,000. 27 of 229 staged lines have been read.

* **Query changes: not made.** The rejected titles are not stored (only counts), so a per-set or
  per-player query cannot be proved offline to cut LINE_NOT_WRITTEN or SEASON_NOT_WRITTEN; the
  same matching rule would still refuse titles that shorten the line name. Worth trying on a small
  share once someone can watch the receipts: Topps Premier League 2025-26 lists 94,202 items and
  eBay serves only the first 10,000 of a search, so per-subset queries would reach listings the
  sweep never sees.
* **Built: keep productive lines fresh** (`TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH`, default off,
  `football_listing_sweep.plan_lines`). A line with 1,000+ listings read and at least 1 match in
  20 is due again after 60 hours (inside the three-day price life) instead of seven days, after
  part-way sweeps and before never-swept lines, most matches per listing first. Same calls, same
  share, same cards-first floor, matching unchanged. On today's state: 9 lines qualify, 274 calls a
  cycle (about 110 a day), about 4,850 matches a cycle = 17.7 matches a call against 11.5 for the
  sweep so far. Without it the 227 priced rows disappear three days after each read.
* **Second admission tier (two sellers): not built.** Two sellers within 15% (or £1) would add 373
  printings today, but with two prices there is no outlier test, and the owner rule of 28 Nov is
  three independent sellers. Left for an owner decision.

### Allowance arithmetic (share per eBay window, `TCG_FOOTBALL_LISTING_SWEEP_DAILY_CALLS`)

Assumptions: 200 listings a call; 5.7% match today; ~0.5 priced printing per call on a first
read (237 from ~470 calls); a price lives 3 days, so steady coverage is set by how many calls go
into re-reading lines every ≤3 days; the 202 unread lines are estimated at ~15 calls each
(~3,000 calls; older seasons list less, not measured).

| Share per window | Calls a week | First read of all 229 lines | Calls per 3-day life | Steady priced rows (estimate) |
|---|---|---|---|---|
| 300 (today) | 2,100 | about 2.5 weeks (after the 110/day fresh cycle) | 900 | about 400–600 (0.3–0.5%) |
| 600 | 4,200 | about 1 week | 1,800 | about 900–1,200 (0.7–0.9%) |
| 1,000 | 7,000 | about 4 days | 3,000 | about 1,500–2,000 (1.2–1.5%) |

These are projections, not measurements. Cards first stays: the sweep never takes eBay's remainder
below the cards' line whatever the share. Suggestion for the lead: keep 300 until the first week of
price receipts is read; 600 is the most that keeps the whole line read inside the price life
without crowding other jobs. The asking-listing route cannot reach 90% of 130,378 cards: only 364
of 3,422 printings seen had three sellers at all.

## Switches (all default off) and release order

| Variable | Effect |
|---|---|
| `TCG_FOOTBALL_PRICES_ENABLED` | hourly job computes and stores prices (needs the migration) |
| `TCG_FOOTBALL_PRICES_DISPLAY_ENABLED` | figures on browse/search/details/collection/inventory/scan, value order, coverage |
| `TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH` | productive lines re-read every 60 hours |

1. Deploy (all off: nothing changes).
2. Apply `20261220100000_football_listing_prices.sql` through the migration gate.
3. `TCG_FOOTBALL_PRICES_ENABLED=true`; after about 20 minutes read the receipt:
   `select status,report from tcg.football_price_runs order by started_at desc limit 1`, or
   `GET /api/v1/founder/football-prices/status` (platform admin). Expect about 230 printings.
4. `TCG_FOOTBALL_PRICES_DISPLAY_ENABLED=true`; check a priced row in browse shows a bare figure.
5. `TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH=true`.
6. Only then consider the share.

Switch on before the migration: the job logs `FOOTBALL_PRICES_MIGRATION_MISSING` and writes
nothing; the display reads nothing.

## Migration and rollback

`database/migrations/20261220100000_football_listing_prices.sql`: `tcg.football_price_runs`,
`tcg.football_listing_prices`, an index on `tcg.football_listing_observations(observed_at)`, and
three security-definer functions (`open_football_price_run`, `record_football_listing_prices`,
`finish_football_price_run`; platform admin only, own RUNNING run). RLS forced; tcg_api selects
(prices: any signed-in user, like Cardmarket guides; runs: platform admin) and writes only through
the functions; no delete anywhere; a newer computation never loses to an older one; one RUNNING
run at a time (unique index; a run left RUNNING over 30 minutes is marked ABANDONED). Observations
are only read. Rollback block in the file header (drops only what the file creates). Both tables
are added to `tests/fixtures/tcg_api_production_grants.json` as select-only (`s`) ahead of the
apply, and to `NO_INSERT_FOR_TCG_API` in `tests/test_inserts_match_grants.py`; confirm with the
fixture's refresh query after applying. Contract test: `tests/football_listing_prices_postgres.py` (run against a local
Postgres 16 on 20 Dec: passes).

## Decisions / not verified / left out

* Lead/owner: the condition difference above (no positive "Near Mint" word required).
* Not verified on production: the migration, the job, the display, the value order and the
  coverage block (nothing applied). The replay is a SQL rewrite of the rule, not the Python code
  run on production rows; the Python rule is tested on synthetic rows.
* Parallel prices are stored but not shown in browse (parallels are not catalogue rows; the
  football-parallels list in the add form does not show prices yet). A held parallel copy shows
  its own figure when its catalogue row's parallel name and print run equal the stored ones.
* Scan suggestions that are checklist references with no catalogue row (`provider_id` only) get
  no figure; only suggestions with a linked catalogue row do.
* Graded football prices: not built.
* Public card pages: not wired.
