# Page improver: weekly tests of search titles and descriptions

Code: `backend/app/page_improver.py`. Switch: `TCG_PAGE_IMPROVER_ENABLED` (default off).
Database: `20261230200000_page_improver_tests.sql`. It also needs `TCG_CARD_PAGES_ENABLED` on, because the
nightly card-page job is what puts a changed title on a page and takes it off again.

No AI is involved. Wordings are fixed templates, and every decision is a rule on Google Search Console figures.

## What a test is

One wording on up to 10 pages, judged together, against pages that are left alone (**holdouts**).
A single card page gets too few searches to be judged alone.

One page in three is a holdout for good, decided by its address, not by chance on the day. Holdouts pass the
same entry rules as the changed pages. If the whole site rises, or poor pages simply recover, both sides move
and the wording gets no credit.

## Which pages can be tested

All of these, on the last 28 days of figures:

- at least 10 impressions, average position 3 to 20, fewer than 3 clicks per 100 impressions;
- no live test change on the page, and no change to it of any kind in the last 56 days;
- that field not tested in the last 12 weeks, and no kept wording on it;
- the page exists, is open to Google, and the wording fits without being cut.

A test starts only when each side has at least 3 pages and 250 impressions. Nothing starts until there are 28 days
of search history, at least 24 of them with data.

## How a test is judged

The first 7 days after the change are not counted (nightly write, then Google reading the page again). Then 28
days are compared with the 28 days before the change: always two windows of the same length. The review comes 38
days after the start.

The main figure is the **click rate ratio**: how the changed pages' clicks per impression moved, divided by how
the holdouts' moved. 1.0 means no difference.

| Result | Rule | What happens |
|---|---|---|
| Clear win | ratio 1.2 or more, z 1.28 or more, clicks not down against the holdouts | kept |
| Clear loss | ratio 0.83 or less with z -1.28 or less; or impressions halved against the holdouts | reverted |
| No clear difference | enough data, neither of the above | extended once (56-day windows, review at day 66), then reverted |
| Not enough data | under 100 impressions on either side in either window, under 10 clicks on a side, or under 3 pages left | extended once, then reverted |
| Pages gone | no changed page left to judge | reverted |
| Search data stopped | no figures 28 days after the review date | reverted |

z of 1.28 is about 90% one-sided confidence. **About 1 useless wording in 10 will still pass at a review**, and
up to 2 in 10 over a test that is extended. That is why one win changes nothing beyond its own pages.

A page that is gone, closed to Google, changed by someone else, or not showing the wording is left out of the sums.
If the test is kept, that page still goes back to its built text.

## How it scales

- **Start:** at most 10 pages changed in any 7 days.
- **A wording that wins:** 3 or more decided tests with 60% or more kept. It goes first, may use 20 pages per test,
  and adds 10 pages to the weekly cap.
- **Ceiling:** 50 pages in any 7 days. The database enforces this too.
- **A poor wording:** 5 or more decided tests with 20% or fewer kept. It is retired. Pages it won stay as they are.

Only wins, losses and "no clear difference" count as decided. Running out of data is not held against a wording.

## Why a price cannot go stale

Card wordings store the token `{price:£0.00}`, not a figure. The nightly job fills it from the page's own price.
With no price, it skips the change and the built text comes back. The database refuses a stored figure. The £0.00
inside the token makes older code (a rolled-back deploy) reject it too, so the raw token never reaches a page.
Set wordings hold no price and no count. No wording names a price source, a date or "sold" prices.

## Reading the report

`GET /api/v1/founder/page-improver` changes nothing. `POST /api/v1/founder/page-improver/apply` with
`{"confirm": "APPLY_PAGE_TESTS"}` runs one pass now under the same caps. It works with the switch off, but then
nothing reviews those tests until it is run again.

- `status`: `OK`, `MIGRATION_NOT_APPLIED`, `NO_SEARCH_DATA`, `NOT_ALLOWED` or `FAILED`.
- `scored.decisions`: each due test with its decision, `numbers` and any pages left out and why.
  `scored.waiting`: due tests that cannot be judged yet.
- `proposed.status`: `OK`, `WAITING_FOR_HISTORY`, `CARD_PAGES_OFF` or `SHOPIFY_NOT_AVAILABLE`.
- `proposed.tests`: what would start; `shows` is the text a searcher would see.
- `proposed.skipped`: pages left out, counted by reason.
- `proposed.not_started`: wordings with no test. `NOT_ENOUGH_DATA` gives the impressions found and needed.
- `proposed.variants`: each wording's wins, losses and state (`TESTING`, `SCALED`, `RETIRED`).

## Limits

- Google often shows its own title instead of ours. Search Console does not say when, so this weakens every test.
- The hand-run functions from 13 Dec still work. Changes with `made_by = 'page-improver'` belong to a test: closing
  one by hand takes that page out of its test.
- Changing the holdout rule moves pages between the two sides, so do it only when no test is running. A reworded
  template needs a new key.

Rollback: turn the switch off, then follow the note at the top of the migration.
