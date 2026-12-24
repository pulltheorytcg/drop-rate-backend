# Football at two sellers, and a Naruto eBay UK set sweep (24 December 2026; switches off)

Owner decisions, 24 Dec 2026:
- Football three-UK-seller rule: "Let's change that rule then to have pricing for football".
- Naruto, told the only route is an eBay UK sweep by set like football's: "Let's do that then".

Standing rules kept: the price a collector sees is a bare GBP figure and an honest UK value for that
exact card; CardSight US prices stay off; no eBay listing photos as catalogue pictures; Funko sweep off.

Built on branch `claude/pricing-football-naruto`, which includes the reviewed, unmerged
`claude/pricing-ebay-shares` (fair eBay shares, `TCG_EBAY_SHARES_ENABLED`). Nothing applied,
deployed or switched on. No production write.

## Part 1. Football: minimum sellers 3 -> 2

### The rule

`TCG_FOOTBALL_MIN_SELLERS` = `3` (default; the rule until now, unchanged and tested) or `2`.
Anything else, or unreadable, is 3.

With 2:
- **Three or more sellers:** exactly as before (one listing per seller, outliers removed, spread
  limits, median of what is left).
- **Exactly two sellers left** (two from the start, or three where the outlier cut removed one): the
  figure is the **lower of the two delivered asks**, and only when the two agree: the higher ask is
  at most **25%** above the lower, or at most **GBP 1.00** above it. Otherwise no price
  (`TWO_SELLER_SPREAD`).
- One seller: never.
- Same evidence as before: raw only, eBay says ungraded/new, no worse condition in the title, UK,
  fixed price, exact printing (a parallel is its own printing), three-day life.

Why the lower ask and not the median: the median of two numbers is their average, so one high ask
drags it up; the lower ask is a price a UK buyer can actually pay today. Why the tighter guard: with
two asks there is no outlier cut, so they must already agree. The 3+ rule allows 50% / GBP 3; two
sellers get 25% / GBP 1. The GBP 1 floor is postage noise on cheap cards (median low ask of the two-seller
printings is GBP 2.50).

Two-seller rows are stored with `method_version FOOTBALL_EBAY_UK_ASK_2S_V1`, `confidence LOW`,
`seller_count 2`, the evidence rule `football_prices.two_seller_figure`, and both asks.

### Screens

- Collector and seller screens: the bare figure, unchanged.
- Founder screens: say how many sellers and which rule: "UK asking (football, 2 sellers, lower ask)"
  or "UK asking (football, N sellers, median)" (`reference-value-source.js`); the founder status
  endpoint gives `minimum_sellers`, a basis sentence that states the two-seller rule, a
  `seller_basis` per row and a count of two-seller printings shown.
- The display follows the setting **in force**: back at 3, every two-seller row disappears at once
  (rows are kept, nothing is deleted).

### Migration (written, not applied)

`database/migrations/20261224180000_football_two_sellers.sql`: replaces the check
`seller_count>=3` on `tcg.football_listing_prices` with a named check `seller_count>=2`. No row, policy,
grant or function changes; RLS untouched. Rollback in the file. Until it is applied, a run with the
setting at 2 prices with three and says so in its receipt (`two_seller_migration_missing`), so no
write fails. Tested on PGlite as CI runs it (`tests/football_two_sellers_postgres.py`).

### Measured on production (read only, 24 Dec ~17:30 UTC, observations 21-23 Dec in the 3-day window)

The same rule re-expressed in SQL over `tcg.football_listing_observations` (validated: it gives 314
base rows at 3 sellers, the number live).

| | Printings | Cards | Base rows (what browse shows) |
|---|---:|---:|---:|
| Priced at 3 sellers (today) | 345 | 321 | 314 |
| Exactly two sellers left | 604 | 560 | 446 |
| of those, passing the two-seller guard | 369 | 360 | 298 |
| **Priced at 2 (3+ plus guarded two)** | **714** | **649** | **612** |
| One seller only | 2,042 | | |

Spread between the two sellers (604 printings; higher ask over lower):

| Higher ask within | Printings |
|---|---:|
| 10% | 177 |
| 25% | 300 |
| 50% | 407 |
| 100% | 500 |
| more than 200% | 44 |
| GBP 1.00 (any %) | 354 |
| GBP 3.00 (any %) | 479 |

Median spread 25%; median lower ask GBP 2.50. Read-time remapping (parallel links, hidden lines) was
not replayed in SQL; it moves the 3-seller count by about 2 printings (345 vs 347 live).

### Price life (3 days) against the resweep (7 days)

- A price lives three days from its oldest kept sighting. A fully swept line rests seven days, so
  without help a price showed at most 3 days in 7.
- `TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH` (built 20 Dec) re-reads "productive" lines (1,000+ listings,
  1 in 20 matched) after 60 hours. Production state suggests it is on (Topps Premier League 2025-26 was
  read twice in four days); not checked against Railway. All 8 lines holding a price today are productive.
- **Gap fixed:** a two-seller price can come from a line under 1 in 20 (2026-27 Topps Premier League
  matches 1 in 24). Such a line rested seven days while its prices expired in three. Now, with the
  keep-fresh switch on, any line holding a price that is still shown is also due after 60 hours
  (`PRICED_LINES_SQL`, read-only; unreadable means the old order, never a call). Order only; same
  calls, share and matching.
- **Not fixed (calls):** at 300 calls a window a full resweep of every line (about 1,340 calls) takes
  about 4.5 days, so only the lines kept fresh can stay inside the life. The kept-fresh lines need
  roughly 250 calls per 60 hours today; with shares on, `TCG_EBAY_SHARE_FOOTBALL` can go to 1,500.

### Lines over eBay's 10,000-result ceiling: not built

Six lines exceed eBay's 10,000 results (Topps Premier League 2025-26 96,135; 2026-27 45,229; Topps
Chrome Premier League 29,704; World Cup stickers 29,021; Prizm World Cup 15,661; Topps UCC 12,223).
Player-level searches were not built because:
- the sweep's paging state, the page write (`tcg.record_football_listing_page`), line hides and the
  keep-fresh order are all keyed by (season, line); player searches need their own state rows, so a
  migration and a change to a SECURITY DEFINER function, not a code-only change;
- two of the six match almost nothing for other reasons (stickers are refused; Prizm World Cup is
  a line-name problem, already addressed by `TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED`);
- the yield (how many two-seller printings reach three) cannot be measured without eBay, and the
  two-seller rule already prices most of the cards this split was meant to reach.
Worth doing as its own change if, after a week at two sellers, the big lines still show many one- and
two-seller printings.

### Switches and order (football)

1. Owner approves and applies `20261224180000_football_two_sellers.sql`.
2. Deploy this branch (the shares branch comes with it; `TCG_EBAY_SHARES_ENABLED` stays off unless
   decided separately).
3. Confirm `TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH=true` (appears on already).
4. Set `TCG_FOOTBALL_MIN_SELLERS=2`. The next hourly price run writes two-seller rows; the display
   shows them as soon as they exist. To undo: set it back to 3 (display hides them at once).

## Part 2. Naruto eBay UK set sweep

`backend/app/naruto_set_sweep.py`, started from `main.py`, quiet while off.

### What it does

- **Units:** Kayou, one search per printed code family: 50 units ("naruto kayou NRB09",
  "naruto kayou AR", "naruto kayou SSR"...; AR/SR/... numbers do not repeat across tiers in our
  catalogue). Bandai legacy, one search per set: 38 units ("naruto curse of the sand").
  200 listings a call, at most 5 calls (1,000 listings) per unit per read. A full first read is at
  most 440 calls; most UK Naruto searches are expected to be one page, but that is unmeasured.
- **Identity (CLAUDE.md section 9), title only, never by name alone:** exactly one printed code of the
  line written (SR-055 / SR055 / SR 055 / NRB09-R-034; Bandai J-387 / N145); every significant word of
  the card name written; a second code or an unknown code-like token refuses (pick-your-card
  listings). A Bandai number reprinted in several sets needs the set name. A code shared by two rows
  with the same name is never matched: Kayou "AR-001" vs "AR-001 (Silver)", the 43 diamond-mark
  pairs (◇CC-MR-001 vs CC-MR-001), and "SLR-001" vs "SLR+-001"; where the names differ, the name
  decides. A treatment word the row does not carry refuses (Kayou: silver, gold, signed, misprint,
  stamped...; Bandai also 1st edition, parallel, alternate art; foil/holo only on Super Rare). Another
  language, or the other Naruto line, refuses. Lots, bundles, x2, pick/choose, proxies, custom,
  fan-made, sealed/booster/box, graded, auctions, non-GB, non-GBP: refused. Every refusal is counted
  by reason in the receipt.
- **Price:** the football rule exactly, including `TCG_NARUTO_MIN_SELLERS` (default 3, owner may set
  2; same two-seller guard). Three-day life. Asking prices, not sold.
- **Calls:** only through the eBay shares mechanism: consumer `NARUTO`, `TCG_EBAY_SHARE_NARUTO`
  (default 0, bounds 0-500). At 0, nothing changes for the other consumers (tested) and Naruto gets no
  call. Above 0 its unspent share is protected like the others, it comes out of the cards' rest, and
  released calls split five ways. Shares switch off: no call (`SHARES_OFF`). Every call is reserved on
  the shared asking ledger first (job `NARUTO_SET_SWEEP_V1`); a refusal mid-unit stops the pass and
  writes nothing for that unit. Counter, allowance or state unreadable, 429 cool-down, bulk hold,
  asking collector running: no call. A unit starts only when the calls left cover its expected pages.
- **Write:** the existing guarded catalogue write (`pokewallet_one_piece_market.WRITE_SQL`) into
  `tcg.reference_catalogue_prices`, source `DROP_RATE_NARUTO_UK_ASKING_V1`. Refuses a changed
  identity; never replaces another source's positive price; a rerun replaces only its own older rows.
  The quote carries the row identity, so the catalogue browser shows it (`ENTRY_PRICE_JOINS`) only while
  current. Founder basis: "Raw · UK eBay asking · N sellers · median / lower ask"
  (`catalogue_browser.price_columns`). Stock values never read this source. **No migration.**
- **Re-read:** a unit that priced anything is due after 60 hours (inside the 3-day life); others
  after 7 days. Unit state is in the newest receipt (`tcg.reference_sync_runs`, source
  `NARUTO_SET_SWEEP`); dry run to apply replays every unit.

### Switches and order (Naruto)

1. Deploy (no migration).
2. `TCG_EBAY_SHARES_ENABLED=true` (owner decision on the shares branch).
3. `TCG_EBAY_SHARE_NARUTO=150` (suggested: a full first read in one to three windows).
4. `TCG_NARUTO_SET_SWEEP_ENABLED=true` with `TCG_NARUTO_SET_SWEEP_APPLY_ENABLED` off: dry run. It
   spends calls and writes receipts only. Check matches, refusals and a sample by eye.
5. `TCG_NARUTO_SET_SWEEP_APPLY_ENABLED=true`.
6. Optional: `TCG_NARUTO_MIN_SELLERS=2`.

### Not known yet

Yield is **unmeasured**: eBay cannot be called from where this was built. The matcher is tested on
synthetic Browse summaries in the shape of the football sweep's fixtures, not on real Naruto
listings. Kayou titles carry the printed code (per the 24 Dec research), but how often a UK title
also writes the English card name in full, and how many cards reach two or three UK sellers, will
only show in the dry run. The founder coverage report still files these rows as "guide" status
(as it does CardTrader Japanese asking); the R2 snapshot browse route was not checked for this source.

## Tests

- `tests/test_football_two_sellers.py`: setting parsing; default identical to the rule until now;
  two-seller figure and spread boundaries; one seller never; outlier cut to two; stale; parallel
  apart; deterministic; job at 3 never asks about the migration; job at 2 with and without the
  migration; idempotent rerun; display follows the setting; founder text; migration shape; priced
  lines kept fresh.
- `tests/football_two_sellers_postgres.py` (PGlite in CI): refused before the migration, idempotent
  migration, RLS and policies intact, admin-only write, retry, one seller refused, display reads at 2 and 3.
- `tests/test_naruto_set_sweep.py`: units; code + name matching; code inside a longer code; diamond,
  Silver and plus collisions; unsearchable rows still block their code; Bandai reprints; every refusal
  reason; football price rule; quote; another source kept; pass happy path, dry run, rerun, two sellers,
  cap reached mid-unit, unit not started without its calls, provider failure, 429 cool-down, invalid
  provider data, failed write; order of units; every run gate (switch off = no call, read or write;
  shares off; share 0; state, counter, allowance unreadable; cool-down; waiting); the NARUTO share.
- `tests/naruto_set_sweep_postgres.py` (PGlite in CI): the sweep's values through the real guarded write
  under RLS: written, stale run never wins, newer wins, changed identity refused, other source kept,
  non-admin refused, browse join shows it only while current.
