# Football pictures and prices from CardSight (20 December 2026)

Owner request, 20 Dec 2026: football cards need prices and pictures ("what about cardsight that
i did pay for? can't we use that to get images"). Owner decision later the same day: CardSight's
official pictures are the football picture source; eBay listing photos are not shown; pictures
of cards people have viewed may be kept on our side while we are a CardSight customer and
deleted if we stop.

Code: `backend/app/football_cardsight_live.py` (matching, prices, caches, allowance),
`backend/app/football_cardsight_api.py` (routes, founder purge, purge loop). Hooks:
`r2_first_service._view` (adds the paths to football rows), `owner_inventory.py` (item picture),
`static/catalogue-browser.js` (tiles and the details price). Migration (not applied):
`database/migrations/20261220120000_football_cardsight_cache.sql`.
Tests: `tests/test_football_cardsight_live.py`. Read with `docs/CARDSIGHT_STOPGAP_20261203.md`.

## What CardSight's terms allow, and how this keeps to them

Terms read 20 Dec 2026: <https://cardsight.ai/terms> (updated 29 Nov 2026) and the notice on
`GET /v1/images/cards/{id}` in <https://api.cardsight.ai/documentation/json>. Not legal advice.

| Term | What we do |
|---|---|
| Data and pictures may be shown in our app | Shown on the card being viewed: browse and search tiles, the details sheet, the collection/inventory item screen. Through our server only; the phone never talks to CardSight and the key never leaves the server. |
| "Cached Data" only on a limited, short-term basis to improve performance and user experience; regularly purged or refreshed; strictly what is necessary; never the whole of a database or an entire genre subset; deleted when the subscription ends (3(c)) | Kept only for cards someone viewed. Memory: at most 6 hours. Stored (`tcg_private.football_cardsight_cache`): pictures and card matches 7 days (setting, never over 30), price figures 24 hours (never over 1 day); refreshed on the next view after expiry; expired rows purged every 30 minutes. The table refuses to hold half or more of any one of our checklist subsets (per kind), and has total caps (5,000 pictures / 100 MB by default; hard limits 20,000 rows and 500 MB). One founder action deletes everything (below). |
| No downloading, caching or storing of data or pictures to create or populate a database, catalogue or dataset; no standalone database (3(b)(xiii)-(xiv)); pictures are thumbprinted; programmatic extraction bans accounts | No prefetch, warm-up, crawl or bulk path exists (a test fails if one appears: no `/v1/catalog/sets`, no bulk pricing, no loop over a set or release). Viewing one card caches exactly that card's rows. CardSight's raw price records, titles and links are never kept: only our computed figure. |
| No training, testing, building or measuring with CardSight output (TDM policy, existing repo rule) | Nothing here is recognition, fingerprint or training evidence, nor coverage, nor a price on file. The cached rows are never exported. The match outcome counts on the founder status route are our own words, since the last restart, never CardSight text. |
| No competing product (3(b)(ix)) | **Still open**, as noted in the stop-gap doc: we are building our own scanner and catalogue. Ask CardSight in writing. |

Where the owner should decide (terms concerns):

1. **Stored pictures.** Keeping up to 5,000 pictures for 7 days in Postgres is our reading of
   "limited, short-term" caching. CardSight could read it differently. A written yes from
   CardSight would settle it.
2. **Subscription end.** The purge-all must be run the day the subscription ends
   (`POST /api/v1/founder/football-cardsight/purge-all`, confirm `DELETE_ALL_CARDSIGHT_CACHE`),
   and the switches turned off. Nothing does this automatically.
3. **No competing product**, above.

## Matching one of our cards to CardSight (identity, CLAUDE.md section 9)

Our football rows (`sportscardchecklist`, base and insert cards only) are matched on demand:

1. Season (`2025-26`) and product line must give exactly one CardSight Soccer release of that
   season. Line names are compared as sets of words after dropping the season, the maker words
   (Topps, Panini) and "Edition", with three spellings from our source corrected
   ("Competions", "Womens Champioship/Championship League" → "Women's Champions League").
   Two releases fitting: nothing.
2. `GET /v1/catalog/cards?releaseId=&number=` (one call): the card number, the subset (our
   "Autographs" = CardSight's "Finest Autographs" in the Finest line; "Base" = "Base Set") and the
   player name (accents and punctuation ignored) must all agree with exactly one card.
3. A seller's parallel must agree with exactly one CardSight parallel of that card on name and
   print run (`numberedTo`). Two parallels fitting (CardSight lists two "FoilFractor /1" on some
   cards), a different print run or no such parallel: nothing.
4. A row of ours with its own variation or print run is not matched (CardSight could not tell
   which printing it is).

Pictures: CardSight's picture call takes a card id only, so it is the base card's picture. A
parallel never gets it. Prices: a base row uses base records only (`parallel_id=null`); a
parallel uses only records with exactly its parallel id.

## Price rule (ours, over CardSight's records)

`GET /v1/pricing/{card}?parallel_id=…&grade_id=null&period=90d&limit=200`, then
`price_from_records`: one record per listing (by link), records of this printing only, within 90
days, graded and multi-card titles dropped (the asking estimator's patterns), USD converted to GBP
at the ECB rate (`fx.EcbHistoricalFxProvider`). Completed auctions (sales) are used when three or
more are left; otherwise Buy It Now asks; then the shared rule `aggregate_comparables` (outlier
cut, at least three, spread limits). Otherwise no price.

Currency: CardSight's OpenAPI documents every pricing record as "Price in USD". The live records
(20 Dec) carry no currency field. Any record naming another currency is dropped; a missing ECB
rate, or a currency setting we cannot convert, means no price (fail closed).

Display:
- Only where no Drop Rate price is on file (the route checks first; the details sheet only asks
  when it shows no figure). A stored Drop Rate football price always wins.
- Collector and seller screens get the figure only: no source, no date, no "estimate"
  (docs/PRICING_RULES.md, 19 Dec). Founders also get the basis (source, listing type, count,
  window, currency, FX).
- **Default wording is "Regional context: £X"**, not a bare value. These are US marketplace
  figures (USD); PRICING_RULES rule 3 says a US figure is never shown as the UK value. Showing it
  as the bare value (`TCG_FOOTBALL_CARDSIGHT_PRICE_DISPLAY=VALUE`) needs the owner's decision.
- Never persisted as a price: not in `tcg.catalogue_shown_prices`, the value sort, coverage,
  collection totals, stock Market Value, Store Price, listing prefill, settlement or payout.
  The cache row holds the figure for at most a day, for display only.

## Allowance and what is billed (measured 20 Dec 2026)

CardSight's call counter (`GET /v1/subscription/`) lags by about a minute. Measured in quiet
windows: 5 catalogue card look-ups +5, 5 picture calls +0, 5 pricing calls +5; subscription reads
+0. Earlier batches suggest empty catalogue answers may not be billed (inferred, not proven).

So: a card's first view costs 1 billed call for the match (cached 7 days), 1 billed call for a
price (cached 24 hours) and one unbilled picture call (cached 7 days). The release list is one
billed call per season per process every 6 hours.

Settings: `TCG_FOOTBALL_CARDSIGHT_MONTHLY_CALLS` (default 2,000 billed calls, at most 5,000) is
football's share of the plan's 5,000 (`TCG_CARDSIGHT_MONTHLY_ALLOWANCE`, shared with the
scanner); each billed call is counted against both before it is made (the scanner's in-process
ledger, re-read from CardSight every 15 minutes), and refused when either is used, or when usage
cannot be read (overage off). Picture calls have their own cap,
`TCG_FOOTBALL_CARDSIGHT_MONTHLY_PICTURES` (default 10,000), so browsing never looks like
extraction. Football's own counters are in-process: a restart resets them (the plan ledger is
re-read from CardSight, so the plan cap still holds).

Arithmetic at 2,000 billed calls a month (about 66 a day): about 66 newly seen cards a day on the
grid, or about 33 newly opened cards with a price. A page of 24 tiles never seen in the last 7
days costs 24 billed calls; seen again within 7 days, nothing. With heavy browsing the share runs
out mid-month and tiles show the placeholder until the 1st: raise the share or keep the grid off.

## Switches and turn-on order

All default off. With all off, rows and screens are exactly as before and nothing is called.

| Variable | Default | |
|---|---|---|
| `TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED` | `false` | details sheet and item screen pictures |
| `TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED` | `false` | browse/search tiles too (lazy: a tile asks only when it scrolls into view) |
| `TCG_FOOTBALL_CARDSIGHT_PRICES_ENABLED` | `false` | the details-sheet figure |
| `TCG_FOOTBALL_CARDSIGHT_PRICE_DISPLAY` | `REGIONAL_CONTEXT` | `VALUE` only with the owner's decision (rule 3) |
| `TCG_FOOTBALL_CARDSIGHT_MONTHLY_CALLS` | `2000` | billed calls, inside the plan's 5,000 |
| `TCG_FOOTBALL_CARDSIGHT_MONTHLY_PICTURES` | `10000` | picture calls |
| `TCG_FOOTBALL_CARDSIGHT_PICTURE_TTL_DAYS` | `7` | 1–30; also the card match |
| `TCG_FOOTBALL_CARDSIGHT_PRICE_TTL_HOURS` | `24` | 1–24 |
| `TCG_FOOTBALL_CARDSIGHT_MAX_STORED_PICTURES` / `_MAX_STORED_MB` | `5000` / `100` | total caps |
| `TCG_FOOTBALL_CARDSIGHT_REQUESTS_PER_SECOND` | `2` | pacing; a wait over 1.5 s is skipped |
| `TCG_FOOTBALL_CARDSIGHT_PRICE_WINDOW_DAYS` | `90` | |
| `TCG_FOOTBALL_CARDSIGHT_PRICE_CURRENCY` | `USD` | as documented by CardSight |

Uses the existing `TCG_CARDSIGHT_API_KEY`; does not need the scanner's `TCG_CARDSIGHT_ENABLED`.

Order: deploy (all off) → apply `20261220120000_football_cardsight_cache.sql` → pictures on →
watch `GET /api/v1/founder/football-cardsight/status` and the CardSight counter for a day → grid
on → prices on (after the owner rules on "Regional context" vs value). Without the migration
everything still works from memory only (deploys then refetch). Rollback: switches off, then
purge-all; the migration's header lists the drops.

## Failure behaviour

Ambiguous or missing match, picture 404 or unusable file (remembered 24 hours), parallel row,
allowance used, usage unreadable: 404, the app's normal placeholder. Provider 5xx, 429 (its
Retry-After, at most 5 min), timeout (4 s), network: 502 with Retry-After, remembered about a
minute, never stored. Five failures in a row open a breaker for 5 minutes (separate from the
scanner's). One fetch per card at a time; every waiter shares it.

## Live measurement, 20 Dec 2026 (87 calls, nothing saved)

- Match rate: 27 of 42 of our checklist rows (64%) across six lines (2025-26 Topps Premier
  League, Topps Chrome Premier League, Topps Finest Premier League; 2024-25 Topps Merlin UEFA
  Club Competitions, Panini Prizm Premier League; 2023-24 Topps Chrome UEFA Club Competitions).
  Not matched: 8 numbers CardSight does not list in that release (including our "Blue Sparkle"
  subset, a parallel at CardSight); 7 subset disagreements (our "Legendary Variation",
  "Rookie Variations", "Hobby Exclusive" are in CardSight's Base Set; one Prizm insert);
  1 two cards fitting (2023-24 Chrome #1 has two Base Set entries); 1 name ("Ederson/Ederson").
- Pictures: 8 of 9 matched base cards had one (one 404, which stays the placeholder); the lead's earlier sample was 12 of 12 base cards, and an autograph card 404.
- Prices: 4 of 4 base cards gave a figure; all from Buy It Now asks (no auction records in 90
  days). Their base cards listed no parallels, so parallel prices will mostly be "no match".

## Not verified

Whether every record is truly USD (documented, not field-checked; links go through a redirect, so
the marketplace country cannot be seen); whether empty catalogue answers are free; the plan's
rate limit; how CardSight answers an exhausted allowance; picture calls staying unbilled; the
cache's real hit rate; the subset cap's effect on very small subsets (a subset of one card is
never stored, only held in memory).
