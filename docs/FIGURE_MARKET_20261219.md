# Funko Pop! list, prices and pictures from UK eBay listings (19 December 2026)

Status: code and tests in the repository, three switches off, migration
`20261219130000_figure_market.sql` **not applied**. Nothing has run against eBay: `api.ebay.com` is
not reachable from the build container, so every figure below marked "not measured" is exactly that.

## Where figures stood (production, read only, 19 Dec)

- File-stored catalogue: 4 hand-reviewed Funko references (`reviewed_figures`), no price, no picture.
- `tcg.catalogue_products`: 2 `FIGURE` rows (Good Smile Nendoroid), no price, no picture.
- Stock: **0** figure items in `tcg.inventory_items` in any status. No figure has ever been held.
- `tcg.catalogue_asking_prices`: 0 rows for `FIGURES`.

So the gap is the product list itself.

## Sources looked at

| Source | What it has | Terms read | Result |
|---|---|---|---|
| eBay Browse API (already used by the asking collector) | Live UK listings: title, price, postage, seller, condition, item specifics, barcode, listing picture | Existing project use; the licence page (`developer.ebay.com/join/api-license-agreement`) could not be opened from the build container | **Used.** The list, the prices and the picture candidates all come from here |
| PriceCharting (allow-listed host) | Funko list with UPCs and prices | `pricecharting.com/page/terms-of-service`, `/api-documentation`, `/pricecharting-pro` (read 19 Dec) | **Not used.** API and CSV need the Legendary plan (USD 49 a month) and are "licensed for internal use only"; price data may not appear in an app others use without written permission. Not scraped |
| hobbyDB / Pop Price Guide | The largest Funko database, pictures, estimated values | `help.hobbydb.com` "Access to the hobbyDB API" (search result, not opened) | **Not used.** Paid API: one-off set-up from USD 1,200 plus monthly charges |
| funko.com | Official product pages | Host not reachable from the build container | **Not used.** No feed; not crawled |
| Cardmarket | Trading cards only | n/a | Has no Funko products (not probed again today) |

## How identity is kept exact (`figure_identity.py`)

A Pop! is one product only when the box number, every variant mark (chase, flocked, glow, metallic,
diamond, chrome, blacklight, translucent, pearlescent, scented, gold/silver/bronze, black and white,
art series, 6/10/18 inch), the exclusive sticker (none, one named retailer or convention, or plain
"Special Edition") and the character all agree. A chase is not the common figure; a Hot Topic
sticker is not a Special Edition sticker. Anything unclear is refused. Other product lines
(keychains, Pocket, Bitty, Soda, Rides, Deluxe, Moments, packs...) and signed, loose or damaged-box
items are refused.

## How the list and prices are built (`figure_market.py`)

1. One search per box number (`figure_identity.SEARCH_QUERY_TEMPLATE`, now "Funko Pop #1963"; UK, fixed
   price, up to 200 listings).
2. A variant nobody has admitted, offered by 3+ sellers, costs 3 item-detail calls. It is
   **admitted** only when 3 different sellers' item specifics agree on character and franchise.
   Contradicting sellers hold it. A barcode is recorded when 2+ sellers state the same one; a
   barcode two products share (a chase carries its common's) is never shown as either's.
3. Every listing that is exactly an admitted product is stored as an observation
   (`tcg.figure_market_observations`, append-only): the input for the Drop Rate price model.
4. Asking price = the existing shared estimate (`aggregate_comparables`): 3 distinct sellers, new in
   box, delivered, outliers removed; otherwise no price. Three-day life, like card asking prices.
5. Picture = the picture of the middle-priced listing the price was made from, shown as an eBay
   listing picture with a link to that listing (the app already shows eBay listing pictures this
   way for books). Own switch.

## Switches (all default off)

| Variable | Effect |
|---|---|
| `TCG_FIGURE_MARKET_ENABLED` (needs `TCG_ASKING_NO_CARDMARKET_FEED_ENABLED`) | The sweep runs after each quarter-hour asking run, with the calls that run has left, at most 8 |
| `TCG_FIGURE_MARKET_DISPLAY_ENABLED` | `figure_market.publish_products` may publish the admitted list as catalogue partition `ebay_observed_figures`; rows show their asking price |
| `TCG_FIGURE_MARKET_PICTURES_ENABLED` | Rows also show the linked eBay listing picture |

Order of release: code may deploy first (switches off: nothing changes, no eBay call). Sweep switch on
before the migration: the pass reports `MIGRATION_MISSING` and makes no call.

## Budget and honest timeline (arithmetic, not measured)

- Daily eBay ceiling 4,500 calls, shared. The sweep takes only what a run has left, at most
  8 x 96 = 768 a day.
- One full pass over box numbers 1-2,600 = 2,600 searches, plus 3 calls per new variant.
  If UK sellers list about 6,000 variants three-deep (a guess), the first pass is about 20,600
  calls: **about 4-6 weeks** at 500-768 calls a day.
- Keeping every price inside its three-day life needs about 870 calls a day for figures alone,
  which today's allowance does not leave. Either prices are refreshed about every 4-5 days, or the
  figure share of the allowance is raised (owner decision).
- Coverage: by construction nearly every admitted product is priced when freshly swept. Against the
  whole Funko range (tens of thousands of products) it will be well under 90%: a vaulted figure
  that fewer than 3 UK sellers list new in box gets no product row and no price under the 3-seller
  rule. 90% of what the UK market actually lists in depth is the reachable target.

## Not built

- No scheduler for `publish_products` and no founder route: it is called by hand or wired once the
  first dry run has been read.
- The coverage receipt does not count this partition yet.
- Held figure stock (there is none) is not priced through `catalogue_asking`; a held Pop! links to
  its catalogue row and reads the same product price.
- Nendoroid, scale figures and other makers: no rule. They need their own identity (maker product
  number / JAN barcode) before the same sweep can serve them.
- Search returns at most 200 listings per box number; a very busy number is read only in part.

## First real run, 19 Dec

**What was read.** Three sweep runs on real UK eBay data (box numbers 1-9): 1,800 listings, 81 kept as
observations in `tcg.figure_market_observations` (all from search summaries, all with no product),
0 products admitted, 0 prices. The three-seller gate held: nothing wrong was admitted or shown.

**What went wrong.** The box number reader took any number in a title as the box number when no "#"
was present. Of the 81 kept titles, 60 were stored under a number that is not a box number: figure
counts ("Bubdle (8 Pops)", "Complete 7 Figures", "5 FIGS"), sizes ("9 cm", "Jumbo 10in" stored under
the "3+" age mark), age ratings ("3+"), film and series titles ("Child's Play 2", "Fantastic 4",
"Kaiju No. 8"), edition sizes ("LE 5,000") and another product line ("5 Star"). The search itself
("Funko Pop 7") returned mostly such noise: 746 BOX_NUMBER_MISMATCH and 572 OTHER_PRODUCT_FORMAT of
1,800, on the 8 calls each run gets.

**What changed (reader v2, `figure_identity.READER_VERSION = FUNKO_POP_READER_V2`).**
- A box number is read only from strong evidence: the Box/Item/Pop Number item specific, or a title
  marker: "#7", "Pop No. 7" / "Pop Number 7" (tied to Pop), zero-padded "POP 07", or the number right
  after a recognised Pop! line ("Pop! Heroes 07", "Pop! Animation 2250:"; a year there is a film title).
  A bare number is never read. Title and item specific disagreeing: held under both numbers.
- Figure counts (N Pops/figs/figures/pieces/boxes, complete N, set number, figures of N, bundle,
  mixed) are multi-figure listings and refused. Five Star / 5 Star, Movie Posters and Pop! Tees join
  the other-format list. "Black & White" and "Super Size" now read as variant marks.
- Admission additionally needs each seller's title to name the character their item specific
  states. Character, franchise, box number, marks and sticker must all agree (as before).
- Search: "Funko Pop #<n>", one constant.
- Cut-off `figure_market.READER_CUTOFF = 2026-12-19T20:30:00Z`. The 81 first-pass rows stay as
  history (no reader-version column exists, so no migration): nothing observed or admitted before the
  cut-off counts towards admission, a price or a shown price. Run receipts now carry
  `reader_version`, `query_template` and `by_number` (listings, kept, rejected).

Replayed on the 81 real kept titles, reader v2 keeps 21, each with an explicit "#"/padded/line marker
under the number it was searched for; 60 are refused (40 no box number, 16 multi-figure, 4 other line).

**Still unmeasured.** `api.ebay.com` is not reachable from the build container, so it is not known
whether eBay's search keeps the "#" in "Funko Pop #7" (if it drops it, results equal the old query and
only the reader change helps), nor the new kept/rejected split on live data, nor how many sellers
fill the Box/Item Number specific. Read `by_number` in the first run receipts after restart.
