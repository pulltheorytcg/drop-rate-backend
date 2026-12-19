# Price history reader and estimate trend — 19 December 2026

Status: code, tests and migration file committed on a worktree branch. **Not merged, migration not
applied, all switches off. Nothing in production changed.** No screen reads anything added here.

## Why

`docs/DROP_RATE_ESTIMATE_ENGINE_V1_20261219.md`: about 1,260,300 price-history rows (240 files,
26 Oct to 19 Dec 2026) sit in private storage and no code reads them back, so the estimate engine
has no trend input. Stale evidence only gets a wider band.

## Archive formats (from the writers' code and tests)

| Archive | Writer | Object key | Layout | Recorded hash |
|---|---|---|---|---|
| Reference market history | `reference_history_archive.py` | `<prefix>/reference-history/<sha256>.ndjson.gz` + `<sha256>.manifest.json` | gzip (mtime 0) NDJSON, one `row_to_json` of `tcg.reference_market_history` per line, ordered by id; 12 fields (`id, reference_kind, provider, system_code, language, provider_id, quotes, quote_digest, market_value_minor, market_value_high_minor, pricing_updated_at, recorded_at`). A row is written whenever a printing's evidence changes (`pricing_updated_at`, value or quotes). Quotes carry `source, finish, source_field, original_minor, original_currency, price_gbp_minor, observed_at, valuation_role`. | Manifest `schema = drop-rate-reference-history-postgres-json-gzip-v2` with `row_count, raw_bytes, ndjson_sha256, content_root_sha256` (SHA-256 of the ordered per-line SHA-256 hex) and `gzip_sha256/gzip_bytes`; DB receipt `tcg.reference_history_r2_archives` holds both objects' SHA-256, row count and root. |
| Cardmarket price guide | `cardmarket_guide_archive.py` | `<prefix>/price-archive/cardmarket-price-guide/<game id>/<YYYY-MM-DD>.json.gz` | gzip JSON `{"source":"CARDMARKET_PRICE_GUIDE","game_id","currency":"EUR","created_at","columns":["idProduct",...sorted],"rows":[[...],...]}`, compact separators, numbers and nulls only | SHA-256 of the gzip bytes in object metadata `sha256` (no DB row) |

## What was built

* `backend/app/price_history_reader.py` — verifies each file (history: receipt ↔ manifest ↔ gzip
  SHA-256 ↔ every line's schema/order ↔ count, raw bytes, NDJSON SHA-256 and content root; guide:
  metadata SHA-256, format, game, date) and streams it into daily points. Refused files are recorded
  `REJECTED` with a reason (`WRONG_VERSION`, `HASH_MISMATCH`, `MANIFEST_DIFFERS_FROM_RECEIPT`,
  `CONTENT_MISMATCH`, `TRUNCATED`, `DAMAGED`, `OVER_LIMIT`, `STORAGE_FAILED`) and retried at most 3
  times. A file's points and its `DONE` record commit in one transaction. Invalid quotes/rows inside
  a verified file are skipped and counted. Bounded: 8 files and 300 s a pass, 5,000-point write
  batches, 1,000,000 points a file, local temp copies streamed.
* Points: history row → `REFERENCE_MARKET_VALUE / market_value` in GBP (the accepted library
  value) and one point per priced quote in its own currency (`source_field|finish`). Guide →
  `trend`, `trend-foil`, `trend-holo` in EUR cents, only for games in `TCG_PRICE_HISTORY_GUIDE_GAMES`.
  One point per series per UTC day: the day's latest observation.
* `object_storage.py` — read-only helpers: `reference_history_object_size`,
  `list_price_archive_days`, `download_price_archive` (checks the recorded SHA-256).
* Migration `20261219210000_price_history_points.sql` (NOT applied): `tcg.price_history_series`,
  `tcg.price_history_points` (PK `series_id, day`), `tcg.price_history_files`; forced RLS, no DELETE
  grant; private function `tcg_private.reference_history_r2_archive_files()` (tcg_api cannot read
  the receipts table); job name `PRICE_HISTORY_BACKFILL` added to `catalogue_job_runs_job_check`.
  Checked by applying it twice to a disposable PostgreSQL 16 and running every reader statement as
  `tcg_api` (re-run adds nothing, later same-day observation wins, older never, DELETE refused).
* Job `PRICE_HISTORY_BACKFILL` in `catalogue_maintenance.daily_pass`, guarded like the other 19 Dec
  hooks. Hourly while files remain, daily once caught up. Migration missing: `MIGRATION_MISSING`,
  storage not touched.
* Trend: `value_at`, `movement` (median of latest / N-days-ago over a group's items with both
  points; `None` under 5 items), `load_line_series`. In `drop_rate_estimates.py`, behind
  `TCG_DROP_RATE_ESTIMATES_TREND_ENABLED`: a STALE_OBSERVED estimate (7-30 days) is multiplied by
  its set-and-rarity group's movement (`cohort_key`, the printing itself left out) between its
  evidence day and today; ratios outside 0.5-2x are not used; the band keeps the old band and widens
  to cover the new value; every cap, method, class, confidence and table check is unchanged. Switch
  off: output byte-identical to v1 (golden fixture `tests/fixtures/drop_rate_estimates_v1_golden.json`).

## Size

Measured with the migration's DDL on PostgreSQL 16: **96 bytes a point, 330 bytes a series**,
indexes included. The 1,260,300 archived rows give at most ~2.6 million points and ~185,000 series:
**~310 MB**. Under 500 MB, so no rollup is built (it would also have to delete points). New daily
archives add ~48,000 points (~4.6 MB) a day, ~1.7 GB a year; the database is 2.09 GB on Pro
(pause at 7 GB). Guides for all six games would add ~400,000 points (~38 MB) a day, hence the
per-game switch. **Decision needed within the year:** weekly rollup of points older than 60 days,
or a retention rule (the archive files stay the record either way).

## Not verified here

Production storage is not readable from the build container: the real 240 files, their manifests,
the share of priced quotes per row and the real point count were not seen. Every test uses files
written with the writers' own functions (`export_snapshot`, `put_verified_file`, `compact`,
`put_price_archive`).

## First backfill (founder / production)

1. Merge and deploy (nothing changes: switches off).
2. Apply `20261219210000_price_history_points.sql`.
3. Set `TCG_PRICE_HISTORY_READER_ENABLED=true` (leave `TCG_PRICE_HISTORY_GUIDE_GAMES` empty).
4. After the next catalogue pass: `select status, report from tcg.catalogue_job_runs where
   job='PRICE_HISTORY_BACKFILL' order by started_at desc limit 5;` — expect `files_read` 8 a pass,
   `rejected` `{}`, `remaining` falling to 0 in ~30 hourly passes.
5. Check: `select status, reason, count(*), sum(points_read) from tcg.price_history_files group by 1,2;`
   (240 DONE), `select count(*) from tcg.price_history_points;` and
   `select pg_total_relation_size('tcg.price_history_points');` (expect ≤ ~310 MB).
6. Only then set `TCG_DROP_RATE_ESTIMATES_TREND_ENABLED=true` and read `report->'lines'->...->'trend'`
   in the next `tcg.drop_rate_estimate_runs` receipt (`adjusted` count, `unavailable` null).

Pause: switch off. Undo: rollback block in the migration file.
