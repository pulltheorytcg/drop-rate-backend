# Comics: Marvel/DC crossovers under both publishers (24 Dec 2026)

Owner, 24 Dec 2026: a comic is filed under whoever published it; a Marvel/DC crossover can sit
"under both". Switch: `TCG_COMICS_CROSSOVER_BOTH_ENABLED`, default off. Display grouping only:
no migration, and no row, system code, owner, stock, price or Shopify record is changed.

## What it does (`backend/app/comic_crossover.py`)

- A comic filed as `MARVEL_COMICS` whose own publisher fact
  (`tcg.comic_printing_details.attributes->>'publisher'`) also names DC is listed when browsing
  DC: the DC publisher tile, `browse_group=DC`, `system_code=DC_COMICS`, DC set tiles and their
  counts. The mirror holds for a `DC_COMICS` comic that also names Marvel.
- It is still listed under its own publisher, keeps its own system code and its own group label
  (`browse_group` in its details stays its real publisher). An unfiltered comics list, the Comics
  tile count and the two plain searches show it once.
- `OTHER_COMICS` and manga are never crossovers. A comic hidden by
  `TCG_COMICS_MARVEL_DC_ONLY_ENABLED` stays hidden even if its publisher text names Marvel or DC.
- The rule only widens which publisher list an already-visible comic appears in: the catalogue's
  existing gates (release date, `HIDDEN_OUT_OF_SCOPE`, RLS, owner stock) apply unchanged.

## The publisher test

The publisher text is split into separate names at `;`, `/`, `&`, `,` and ` and `; each name is
lower-cased with its spaces tidied (ASCII text only). A name must equal a reviewed alias:
`marvel`, `marvel comics` for Marvel; `dc`, `dc comics` for DC. "DC Thomson", "Marvelous",
"Marvel DC" (no separator) and non-text or non-ASCII facts do not match. New aliases need review.

## Where it applies

- `catalogue_browse_groups.group_predicate`: the MARVEL and DC groups gain one bracketed branch,
  inside the product and set queries, before sorting and paging. Off: identical query text.
- `comic_crossover.browse_scope`: a Marvel-only or DC-only list (`system_code=DC_COMICS`, with or
  without `browse_group=DC`) is answered as `system_code=COMICS&browse_group=DC`. Grouped lists
  are always current SQL, so the published file index and set directory never answer them and
  need no change. A set tile keeps its own system: under DC a crossover's set is its own tile
  (system `MARVEL_COMICS`), counting only the crossover issues, and opening it with
  `browse_group=DC` lists exactly those.
- `validate_browse_group`: while on, `MARVEL_COMICS` may be asked for group `DC` and `DC_COMICS`
  for `MARVEL` (needed to open such a tile). Off: still refused (422).
- Plain searches (seller import search, `/api/v1/catalogue/search`) do not filter by publisher;
  nothing changes there.

## Known limit

A crossover set tile opened from a DC list without `browse_group` (only possible by calling the
API with `system_code=DC_COMICS`; the app always sends the group) lists that Marvel set as it is
today, which can include its non-crossover issues.

## Production (read only, 24 Dec 2026)

The rule's own SQL, run as a SELECT on production, matches exactly one Marvel/DC comic: "DEADPOOL BATMAN #1", `MARVEL_COMICS`, publisher "Marvel; DC", NEEDS_REVIEW, one
DRAFT item. With the switch on it would be listed under both Marvel and DC.

## Tests

`tests/test_comic_crossover.py`, `tests/comic_crossover_postgres.py` (real PostgreSQL and
`--pglite`: switch off unchanged, both groups, once in all comics, look-alikes, paging, set tiles
equal their lists, two owners, hidden other comics, manga, searches, no row changed).
