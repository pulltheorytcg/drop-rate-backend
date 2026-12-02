-- Let the app's own audit table record payouts, Shopify draft clean-ups and
-- founder Shopify jobs.
--
-- The app connects as tcg_api, which has no privilege on tcg.audit_events
-- (only database triggers and tcg_auditor write there). Four app writes on
-- main inserted into tcg.audit_events directly and would have been refused in
-- production the first time they ran: payout approved, rejected and sent
-- (stripe_connect.py, payout_execution.py) and the Shopify orphan-draft delete
-- (shopify_pipeline.py). They now write to tcg.marketplace_audit_events, which
-- tcg_api may insert into (owner and actor checked by its RLS policy). Its
-- entity_type check allows only LISTING, MEMBERSHIP, RESERVATION and
-- EBAY_INVENTORY_LINK, so this adds:
--   PAYOUT_REQUEST   payout approved / rejected / transferred
--   INVENTORY_ITEM   Shopify orphan draft deleted
--   SHOPIFY_OPS_RUN  founder SEO re-sync and small-picture runs (shopify_ops.py)
--
-- Additive only: every existing value stays allowed, grants, RLS and the
-- append-only rule are unchanged. Apply before the code that uses it is
-- deployed; until then those writes fail the check instead of the privilege.
-- One atomic ALTER leaves no interval without the constraint.
set local lock_timeout = '5s';

alter table tcg.marketplace_audit_events
  drop constraint marketplace_audit_events_entity_type_check,
  add constraint marketplace_audit_events_entity_type_check
    check (entity_type in ('LISTING','MEMBERSHIP','RESERVATION','EBAY_INVENTORY_LINK',
                           'PAYOUT_REQUEST','INVENTORY_ITEM','SHOPIFY_OPS_RUN'));
