# Comics: Marvel and DC only (24 Dec 2026)

Owner, 24 Dec 2026: "also with comics, lets only keep Marvel and DC comics, remove all the other
excessive comics". Hidden, not deleted. Switch: `TCG_COMICS_MARVEL_DC_ONLY_ENABLED`, default off.
No migration, no row changed. Turning it off restores everything.

## What was hidden already

Migration `20261204210000_hide_out_of_scope_books.sql` (owner decision 4 Dec 2026) set the profile
status `HIDDEN_OUT_OF_SCOPE` on 547 of the 548 `OTHER_COMICS` products and 657 manga. It kept Image
and Dark Horse single issues, anything a seller held, and it does not cover comics added later.

Measured read only on 24 Dec 2026: one non-Marvel/DC comic is still visible in browse, "DEADPOOL
BATMAN #1", one seller's DRAFT item, publisher recorded as "Marvel; DC", filed as `OTHER_COMICS`.

## What the switch adds (`backend/app/comic_scope.py`)

- **Browse, search, set tiles, counts:** the rule sits beside the 4 Dec line in the catalogue query,
  before sorting and paging. It is applied in `catalogue_r2_live.fetch`, which every catalogue page
  passes through. The published file index is unchanged and is filtered per request.
- **Indie and Other tiles:** not offered. A direct `browse_group=INDIE` or `OTHER` request answers
  200 with an empty page (or the owner's own hidden comics).
- **Two plain searches the 4 Dec hide never covered:** the seller import search and
  `/api/v1/catalogue/search`. Founders still find everything in the second one.
- **eBay asking look-ups:** no non-Marvel/DC comic is queued. Stored prices are kept.

## Still visible

- A hidden comic in an owner's stock, to that owner only. Inventory, orders, listings and
  settlement do not read this rule.
- Saved items and direct links (requests by exact key).
- Scanning or typing a barcode: unchanged. The comic is identified as itself and can be added to the
  seller's own stock; other people do not see it.

## Open decisions

- Refuse non-Marvel/DC comics at scan/add, or keep accepting them as private stock (today).
- A Marvel and DC crossover is filed as `OTHER_COMICS`, so it is hidden from other people. Refiling
  "DEADPOOL BATMAN #1" is a data correction and needs approval.

## Tests

`tests/test_comic_scope.py`, `tests/comic_scope_postgres.py` (real PostgreSQL: current SQL, snapshot
and file-index routes, two owners, paging, counts), `tests/ui/catalogue-browser-categories.cjs`.

Crossovers listed under both Marvel and DC: docs/COMICS_CROSSOVER_BOTH_20261224.md (switch off).
