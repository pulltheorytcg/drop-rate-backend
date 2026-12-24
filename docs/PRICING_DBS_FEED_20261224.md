# PokeWallet Dragon Ball feed: why it stopped, what is honest to show, how to bring it back (24 Dec 2026)

Owner, 24 Dec 2026: "Bring those back" (about 570 Masters guides from the PokeWallet Dragon Ball
feed that now count as STALE_EVIDENCE). Everything below was read on production (Supabase
`ozrxenrdladkooixutmm`), read-only. Nothing was written and no Railway setting was changed.

## 1. Why it stopped (two causes, both settings)

The feed's figures sit in `tcg.reference_catalogue_prices`: 571 Masters rows (288
`POKEWALLET_DBS_CARDMARKET_CATALOGUE`, Cardmarket EUR trend; 283
`POKEWALLET_DBS_TCGPLAYER_CATALOGUE`, TCGplayer USD market price) and 88 Fusion World rows. All are
past their one-day expiry. All 571 Masters rows are base printings (`<set>:<number>.png`) and have
no current price from any other route.

`tcg.catalogue_job_runs`, job `POKEWALLET_DBS_PRICES`, by day:

| Days | importer_revision | Matches | Writes |
|---|---|---|---|
| 25 to 29 Oct | 31 (apply) | 220 to 450 a day | 211 to 421 a day |
| 30 Oct to 4 Dec | 131 (apply + coverage-first) | 0 to 10 a day | 1 on 30 Oct, 1 on 28 Nov, else 0 |
| after 4 Dec 09:00 UTC | none | | |

1. **29 Oct: `TCG_POKEWALLET_PRICING_COVERAGE_FIRST_ENABLED` was turned on** (revision 31 to 131;
   the +100 is that switch). In coverage-first mode a card that already has a guide is never
   chosen for refresh (`eligible()`); only unpriced cards are searched
   (`docs/ONE_PIECE_ARTWORK_PRICE_MATCHING.md`: "Turn this flag OFF after the coverage push so
   normal daily guide refreshes resume"). It was never turned off. From then on the feed searched
   only the 275 shards of cards it had already failed to match (same-number competitors:
   `candidate_numbers` > 0, `unique_sources` 0), so it matched about nothing, and its own 571
   guides were never refreshed and expired. The provider did not change: pages were complete
   (16 to 31 rows a shard, no invalid-page reasons), and the key worked (no `reason` on any
   receipt).
2. **4 Dec: master switch `TCG_POKEWALLET_ENABLED` (default off)**, owner decision of 4 Dec
   ("eBay, then Cardmarket, and nothing else", BUILD_STATUS 4 Dec). Last receipt 4 Dec 09:00 UTC.
   No receipt since. The free plan's hourly quota was never the cause.

## 2. Is the figure honest to show today?

- **Cardmarket quotes (288 rows): yes, on the same footing as the 5,758 Masters guides the
  Cardmarket file already shows.** The figure is the Cardmarket `trend` of the one product
  PokeWallet links to the card, in EUR, converted at the ECB rate of the day, marked
  `MIXED_LANGUAGE_REFERENCE`, `physical_valuation_eligible=false`, never a sold price. The match
  is exact: Bandai release, printed number, name and rarity must agree, and the number must have
  exactly one PokeWallet row in that release. Only base printings (`.png` ids) are matched; `_PR`,
  `_SPR`, `_BD`, promos and parallels are refused. The screen maps this source to a Cardmarket
  guide (`catalogue_browser.price_columns`, else branch), which is what it is.
- **TCGplayer quotes (283 rows): no.** They are US-market USD prices. The catalogue screen has no
  case for `POKEWALLET_DBS_TCGPLAYER_CATALOGUE`, so it falls to the else branch: basis "Raw ·
  Cardmarket", source `TCGDEX_CARDMARKET`, a European guide in bare GBP. That conflicts with the
  rules that keep TCGplayer figures as "US context" (`TCGCSV_TCGPLAYER_CATALOGUE` is not shown as
  a guide). Reviving the feed as it was would put 283 US prices on screen as Cardmarket prices.
  Fixed below.
- **Residual risk, not verified by eye:** uniqueness is proved among PokeWallet's rows for the
  number, not against Cardmarket's own product list. A later check could compare each linked
  Cardmarket URL with the Cardmarket file before showing.

## 3. What was changed (branch `claude/pricing-dbs-feed`)

1. **No TCGplayer fallback (bug fix in an already-switched path).** `source_guide` uses the
   Cardmarket quote or nothing, for every release; the run never asks for a USD rate. Receipts
   carry `quote_markets: ["CARDMARKET"]`. `SOURCE_TCG` stays in `SOURCES` only so an expired
   TCGplayer guide can be replaced by a Cardmarket one. `POKEWALLET_DBS_JOB_REVISION` 3 to 4, so
   the first run after release is visible in `importer_revision`.
2. **`TCG_POKEWALLET_ONE_PIECE_ENABLED` (new, default off).** Before, the master switch alone ran
   the One Piece job (`POKEWALLET_PRICES`). Now it needs its own switch, so turning the master
   switch on brings back only Dragon Ball.
3. **`TCG_POKEWALLET_DBS_REFRESH_ONLY_ENABLED` (new, default off).** Searches only this feed's own
   guides older than 12 hours (before their one-day expiry), never unpriced cards, never another
   source's guide or a card with a current detail price. Coverage-first does not apply in this
   mode. Revision +1000. Why: the 575 own guides sit in 259 search shards (571 Masters in 255);
   the 693 unpriced cards add about 411 shards that matched nothing for a month. At the feed's 18
   requests an hour, a full sweep takes about 34 hours (longer than the one-day expiry); refresh
   only takes about 14.

Tests: `tests/test_pokewallet_dragon_ball_market.py` (no TCGplayer quote whatever the rates; EUR
trend conversion and non-physical markers; no USD rate requested; expired TCGplayer guide replaced
by a Cardmarket one; refresh-only selection: own expired, own before expiry, just written,
unpriced, other source, current detail price, missing stamp; refresh-only run spends no request
on unpriced cards), `tests/test_catalogue_maintenance.py` (master switch runs only the jobs whose
own switch is on; One Piece switch absent means off; refresh-only reaches the job and the
revision; defaults off), `tests/test_hourly_pricing_priority.py` updated for the One Piece switch.

## 4. Release steps (lead; names only)

1. Merge and deploy. Nothing changes: the master switch is off.
2. On Railway, check (names, not values): `TCG_POKEWALLET_API_KEY` is present (a `pk_live_` key
   for `api.pokewallet.io`; it worked on 4 Dec, not checked since). If it is missing, ask the owner
   for a PokeWallet key for host `api.pokewallet.io`.
3. Make sure these are unset or false, so nothing else comes back:
   `TCG_POKEWALLET_ONE_PIECE_ENABLED`, `TCG_POKEWALLET_POKEMON_ENABLED`,
   `TCG_POKEWALLET_PRICING_COVERAGE_FIRST_ENABLED`.
4. Set `TCG_POKEWALLET_DBS_ENABLED=true`, `TCG_POKEWALLET_DBS_APPLY_ENABLED=true`,
   `TCG_POKEWALLET_DBS_REFRESH_ONLY_ENABLED=true`, then `TCG_POKEWALLET_ENABLED=true` last.
   (Optional trial first: leave `..._APPLY_ENABLED` unset for one hour; the receipt is a dry run of
   at most 8 requests.)
5. First receipt (`tcg.catalogue_job_runs`, job `POKEWALLET_DBS_PRICES`, next hour):
   `importer_revision` 1041 (1040 for a dry run), `refresh_only` true, `quote_markets`
   `["CARDMARKET"]`, `requests` up to 18, `checked_references` about 13,900, `target_prefixes`
   about 259, `provider_failures` 0, no `reason`, `matches` and `writes_attempted` above 0. A
   `reason` of `UPSTREAM_HTTP_401`/`403` means the key; `RATE_LIMITED` or `SHARED_QUOTA_LOW` the
   plan.
6. After about 15 hours: count Masters rows whose first quote source is
   `POKEWALLET_DBS_CARDMARKET_CATALOGUE` with `expires_at > now()`.

Expected: up to the 288 Masters rows that were Cardmarket guides (and 4 Fusion World rows; the
other 84 Fusion World cards now have a current price from another route and are left alone), if
PokeWallet still lists them as before. Most of the 283 TCGplayer rows will stay unpriced:
they fell to TCGplayer because PokeWallet had no single positive Cardmarket quote for them. No
other honest route was found for them today (the Cardmarket file refuses them; CardTrader asking
is not shown as a price by the owner's 4 Dec decision). Their expired rows stay as history and
are not shown, as now.

Not verified: PokeWallet's current data. `api.pokewallet.io` is blocked from this container
(proxy 403), so nothing was checked live; the change is built and tested against recorded fixtures.
