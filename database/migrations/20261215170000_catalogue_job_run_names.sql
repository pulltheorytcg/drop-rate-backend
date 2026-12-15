-- Two scheduled jobs could never record a run (15 Dec 2026, owner: "Yes, fix them").
--
-- tcg.catalogue_job_runs.job only accepts the names in catalogue_job_runs_job_check. Two jobs added on
-- 11 Dec write names that were never added there, so every receipt insert failed with
-- CheckViolationError:
--   * LIBRARY_COVERAGE (library_coverage.py, #1557): failing every catalogue pass since 12 Dec 12:55Z
--     (the switch went on), re-measuring the whole library each time because no run was ever recorded;
--   * PSA_CACHE_PURGE (psa_cache.py, #1553): failing on every API start since 11 Dec 21:08Z.
-- Because the failure was in the receipt itself, the scheduled-job watch (job_health.py), which reads
-- these receipts, never saw them.
--
-- The list below is the one in 20261114100000_cardtrader_source_preflight_job.sql (the latest migration
-- that defines this constraint) plus the two names; nothing is removed. Every other name the code
-- writes is already accepted (tests/test_catalogue_job_names.py checks this from now on). Existing
-- rows all carry accepted names, so the new constraint validates. One transaction: the table is never
-- without the check.
--
-- Reverse: drop the constraint and add it back with the list of 20261114100000 (only after deleting or
-- renaming any LIBRARY_COVERAGE / PSA_CACHE_PURGE receipts, which the old list rejects).

begin;

alter table tcg.catalogue_job_runs
  drop constraint if exists catalogue_job_runs_job_check;

alter table tcg.catalogue_job_runs
  add constraint catalogue_job_runs_job_check
  check (job = any(array[
    'REFERENCE_PRICES', 'SHOPIFY_SYNC', 'SEALED_REFERENCE_PRICES',
    'CATALOGUE_COVERAGE', 'CATALOGUE_VALUES', 'CARDMARKET_VALUES',
    'POKEWALLET_PRICES', 'POKEWALLET_DBS_PRICES',
    'POKEWALLET_POKEMON_PRICES', 'ONE_PIECE_OFFICIAL_BASE_GUIDES',
    'CARDTRADER_EXPANSION_GUIDES', 'DROP_RATE_DAILY_MODEL',
    'CARDTRADER_SOURCE_PREFLIGHT',
    'LIBRARY_COVERAGE', 'PSA_CACHE_PURGE'
  ]::text[]));

commit;
