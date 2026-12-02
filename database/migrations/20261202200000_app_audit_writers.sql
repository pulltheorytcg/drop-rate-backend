-- Audit writers for the four app paths that inserted into tcg.audit_events
-- directly.
--
-- Production (read-only check, 2 Dec 2026): tcg_api has no INSERT privilege
-- on tcg.audit_events (only postgres and tcg_auditor do; RLS forced). A direct
-- insert from the app is refused with 42501 and rolls back its transaction:
--   * shopify_pipeline._discard_one_orphan_draft  SHOPIFY_ORPHAN_DRAFT_DELETED
--   * stripe_connect.approve_payout_request       STRIPE_PAYOUT_APPROVED
--   * stripe_connect.reject_stripe_payout         STRIPE_PAYOUT_REJECTED
--   * payout_execution.execute_payout             STRIPE_PAYOUT_TRANSFERRED
-- None of these has ever run in production (0 audit rows for the four
-- actions, 0 payout requests, 0 payout executions).
--
-- Each function writes exactly one action/entity_type, takes the actor from
-- tcg.current_user_id() (never from the caller), and checks the caller's
-- role itself. No table privilege is granted to tcg_api.
--
-- Additive only: four new functions, no table, policy or grant on a table
-- changes.
-- Rollback (before the app calls them):
--   drop function tcg.record_shopify_orphan_draft_deleted_audit(text, uuid, jsonb);
--   drop function tcg.record_stripe_payout_approved_audit(text, uuid, jsonb, jsonb);
--   drop function tcg.record_stripe_payout_rejected_audit(text, uuid, jsonb, jsonb);
--   drop function tcg.record_stripe_payout_transferred_audit(text, uuid, jsonb, jsonb);

begin;

-- A seller (or the founder) took a card off sale and Drop Rate deleted the
-- Shopify DRAFT an interrupted publish left behind. Same actor rule as
-- publication: an active OWNER/PLATFORM_ADMIN member of the item's own owner,
-- or the platform administrator. The owner is read from the item, never
-- trusted from the caller.
create or replace function tcg.record_shopify_orphan_draft_deleted_audit(
    p_request_id text,
    p_inventory_id uuid,
    p_old_values jsonb
)
returns void
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_user_id uuid := tcg.current_user_id();
    v_owner_id uuid;
begin
    if v_user_id is null then
        raise exception 'Authenticated user required' using errcode = '42501';
    end if;

    select i.owner_id into v_owner_id
    from tcg.inventory_items i
    where i.id = p_inventory_id;

    if v_owner_id is null then
        raise exception 'Inventory item not found' using errcode = 'P0002';
    end if;

    if not tcg.shopify_publication_user_allowed(v_owner_id, v_user_id) then
        raise exception 'Not allowed to act for this inventory owner' using errcode = '42501';
    end if;

    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        v_user_id::text,
        nullif(p_request_id, ''),
        'SHOPIFY_ORPHAN_DRAFT_DELETED',
        'INVENTORY_ITEM',
        p_inventory_id,
        p_old_values,
        null
    );
end;
$function$;

-- The founder approved a payout request. Called in the approval transaction,
-- after the request is set APPROVED; nothing has been sent to Stripe yet, so a
-- refusal here safely rolls the approval back.
create or replace function tcg.record_stripe_payout_approved_audit(
    p_request_id text,
    p_payout_request_id uuid,
    p_old_values jsonb,
    p_new_values jsonb
)
returns void
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_user_id uuid := tcg.current_user_id();
begin
    if v_user_id is null then
        raise exception 'Authenticated user required' using errcode = '42501';
    end if;

    if not tcg.is_platform_admin() then
        raise exception 'Platform administrator access required' using errcode = '42501';
    end if;

    if not exists (
        select 1 from tcg.payout_requests
        where id = p_payout_request_id and status = 'APPROVED'
    ) then
        raise exception 'Payout request is not approved' using errcode = '55000';
    end if;

    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        v_user_id::text,
        nullif(p_request_id, ''),
        'STRIPE_PAYOUT_APPROVED',
        'PAYOUT_REQUEST',
        p_payout_request_id,
        p_old_values,
        p_new_values
    );
end;
$function$;

-- The founder rejected a payout request (no money involved).
create or replace function tcg.record_stripe_payout_rejected_audit(
    p_request_id text,
    p_payout_request_id uuid,
    p_old_values jsonb,
    p_new_values jsonb
)
returns void
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_user_id uuid := tcg.current_user_id();
begin
    if v_user_id is null then
        raise exception 'Authenticated user required' using errcode = '42501';
    end if;

    if not tcg.is_platform_admin() then
        raise exception 'Platform administrator access required' using errcode = '42501';
    end if;

    if not exists (
        select 1 from tcg.payout_requests
        where id = p_payout_request_id and status = 'REJECTED'
    ) then
        raise exception 'Payout request is not rejected' using errcode = '55000';
    end if;

    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        v_user_id::text,
        nullif(p_request_id, ''),
        'STRIPE_PAYOUT_REJECTED',
        'PAYOUT_REQUEST',
        p_payout_request_id,
        p_old_values,
        p_new_values
    );
end;
$function$;

-- Stripe confirmed a transfer. This runs in the same transaction as the
-- PAYOUT ledger debit, AFTER the money has moved, so it deliberately checks
-- no more than it must: a refusal here would roll back the ledger record of a
-- real transfer. It requires the platform administrator (as the rest of that
-- transaction does) and an existing payout request, not a particular status.
create or replace function tcg.record_stripe_payout_transferred_audit(
    p_request_id text,
    p_payout_request_id uuid,
    p_old_values jsonb,
    p_new_values jsonb
)
returns void
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_user_id uuid := tcg.current_user_id();
begin
    if v_user_id is null then
        raise exception 'Authenticated user required' using errcode = '42501';
    end if;

    if not tcg.is_platform_admin() then
        raise exception 'Platform administrator access required' using errcode = '42501';
    end if;

    if not exists (select 1 from tcg.payout_requests where id = p_payout_request_id) then
        raise exception 'Payout request not found' using errcode = 'P0002';
    end if;

    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        v_user_id::text,
        nullif(p_request_id, ''),
        'STRIPE_PAYOUT_TRANSFERRED',
        'PAYOUT_REQUEST',
        p_payout_request_id,
        p_old_values,
        p_new_values
    );
end;
$function$;

revoke all on function tcg.record_shopify_orphan_draft_deleted_audit(text, uuid, jsonb)
    from public, anon, authenticated, service_role;
revoke all on function tcg.record_stripe_payout_approved_audit(text, uuid, jsonb, jsonb)
    from public, anon, authenticated, service_role;
revoke all on function tcg.record_stripe_payout_rejected_audit(text, uuid, jsonb, jsonb)
    from public, anon, authenticated, service_role;
revoke all on function tcg.record_stripe_payout_transferred_audit(text, uuid, jsonb, jsonb)
    from public, anon, authenticated, service_role;

grant execute on function tcg.record_shopify_orphan_draft_deleted_audit(text, uuid, jsonb) to tcg_api;
grant execute on function tcg.record_stripe_payout_approved_audit(text, uuid, jsonb, jsonb) to tcg_api;
grant execute on function tcg.record_stripe_payout_rejected_audit(text, uuid, jsonb, jsonb) to tcg_api;
grant execute on function tcg.record_stripe_payout_transferred_audit(text, uuid, jsonb, jsonb) to tcg_api;

commit;
