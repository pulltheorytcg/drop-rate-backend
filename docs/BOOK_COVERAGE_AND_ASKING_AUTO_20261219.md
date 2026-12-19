# Comics and manga: what the app shows, and the automatic asking-price pass (19 Dec 2026)

Owner goal: pictures and prices on 90% of everything. This note covers the 1,591 comic and manga
rows in `tcg.catalogue_products`. No migration. Two switches, both off by default.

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

## Not built: needs a decision

- **PriceCharting** has comic and manga guides. Its terms forbid sharing price data through apps
  without written permission; API access is on the Legendary plan ($49 a month on 19 Dec). Its
  guides also mix printings (see `BOOK_ARTWORK_AND_PRICE_STATUS_20261017.md`).
- **Publisher list price** (shown as "list price", not market value) would cover in-print volumes
  but needs a source: Penguin Random House's API (key and terms) or a paid ISBN service.
- **eBay.com (US) asking prices** for these mostly US editions: the owner's rule is eBay UK.
- **Publisher covers by ISBN** where Open Library has none (VIZ and Penguin Random House serve a
  cover at an ISBN address): the reuse right is unreviewed (`reuse_rights_status: PENDING_REVIEW`).

## Tests

`tests/test_book_coverage.py` (13) and `tests/test_book_asking.py` (+9): switch off, happy path,
retry asks nothing again, day's calls used up, unsaveable answer, provider failure, database
failure (earlier saves kept), bulk hold, no credentials, hidden rows kept apart, changed edition,
two mappings, strict reading of the source reply, failed batch keeps earlier answers.
