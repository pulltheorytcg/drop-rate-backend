# Drop Rate estimate engine v1 — 19 December 2026

Status: code, tests and migration file committed on a worktree branch. **Not merged, migration not
applied, both switches off. Nothing in production changed.** All production figures below were read
on 19 Dec 2026 with SELECT only.

Owner: "Where's our pricing engine? We've got millions of data that we can use to create our own
pricing engine. Why aren't we using it? And it should be accurate."

## 1. What "our own pricing engine" was before this (measured)

| Piece | What it really does | Running? |
|---|---|---|
| `pricing_engine.py` (`drop-rate-market-v4`) | Values **held stock** from sold and guide observations | Yes, but it covers 364 catalogue products (`market_observations` 34,541 rows, 14 Jul to 19 Dec; `pricing_snapshots` 32,484 rows, 465 products). It never prices the catalogue. |
| `drop_rate_daily_model.py` (`DROP_RATE_COMPUTED_MARKET_V1`) | Our only modelled catalogue price: 25th percentile of same-set commons/uncommons (One Piece, Dragon Ball) | Yes, daily at 04:00. It holds **407 values, 316 current**, almost all 3p commons, written into `reference_catalogue_prices` beside observed prices. |
| `market_price.py` | The one-price rule (eBay 3+ sellers, else eligible Cardmarket under 7 days) | The rule every accepted price passes. Not a model. |
| `reference_asking_estimator.py` | Averages live eBay UK asks | 851 printings have a stored ask (all 3+ sellers). |
| `uk_eu_market_estimate.py`, `catalogue_valuations.py`, `cardmarket_valuations.py`, `imported_benchmark_pricing.py`, `ebay_sold_pricing.py` | Source adapters and per-item valuation of held stock | `CARDMARKET_VALUES` daily; `CATALOGUE_VALUES` last run 14 Dec valued 0 products. |

Daily jobs seen in the last 7 days: `REFERENCE_PRICES`, `CARDMARKET_VALUES`, `DROP_RATE_DAILY_MODEL`,
`CARDTRADER_EXPANSION_GUIDES`, `CATALOGUE_COVERAGE`, `LIBRARY_COVERAGE`. Weekly: `CATALOGUE_VALUES`,
`SEALED_REFERENCE_PRICES`.

**Why the owner cannot see an engine:** there has not been one for the catalogue. The only model
covers 316 penny cards. Everything else shown is a source's price passed through, or a blank.

### How much price data we hold

| Store | Rows | Distinct items | Dates held | Days |
|---|---|---|---|---|
| `r2_first_cardmarket_guides` (Magic, Yu-Gi-Oh!, Lorcana) | 173,047 | 173,047 | 19 Dec only | 1 |
| `reference_market_prices` (card library, latest value) | 61,402 | 61,402 | latest only | - |
| `card_demand_price_points` | 42,226 | 6,178 | 13 to 19 Dec | 7 |
| `catalogue_market_snapshots` | 38,255 | 364 | 9 Oct to 19 Dec | 35 |
| `market_observations` | 34,541 | 364 | 14 Jul to 19 Dec | 120 |
| `pricing_snapshots` | 32,484 | 465 | 25 Sep to 19 Dec | 38 |
| `reference_catalogue_prices` (latest value) | 28,137 | 28,137 | latest only | - |
| `reference_regional_price_history` | 20,178 | 11,713 | 14 Nov to 14 Dec | 5 |
| `card_price_marks` | 14,489 | 6,178 | 13 to 19 Dec | 7 |
| `reference_sealed_market_prices` | 3,908 | 3,908 | 12 Dec only | 1 |
| `reference_asking_history` / `_prices` | 2,696 / 851 | 851 | 13 Nov to 19 Dec | 23 |
| `reference_market_history` (live table) | 0 | 0 | emptied by the archive job | 0 |
| **Archived to private storage** (`reference_history_r2_archives`) | **1,260,300** in 240 files | card library | 26 Oct to 19 Dec | 55 |

So: about **450,000 rows in the database**, almost all "latest value only", plus **1.26 million
history rows in cold storage that no code reads back**. The "millions" exist (just over one
million), but as gzip archives written to free database space, not as a series a model can use.
In the database we hold a real time series for only 364 held products and 6,178 in-demand cards.

## 2. Engine v1

`backend/app/drop_rate_estimates.py`. Deterministic arithmetic, no AI, no provider call.

* **Tier A, observed:** unchanged one-price rule.
* **Tier B, Drop Rate estimate:** only for a printing with no Tier A price.

| Method | Evidence class | When it is used | Band shown | Confidence |
|---|---|---|---|---|
| OWN_GUIDE | EXACT_ID_CATALOGUE | the printing's own catalogue Cardmarket price, matched by CardTrader's Cardmarket ID, under 30 days old, under GBP 50 | ÷1.2 to ×1.2 | MEDIUM under GBP 10, LOW GBP 10-50 |
| OWN_GUIDE | NAME_MATCH_CATALOGUE | same table, unique-name match, under GBP 10 | ÷1.5 to ×1.5 | LOW |
| OWN_GUIDE | LANGUAGE_POOLED_GUIDE | the printing's own Cardmarket product whose price pools languages; base printings only; under GBP 10; blank if over 3x and 50p from its set-and-rarity peers | ÷1.5 to ×1.5 | LOW |
| OWN_GUIDE | STALE_OBSERVED | the printing's own accepted Cardmarket price, 7 to 30 days old, under GBP 50 | ÷1.5 to ×1.5 | LOW |
| COHORT_MEDIAN | SET_RARITY_PEERS | median accepted price of 5+ other printings of the same set, rarity, language and parallel status; P75/P25 at most 2; **median under GBP 1** | P25 to P75 | MEDIUM if P75/P25 ≤ 1.5, else LOW |

Always blank: an estimate of GBP 50 or more; a parallel's or a variant's quote (another printing's
price); US prices; asks; our own earlier model output as a peer; a printing with no rarity.

Every estimate carries method, evidence class, confidence, sample size, inputs, evidence date,
computed date, model version, a low-high band and a two-day expiry. It is stored in its own table
(`tcg.drop_rate_price_estimates`), returned as `drop_rate_estimate` with `is_estimate: true` and
`use: DISPLAY_ONLY_NOT_A_MARKET_PRICE`, and the row's `market_value_minor` is never touched.
Nothing that sets a store price, listing price, settlement or payout reads it.

### Backtest (measured on production, 19 Dec 2026, read-only SQL)

Truth = the 28,900 accepted Cardmarket prices. "Hit" columns: share of predictions within ±20%,
within ±50%, and within 50p-or-±50% (for penny cards a 3p/4p difference is 33%).

**OWN_GUIDE, EXACT_ID_CATALOGUE** (English Pokémon; the catalogue price against the same printing's
accepted price):

| Predicted band | n | ±20% | ±50% |
|---|---|---|---|
| under GBP 1 | 6,781 | 90% | 97% |
| GBP 1-10 | 2,976 | 87% | 92% |
| GBP 10-50 | 856 | 75% | 81% |
| GBP 50+ (**not shipped**) | 184 | 83% | 87% |

NAME_MATCH_CATALOGUE: under GBP 1 73% / 80% (n=388), GBP 1-10 81% / 92% (n=227), GBP 10-50
67% / 83% (n=60, not shipped).

**COHORT_MEDIAN** (leave one out; peers P75/P25 ≤ 1.5, predicted under GBP 1):

| Line | n | median error | ±20% | ±50% | 50p-or-±50% |
|---|---|---|---|---|---|
| Pokémon English | 3,073 | 8% | 56% | 91% | 99% |
| Pokémon Japanese | 1,758 | 20% | 52% | 88% | 98% |
| Dragon Ball Masters | 2,061 | 0% | 63% | 95% | 100% |
| One Piece English | 539 | 25% | 38% | 86% | 99% |
| Fusion World English | 307 | 25% | 44% | 92% | 100% |

With P75/P25 between 1.5 and 2 (also shipped, LOW): ±50% 74-79%, 50p-or-±50% 95-99%.

**Measured and NOT shipped:**

* Cohort median at GBP 1 and above: ±50% only 34-66% (Pokémon GBP 1-10, wide spread: 34%); the
  true price was more than double the prediction for 13-31% of cards. Hence the GBP 1 cap.
* Cross-language ratio (One Piece Japanese from English and back, base printings): under GBP 1
  ±20% 22-25%, ±50% 60%; GBP 1-10 ±50% 28-40%. Worse than the cohort median everywhere, and the
  Japanese side has no accepted prices (0.1%), so even this was scored against unaccepted guides.
* Asking low-quantile: nothing to build it from. Asks from fewer than 3 sellers are not stored
  (all 851 stored asks have 3+). Stored asks sit at a median 1.4x Cardmarket for Pokémon (n=501)
  and 31x for One Piece penny cards (n=38: postage floors).
* Rejected parallel guides sit at a median 42x their base cohort and variant quotes at 4.6x: never
  used.

**Not backtestable, shipped at LOW under GBP 10:** LANGUAGE_POOLED_GUIDE. No printing has both
this guide and an accepted price. Checked instead against accepted peers of the same set and
rarity: 92-97% within 2x-or-50p of the peer median (accepted prices themselves: 97-99%), median
ratio 1.0-1.33. This is the largest untested assumption in v1; it can be removed by deleting one
entry from `GUIDE_CLASSES`.

**Noise floor, for scale:** a Cardmarket trend price compared with itself 6 days later stays within
±20% for 73% of cards (n=1,576); 1 day later for 91%. The two Tier A sources disagree with each
other: eBay 3+ sellers against Cardmarket is within ±50% for 55-75% of Pokémon cards.

The daily job repeats the cohort and catalogue backtests in Python on that day's rows and stores
the result in its receipt, so accuracy is re-measured every day.

## 3. Coverage projection (SQL replay of the v1 rules on 19 Dec data; nothing written)

| Line | Printings | Observed today | + estimate (v1) | Shown | Was |
|---|---|---|---|---|---|
| Pokémon English | 23,920 | 12,641 | 7,719 (6,889 exact-ID, 800 name, 30 cohort) | **85.1%** | 52.8% |
| Pokémon Japanese | 13,361 | 9,826 | 0 | 73.5% | 73.5% |
| Dragon Ball Masters English | 9,255 | 3,500 | 2,774 (2,085 pooled guide, 689 cohort) | **67.8%** | 37.8% |
| One Piece Japanese | 5,032 | 4 | 2,135 (pooled guide) | **42.5%** | 0.1% |
| One Piece English | 4,785 | 2,193 | 682 | **60.1%** | 45.8% |
| Fusion World English | 4,636 | 756 | 616 | **29.6%** | 16.3% |
| Fusion World Japanese | 3,499 | 0 | 413 (pooled guide) | **11.8%** | 0% |
| Naruto (both) | 7,166 | 0 | 0 | 0% | 0% |
| **Card library** | **71,952** | **28,920** | **14,339** | **60.1%** | **40.2%** |

Left blank on purpose: 172 at GBP 50+, 155 over a confidence cap, 46 disagreeing with peers, 536
where peers are too spread or GBP 1+. Left blank for lack of any evidence: 27,784 (whole sets with
no accepted price at all, or no rarity: Naruto 7,166, Fusion World 6,323, One Piece 5,046, Pokémon
Japanese 3,399, Pokémon English 3,171, Masters 2,679). No model can price a set in which nothing
has a price; those need a source.

Measured vs projected: the "Observed" and estimate counts are a SQL replay of the rules; the
Python module was verified by unit tests, not run against production rows.

## 4. What the engine needs from football, comics and figures

The engine needs two things per line: an identity key and accepted prices to learn from.

* **Per item:** one stable id, plus the grouping features that drive price. Football: season,
  product line (Prizm, Chrome...), subset (base/insert), parallel name and print run, player,
  rookie flag, team. Comics/manga: series, issue or volume, printing, cover variant, publisher.
  Figures: line, number, exclusive/chase/sticker, vaulted flag.
* **Per cohort (set tier):** at least 5 accepted prices per group, with P75/P25 ≤ 2. That only
  happens for the cheap tier (base commons, common volumes, common figures). The backtest says a
  cohort median is not safe at GBP 1+ for cards; expect the same above the bulk tier here.
* **For anything of value:** an observed price for that exact item. For football that means
  sold or asking data per player-and-parallel; a base-card median says nothing about a numbered
  rookie parallel. The rule that parallels never take a base price applies in full.
* **Table shape:** these lines have no `tcg.reference_cards` row, so estimates need a second key
  (`catalogue_id` or the R2 reference key), as `catalogue_asking_prices` does. Not built here.

Today those lines have 0 accepted prices, so v1 produces 0 estimates for them.

## 5. Daily archive of the Cardmarket price guides

Checked: `docs/WEEKLY_BULK_PRICING_DAILY_ARCHIVE_20261016.md` archives `reference_market_history`
(our matched card-library rows). The raw Cardmarket files themselves are downloaded daily, read and
discarded. `backend/app/cardmarket_guide_archive.py` keeps them: one compressed file per game per
day in private storage, `price-archive/cardmarket-price-guide/<game>/<date>.json.gz`, never
overwritten, no database rows. Replayed on the real files of 19 Dec: **336,276 products** (Magic
130,900, Yu-Gi-Oh! 90,921, Pokémon 81,816, Dragon Ball 14,410, One Piece 14,222, Lorcana 4,007),
**5.2 MB a day** compressed, about 1.9 GB a year. Each row already carries trend, average, low
and 1/7/30-day averages (and foil columns). Switch `TCG_CARDMARKET_GUIDE_ARCHIVE_ENABLED`.

Terms relied on: Cardmarket's public download statement of 15 July 2025
(https://insight.cardmarket.com/en/Articles/scryfall-x-cardmarket), as recorded in
`docs/CARDMARKET_PUBLIC_BULK_READONLY_AUDIT_20261114.md`.

## Earlier attempts, and what v1 does with each

This is the fifth attempt at "our own pricing" (history: four earlier ones, none catalogue-wide).

| Earlier piece | v1 |
|---|---|
| `pricing_engine.py` v4 (Sept; held stock, built for eBay sold prices; 4 Nov replay on 1,083 sales: within 10% of the real sale 24% of the time; sold feed gone since 1 Nov) | **Left alone.** Not reused: it needs sold prices we no longer receive and it values stock, which v1 must never do. Its retirement stays a separate job. |
| `drop_rate_daily_model.py` (29 Oct, PRs #797/#798; commons and uncommons) | **Replaced in purpose, not touched in code.** v1's COHORT_MEDIAN is the same idea (same-set, same-rarity peers, 5+ peers, spread guard) with three differences: backtested, stored outside the observed-price tables, and never fed its own output. The old job should be switched off or re-homed once v1 is on (decision 4). |
| `uk_eu_market_estimate.py` (4 Nov, PR #912; blend of asking and Cardmarket) | **Left alone, not reused.** v1 never blends sources; the backtest shows asks at 1.4x to 31x Cardmarket. |
| 12 Nov autonomy plan (only the health dashboard built) | **Left alone.** Its later steps need a sold-price source. v1 needs none, which is also why it stops at cheap cards. |
| `market_price.py`, `library_coverage.py` | **Reused as the definition of Tier A**: v1 estimates only where they show nothing. |
| `price_accuracy.py`, `pricing_accuracy.py` | Not reused; v1 scores itself daily in its receipt. One report for both is a follow-up. |

"Do not build a second, competing pricing engine" (4 and 12 Nov): v1 does not compete with the
one-price rule. It never produces a value where that rule has one, and it never writes to the
fields that rule reads.

### How v1 avoids the PR #918 problem

On 5 Nov, 280 model values were showing as Market Value, because the model wrote into
`reference_catalogue_prices` and every reader of that table treated them as prices. v1 cannot
repeat that:

1. **Separate storage.** Estimates exist only in `tcg.drop_rate_price_estimates`. No existing
   query reads that table. The module's only writes are to it and to its receipts table (a test
   reads the source and fails on any other table).
2. **Separate field.** The API adds `drop_rate_estimate` (an object with `is_estimate: true`). It
   is added only when `market_value_minor` is empty, and `market_value_minor`,
   `market_value_source` and the sort order are never changed (tested).
3. **Not an input to anything.** Inventory values, collection totals, sell and listing prefill,
   store prices, Shopify, settlements, payouts and the coverage percentage read other tables and
   are untouched. Estimates are not counted as priced by `LIBRARY_COVERAGE` or `CATALOGUE_COVERAGE`.
4. **Not self-feeding.** Peers are accepted Cardmarket prices only; an estimate is never a peer.
5. **Database checks.** Under GBP 50, known method and class, low ≤ estimate ≤ high, two-day expiry.
6. **Two switches.** Computing does not show anything. Display is its own switch, default off.

### Is the 1.26 million-row archive usable now?

Not today, and not from here. The 240 files are in private storage that this work session cannot
read, and the application has code to write and verify them (`object_storage.download_verified_file`
is used only for the restore check) but nothing that reads them back for analysis. So today's
backtest and the stale-evidence rule use only what is in the database: 7 days of price marks and
5 dates of regional history. The archive is the right source for trend and decay: 55 days
(26 Oct to 19 Dec) of each library printing's quotes. Needed: a read-only job, run in production,
that downloads each file, checks its recorded hash and reduces it to (printing, date, price).
That is the first item under "Next".

### Proposed wording for `docs/PRICING_RULES.md` (for the lead to put to the owner; not edited here)

Current line: "The internal Drop Rate model never supplies a displayed value."

Proposed replacement, only if the owner approves showing estimates:

> The internal Drop Rate model never supplies a Market Value. Where a card has no Market Value, the
> catalogue may show a **Drop Rate estimate** instead: under £50 only, from the methods in
> `docs/DROP_RATE_ESTIMATE_ENGINE_V1_20261219.md`. A Drop Rate estimate is never
> counted in totals or coverage, never prefills a sell or listing price, and never feeds a Store
> Price, stock value, settlement or payout. Switch: `TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED` (off
> by default).

Until that is approved the display switch stays off. Note the owner's separate request of 19 Dec
that prices show as a bare amount with no source wording: an estimate shown as a bare amount is
indistinguishable from a Market Value on screen. If both are wanted, the minimum honest marking
(for example "~£0.04" or "est.") is an owner decision.

### Where v1 is and is not trustworthy, by price band

| Estimate | Method | Within ±20% | Within ±50% | Shown? |
|---|---|---|---|---|
| under £1 | exact-ID guide | 90% | 97% | yes |
| under £1 | set-and-rarity median, tight peers | 38-63% (pennies: 98-100% within 50p) | 86-95% | yes |
| under £1 | set-and-rarity median, looser peers | 32-42% (95-99% within 50p) | 74-79% | yes, LOW |
| £1-£10 | exact-ID guide | 87% | 92% | yes |
| £1-£10 | name-matched guide | 81% | 92% | yes, LOW |
| £1-£10 | language-pooled guide | not testable | not testable | yes, LOW (decision 1) |
| £1-£10 | set-and-rarity median | 13-36% | 34-66% | **no** |
| £10-£50 | exact-ID guide | 75% | 81% | yes, LOW |
| £10-£50 | anything else | 8-33% | 22-57% | **no** |
| £50+ | anything | 83% / 87% at best (n=184) | | **no, always blank** |

In one line: trustworthy to the penny-or-two for bulk cards, good for English Pokémon up to £10,
usable with caution to £50, and deliberately silent above that.

## Switches, migration, release order

* `TCG_DROP_RATE_ESTIMATES_ENABLED` (off): daily recompute after 05:00 UTC, from the catalogue pass.
* `TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED` (off): `drop_rate_estimate` on catalogue browse rows.
* `TCG_CARDMARKET_GUIDE_ARCHIVE_ENABLED` (off): daily archive.
* Migration `20261219150000_drop_rate_price_estimates.sql` (two new tables only; rollback in file).

Order: deploy (nothing changes) → apply migration → compute switch on → read the first receipt in
`tcg.drop_rate_estimate_runs` (counts and backtest) → display switch on. Compute on before the
migration: logs `DROP_RATE_ESTIMATES_MIGRATION_MISSING`, computes nothing. A missed daily run:
estimates expire after two days and the field disappears; it never shows an old estimate.

## Decisions needed

1. Show LANGUAGE_POOLED_GUIDE estimates (5,927 of the 14,339) although they cannot be backtested
   against accepted prices? Without them the library reaches 51.9%, not 60.1%.
2. The thresholds: blank at GBP 50+, LOW classes blank at GBP 10+, cohort median only under GBP 1.
3. The shared brief says "never invent or estimate a price"; this workstream was asked for
   labelled estimates. The estimate is kept out of every observed-price field for that reason;
   the lead should confirm the rule now reads "never show an estimate as an observed price".
4. The older `DROP_RATE_COMPUTED_MARKET_V1` model writes into `reference_catalogue_prices`, an
   observed-price table, and is shown as a value. v1 does not use it as evidence. Retire it or
   move its output into the new table.
5. The app client does not yet draw `drop_rate_estimate`; the field is in the API only.

## Next (not built)

* Read the 1.26 million archived history rows back into a per-printing series (26 Oct onwards) to
  measure decay per line and add a market-movement adjustment to stale evidence.
* Estimates for Magic, Yu-Gi-Oh! and Lorcana (R2 reference keys) and for sealed products.
* Store sub-3-seller asks so an asking method can be measured at all.
* Line-wide rarity cohorts for sets with no accepted price (needs its own backtest).

## Tests

`tests/test_drop_rate_estimates.py` (36): each method's happy path and guards, identity (set,
rarity, language, parallel, variant, US, model output, asks), high-value blank, invalid amounts and
dates, duplicates, backtest scoring, daily run (store, repeat, newly observed card loses its
estimate, dry run, one line failing, all failing, write failing, migration missing, off by default,
once a day, retry), API field (labelled, value fields untouched, expired/malformed hidden, failing
read leaves the page), no write outside the two new tables, migration text, wiring.
`tests/test_cardmarket_guide_archive.py` (21): compaction, damaged/stale/future files, once per
day, one game failing, provider down, no storage, switch and pacing, storage key rules, no overwrite,
access error is not "absent", no database use.
