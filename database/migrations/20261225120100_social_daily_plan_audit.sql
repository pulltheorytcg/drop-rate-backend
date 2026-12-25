-- Let the app's own audit table record daily social plans and research calls.
--
-- backend/app/social_daily_plan.py writes to tcg.marketplace_audit_events
-- (tcg_api may insert; owner and actor checked by its RLS policy):
--   SOCIAL_RESEARCH_REQUESTED before any paid research call (the per-day call
--   limit counts these), SOCIAL_RESEARCH_FINISHED after it, and
--   SOCIAL_PLAN_CREATED in the same transaction as the plan's marketing job.
-- entity_id is the plan's marketing job id (derived from actor and date).
-- The entity_type check allows LISTING, MEMBERSHIP, RESERVATION,
-- EBAY_INVENTORY_LINK and RECOGNITION_BENCHMARK; this adds SOCIAL_DAILY_PLAN.
--
-- Additive only: every existing value stays allowed; grants, RLS and the
-- append-only rule are unchanged; no table is added. Until it is applied the
-- plan command refuses before any paid call (the REQUESTED row fails the
-- check) and creates no plan job. Any later migration that redefines this
-- check must keep SOCIAL_DAILY_PLAN.
-- One atomic ALTER leaves no interval without the constraint.
set local lock_timeout = '5s';

alter table tcg.marketplace_audit_events
  drop constraint marketplace_audit_events_entity_type_check,
  add constraint marketplace_audit_events_entity_type_check
    check (entity_type in ('LISTING','MEMBERSHIP','RESERVATION','EBAY_INVENTORY_LINK',
                           'RECOGNITION_BENCHMARK','SOCIAL_DAILY_PLAN'));
