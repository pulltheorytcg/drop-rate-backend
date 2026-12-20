# Comics and manga: what the app shows, and the automatic asking-price pass (19 Dec 2026)

Owner goal: pictures and prices on 90% of everything. This note covers the 1,591 comic and manga
rows in `tcg.catalogue_products`. Three switches, all off by default; one migration (US step only).

## Measured live on 19 Dec (read only)

| | Rows | Publisher cover (shown) | Open Library cover offered | No cover rule | Has ISBN | Price look-up ready | Price shown |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Visible to sellers | 387 | 47 | 337 | 3 | 376 | 374 | 0 |
| Hidden as out of scope (owner decision 4 Dec) | 1,204 | 0 | 1,203 | 1 | 1,204 | 1,199 | 0 |

Visible by line: Manga 148 (37 publisher + 111 offered), Marvel 138 (6 + 130, 2 none),
DC 100 (4 + 96), other 1 (none). Hidden rows are measured as they would read if un-hidden.

- **Covers are not in `tcg.media_assets` and never were.** They are decided per request:
  a reviewed publisher cover (`book_artwork`, served by our thumbnail route) or a community cover
  that the browser loads from Open Library by the exact imported edition id
  (`book_community_artwork`). The app offers a cover for 384 of 387 visible rows (99.2%).
- **"Offered" is not "shown".** Where Open Library holds no picture for that edition the browser
  gets a 404 and shows the placeholder. How many of the 337 that is has never been counted; the
  only evidence is a 12-cover sample on 27 Oct (11 loaded). The source check below counts it.
- **The 3 visible rows with no cover** are seller-entered Deadpool / Batman #1 single issues
  (2 held in stock): no ISBN, identity `NEEDS_REVIEW`.
- **Prices: none shown.** The asking look-up (`book_asking`) was run once, by hand, on 6 Dec:
  10 editions, 22 eBay calls, 1 found (Slam Dunk vol. 1, one listing, £10.11) and 9 with no exact
  listing. The found price lapsed on 13 Dec because nothing runs the look-up again.
- The 4 visible rows with stock are single issues with no ISBN, so the ISBN look-up cannot
  price any book a seller holds today.

## What was built

1. **`GET /api/v1/founder/book-coverage/report`** (`book_coverage.py`, founder only, read only).
   Runs the app's own cover rules and the look-up's readiness rule over every book row and
   reports the table above, by line, visible apart from hidden, plus the visible rows with no cover.
   `?check_source=true` (needs `TCG_BOOK_COVER_SOURCE_CHECK_ENABLED=true`) asks Open Library's
   Books API, 50 edition ids a request (7 requests; visible books only, hidden rows are never asked
   about), whether each offered edition has a cover, and reports `cover_shown`. It reads edition facts only; no image
   is requested, kept or mirrored. Unreadable or missing answers count as unknown. Kept in the
   process for a day. Terms relied on: <https://openlibrary.org/dev/docs/api/books>,
   <https://openlibrary.org/dev/docs/api/covers> (no crawling of the Covers API; not used here).
2. **Automatic asking-price pass** (`book_asking.auto_pass`, called from
   `catalogue_maintenance.daily_pass`; `TCG_BOOK_ASKING_AUTO_ENABLED`, default off). The same
   queue, checks, table and shared 500-call day as the founder's run button; at most 60 editions
   and five minutes a pass; saved results are no longer due, so a retry asks nothing twice. Stops
   on the day's limit, the ledger, the bulk hold or a provider fault and keeps what it saved.

## What the pass can reach

374 visible editions can be looked up. At the 6 Dec rate (2.2 calls an edition) the first full
round is about 820 calls: two days inside the 500-call day. Found prices are re-checked weekly,
misses fortnightly: under 100 calls a day after that.

The only evidence for how many will be found is the 6 Dec run: 1 of 10, with one listing. On that
evidence this path will price roughly one visible edition in ten, and almost none with three
listings. Most visible rows are 2000-2009 US collected editions and manga volumes that few UK
sellers list by ISBN. 90% is not reachable from exact-ISBN eBay UK asking prices.

## Scope (owner, 19 Dec): the 387 visible books only

The 90% target is over the 387 visible books. Nothing here spends a call on a hidden row: the
asking look-up's readiness rule refuses `HIDDEN_OUT_OF_SCOPE` (0 of the 374 queued editions is
hidden) and the source check asks about visible books only. Nothing is deleted.

Where hidden books can still appear:

- **Search, browse, navigation and the published search index: not shown**
  (`catalogue_browser.SOURCE_CTE`, `catalogue_r2_live.chunk_sql`, `catalogue_r2_browse`,
  `catalogue_r2_navigation`).
- **Scanning or typing a hidden book's exact barcode still finds it**
  (`book_research.catalogue_candidates`, by design of the 4 Dec migration), and a seller can then
  add it. If independent comics
  are to be refused outright, this look-up is the place to change. Not changed here.
- **Founder counts included them:** `GET /api/v1/founder/library/coverage` counted all 1,591, which
  is where "1,591 comics with no picture" came from. It now leaves hidden books out. The daily
  `CATALOGUE_COVERAGE` receipt's `canonical_products` is a plain row count and still includes them.
- No hidden book is held by a seller and none has media (checked live 19 Dec).

## eBay US step (owner decision 19 Dec; `TCG_BOOK_ASKING_US_ENABLED`, default off; migration `20261219170000_book_asking_us_market.sql`, not applied)

Owner: "if that's the only place that we can get pricing, that's just what the market is... we can
build that route for comics and manga."

- **Order:** eBay UK by exact ISBN first, as before. Only an edition whose UK look-up found no exact
  listing is then looked up on eBay US (marketplace `EBAY_US`, items located in the US, priced in
  USD) by the same ISBN with every one of the same edition checks (ISBN on the listing, volume,
  binding, language, year, no lots, no signed or graded copies). A UK price is never replaced by a
  US one; a later UK price clears the US origin.
- **Three listings from three different sellers** before a US figure is kept (the UK keeps one).
  A converted foreign figure shown bare follows the card rule for asking prices, and its middle is
  then a real middle. Fewer is saved as "nothing found" for both markets and tried again in 14 days.
- **Item price only, no postage.** The UK figure is already the item price alone, and US-to-UK
  postage is not what a UK collector pays a UK seller.
- **Conversion:** ECB reference rate (`fx.EcbHistoricalFxProvider`, as the Cardmarket guides use),
  one fetch a pass. No rate, a rate older than 7 days or outside 0.3-1.5: no US call, no price.
- **Kept on the row:** `marketplace`, `source_currency`, `source_median_minor` (USD), `fx` (rate,
  source, dates), and each listing's USD price. `asking_*` stay GBP.
- **Budget and stops:** the same ledger job and 500-call day as the UK look-up, the same stop
  reasons, the same 60-edition / five-minute pass. Hidden books, changed editions and books with
  no ISBN are never asked about.
- **Release order:** code may deploy first. Switch on before the migration: the step reports
  `MIGRATION_MISSING` and asks nothing.
- **Hit rate: not measured.** `api.ebay.com` cannot be reached from the build container. To measure
  on 30 books once deployed, migrated and switched on, a founder sends
  `POST /api/v1/founder/book-asking/us-run` with `{"confirm": "RUN_BOOK_ASKING_US", "limit": 30}`.
  The answer gives `looked_up`, `found`, `not_found`; found / looked_up is the US hit rate. It asks
  only about editions the UK has already found nothing for (9 today; run the UK look-up first:
  `POST /api/v1/founder/book-asking/run` `{"confirm": "RUN_BOOK_ASKING", "limit": 50}`).
- **Display wording:** `catalogue_display_prices.read_book_prices` still describes every book asking
  figure as "eBay UK asking" in its `basis` and `reason`. That is untrue for a US row; those fields
  must be made market-neutral (the source-wording removal covers them) before the switch goes on.
- **Single issues** (12 visible, including all 4 stocked rows) have no ISBN and stay out. They would
  need the 17-digit issue barcode on the row (it names issue, cover and printing) and listings that
  carry it, or a variant-aware issue source; title matching cannot tell covers and printings apart.
- **Tests:** `tests/test_book_asking_us.py` (20).

## Not built: needs a decision

- **PriceCharting** has comic and manga guides. Its terms forbid sharing price data through apps
  without written permission; API access is on the Legendary plan ($49 a month on 19 Dec). Its
  guides also mix printings (see `BOOK_ARTWORK_AND_PRICE_STATUS_20261017.md`).
- **Publisher list price** (shown as "list price", not market value) would cover in-print volumes
  but needs a source: Penguin Random House's API (key and terms) or a paid ISBN service.
- **Publisher covers by ISBN** where Open Library has none (VIZ and Penguin Random House serve a
  cover at an ISBN address): the reuse right is unreviewed (`reuse_rights_status: PENDING_REVIEW`).

## Tests

`tests/test_book_coverage.py` (13) and `tests/test_book_asking.py` (+9): switch off, happy path,
retry asks nothing again, day's calls used up, unsaveable answer, provider failure, database
failure (earlier saves kept), bulk hold, no credentials, hidden rows kept apart, changed edition,
two mappings, strict reading of the source reply, failed batch keeps earlier answers.

## 20 Dec 2026: eBay US was never asked (fixed in code, not yet deployed)

Measured read only at 02:45 UTC: 239 asking rows, all `EBAY_GB` (204 `NO_EXACT_LISTINGS`, 35
`AVAILABLE`), none `EBAY_US`, with both switches on. 387 visible books, 374 look-up ready (13 single
issues have no ISBN), 135 never looked up.

- **Cause.** The pass ran the UK queue first, up to the 60-edition bound, and gave eBay US what was
  left of that bound. While more than 60 UK editions were due, that was nothing: the US step got
  `limit=0` and reported `NOTHING_DUE` with 59 (19 Dec 18:57) and 159 (20 Dec 00:09) editions
  waiting. The next pass then spent the rest of the book line's own 500-call day on the UK
  (500 `BOOK_ASKING_PRICE_V1` calls between 00:06 and 00:19 UTC on 20 Dec, about 4.3 calls an
  edition) and every later pass stopped on `DAILY_CALL_LIMIT`, which skips the US step. So US was
  starved until the whole UK queue was drained. The 500-call cap is the books' own (no other job
  shares it), the ECB rate was never fetched and no US call was made.
- **Fix.** One pass, one 60-look-up bound and one 500-call day for both markets: an edition whose
  UK look-up has just found no exact listing is asked on eBay US straight away, in the same pass;
  editions the UK found nothing for earlier wait in a US queue that takes turns with the UK queue
  (one each, stock first). A provider refusal (429, access, outage) is remembered between passes
  for eBay's own wait (Retry-After, else an hour for a 429), so the next passes ask neither market.
  A US save that matches no waiting UK row changes nothing and is not counted. The book line's own
  cap being spent now reads `DAILY_CALL_LIMIT`, not `CALL_LEDGER_UNAVAILABLE`. No rule changed:
  exact ISBN, three sellers, item price only, ECB rate, fail closed. No migration.
- **Pace.** About 115 look-ups a day (500 calls at about 4.3 each). Left: 135 UK look-ups (each
  usually followed by a US one) plus 204 US look-ups: roughly 450 look-ups, four to five days.
- **Tests:** `tests/test_book_asking_us_turns.py` (14).

## 20 Dec 2026: books plan by eBay's own window, cards first (fixed in code, not yet deployed)

Measured read only (ledger `tcg.reference_asking_runs`): eBay's Browse allowance is 5,000 calls a
window that resets at 08:00 UTC (the card collector's receipts: `limit 5000`, `timeWindow 86400`,
`reset 08:00Z`). The book job counted its 500 by UTC calendar day, so it spent 500 between 18:54 and
19:59 UTC on 19 Dec and another 500 between 00:06 and 00:19 UTC on 20 Dec: 1,000 calls in one eBay
window. With the football sweep that pushed eBay to its limit and the card asking collector stopped
on `BROWSE_QUOTA_HEADROOM` at every run from 00:15 UTC. Owner rule: cards first.

- **Rule (shared with the football sweep).** The football fix (commit 51f407a7) moved into
  `backend/app/ebay_window.py` unchanged (`browse_window`, `plan_budget`, `resume_after`,
  `CARDS_FLOOR`); `football_listing_sweep` calls it with its own pass size and loop, so football
  behaves exactly as before. `book_asking.window_plan` uses the same functions.
- **Counted in eBay's window.** Before any call a pass reads eBay's own allowance (the analytics
  rate-limit call, not a Browse call) and counts this job's calls since eBay's window began
  (`WINDOW_USED_SQL`, reset to reset). The 500 share can be spent once a window; the ledger's own
  500 a UTC day still applies too. Replay of 20 Dec 00:06 UTC: 500 already spent since 08:00 UTC on
  19 Dec, so no call (`DAILY_CALL_LIMIT`).
- **Cards first.** No call that would take eBay's remaining allowance below the others' level pace
  to the reset (`(5,000 - 500) x share of the window left`) or the card collector's 500 headroom
  (`CARDS_FIRST`). Replay of 20 Dec 00:15 UTC (440 left): no call. eBay's answer unreadable or
  refused by the card collector's own validator: no call (`BROWSE_QUOTA_UNREADABLE`, fail closed).
- **Paced.** The automatic pass may spend what is due 30 minutes ahead (`PACE_SECONDS` 1,800):
  500 x 1,800 / 86,400 = 10.4, so about 11 calls are allowed at a time, at most 35 calls a pass
  (`PASS_MAX_CALLS`: five whole look-ups of 7). An edition is started only with 7 calls left in the
  pass, so a look-up is never cut off half way. The 60-look-up and five-minute bounds stay.
  Expected: 500 calls a window at about 4.3 calls a look-up (measured 19-20 Dec) is about 115
  look-ups (UK and US together) per eBay window, spread at about 21 calls an hour instead of 500 in
  twenty minutes. Simulated over one window with passes every six minutes: no hour above 32 calls
  and never more than the 500.
- **Back-off survives a restart.** A provider refusal stops the pass; a 429 waits for eBay's
  Retry-After, or without one for eBay's reset (it used to wait one hour); access refused 24 hours;
  an outage eBay's own wait (5 minutes). The wait is kept in this process and stored as a receipt
  row of `BOOK_ASKING_PRICE_V1` on the shared ledger: opened empty, closed `STOPPED`, no request
  charged, `report.resume_after`. Every pass reads the newest one first (`COOL_DOWN_SQL`) and asks
  nothing, not even eBay's allowance, until it has passed. If the receipt cannot be stored the wait
  is still kept in the process. No migration.
- **Founder runs.** `POST /run` (UK) and `POST /us-run` now follow the same window, floor and
  back-off. They are not paced (a founder asked for it now) but never spend more than the share
  left in eBay's window (`limit x 7` at most per run), and a 429 they meet is stored the same way.
- **Duplicate or concurrent passes.** One pass at a time in a process (`BOOK_ASKING_RUNNING`), and
  every call is checked first against this job's calls in eBay's window, read again from the
  ledger, so a founder run and the automatic pass (or two processes) cannot spend the share twice
  (`EBAY_WINDOW_SHARE_USED`). The dry-run report shows `calls_used_in_ebay_window`.
- **Not changed.** No matching, identity or price rule; no cap raised (500 share, 60 look-ups,
  7 calls a look-up).
- **Other eBay consumers on the ledger** (read only, not changed): the book listing context on
  screens (`BOOK_LISTING_CONTEXT_V1`, 46 calls 17:00-22:00 UTC on 19 Dec) counts its own 500 per UTC day in the
  process and does not read eBay's window; the graded check (`GRADED_ASKING_V1`, 200 a UTC day,
  `TCG_GRADING_DAILY_CALLS`) counts the UTC day and keeps the collector's daily headroom but does not
  read eBay's window; figures (`FIGURE_MARKET_V1`, switched off; 24 calls at 19:00 UTC on 19 Dec) count the UTC
  day. None is a trivial change; listed for a follow-up.
- **Tests:** `tests/test_book_ebay_window_and_backoff.py` (27); the 429 test in
  `tests/test_book_asking_us_turns.py` now expects eBay's reset; the book test fixtures supply a
  synthetic eBay allowance.
