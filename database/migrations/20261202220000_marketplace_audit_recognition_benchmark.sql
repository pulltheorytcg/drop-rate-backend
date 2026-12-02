-- Let the app's own audit table record scan-vision benchmark runs.
--
-- The benchmark route (backend/app/recognition_benchmark_api.py) writes a
-- STARTED row before any paid AI call and a FINISHED row after; if the STARTED
-- row cannot be written, nothing runs. It wrote to tcg.audit_events, which the
-- app role tcg_api may not insert into (only database triggers and
-- tcg_auditor do), so every run would have been refused in production. It now
-- writes to tcg.marketplace_audit_events (tcg_api may insert; owner and actor
-- checked by its RLS policy), whose entity_type check allows only LISTING,
-- MEMBERSHIP, RESERVATION and EBAY_INVENTORY_LINK (production, read 2 Dec 2026).
-- This adds RECOGNITION_BENCHMARK (entity_id = the benchmark run id).
--
-- Additive only: every existing value stays allowed; grants, RLS and the
-- append-only rule are unchanged. Until it is applied the route refuses to run
-- (the STARTED row fails the check), so nothing is charged. Any later
-- migration that redefines this check must keep RECOGNITION_BENCHMARK.
-- One atomic ALTER leaves no interval without the constraint.
set local lock_timeout = '5s';

alter table tcg.marketplace_audit_events
  drop constraint marketplace_audit_events_entity_type_check,
  add constraint marketplace_audit_events_entity_type_check
    check (entity_type in ('LISTING','MEMBERSHIP','RESERVATION','EBAY_INVENTORY_LINK',
                           'RECOGNITION_BENCHMARK'));
