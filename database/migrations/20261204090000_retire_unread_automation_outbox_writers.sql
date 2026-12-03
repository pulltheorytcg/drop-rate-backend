begin;

-- Retire the automation outbox writers that nothing reads.
--
-- Cause (found 4 Dec 2026): the triggers below write every newly APPROVED
-- inventory item and every COMMITTED import batch into tcg.automation_events.
-- Those rows are only ever read by the n8n dispatcher
-- (Dockerfile.automation / backend/scripts/run_automation_dispatcher.py),
-- and that Railway service was never created
-- (docs/N8N_AUTOMATION_FOUNDATION.md: "Railway dispatcher service: NOT CREATED";
-- tcg.automation_component_heartbeats has never had a DISPATCHER row).
-- No event has ever been delivered, and no Shopify link was ever created from
-- one: publication runs through the direct FastAPI path. Each new approval
-- therefore became an undeliverable message, and 30 minutes later the
-- operations monitor (check_automation_outbox_health) failed and re-opened
-- the founders' AUTOMATION_OUTBOX_UNHEALTHY item. Earlier backlogs were
-- cleared by hand (SUPERSEDED), which treated the symptom only.
--
-- This migration stops the writers. The outbox table, its health check and
-- the founder alert stay as they are: the monitor keeps watching the queue
-- and turns green on its own once the remaining pending rows are resolved.
--
-- Reversible: the trigger functions are kept. If a dispatcher is deployed
-- later, re-create the four triggers exactly as in
-- 20260928033000_automation_event_outbox.sql and
-- 20260928211713_import_enrichment_action_queue.sql.

drop trigger if exists inventory_items_emit_approved_event_insert
    on tcg.inventory_items;
drop trigger if exists inventory_items_emit_approved_event_update
    on tcg.inventory_items;
drop trigger if exists import_batches_emit_committed_event_insert
    on tcg.import_batches;
drop trigger if exists import_batches_emit_committed_event_update
    on tcg.import_batches;

-- Audited, exact-row resolution for pending events that can never be
-- delivered. All-or-nothing: every listed id must exist and be PENDING, or
-- nothing changes. Not granted to any application role; it is run by the
-- database owner as a single owner-approved step.
create or replace function tcg.supersede_undeliverable_automation_events(
    p_event_ids uuid[],
    p_reason text,
    p_actor text
)
returns jsonb
language plpgsql
security definer
set search_path to 'pg_catalog'
as $function$
declare
    v_reason text := btrim(coalesce(p_reason,''));
    v_actor text := btrim(coalesce(p_actor,''));
    v_requested integer := coalesce(cardinality(p_event_ids),0);
    v_distinct integer;
    v_locked integer;
    v_event record;
    v_count integer := 0;
begin
    if char_length(v_reason) < 8 or char_length(v_reason) > 500 then
        raise exception 'Supersede reason must be between 8 and 500 characters'
            using errcode='22023';
    end if;
    if char_length(v_actor) < 3 or char_length(v_actor) > 120 then
        raise exception 'Supersede actor must be between 3 and 120 characters'
            using errcode='22023';
    end if;
    if v_requested < 1 or v_requested > 50 then
        raise exception 'Between 1 and 50 event ids must be listed'
            using errcode='22023';
    end if;

    select count(distinct id) into v_distinct
    from unnest(p_event_ids) as t(id)
    where id is not null;
    if v_distinct <> v_requested then
        raise exception 'Event ids must be distinct and not null'
            using errcode='22023';
    end if;

    select count(*) into v_locked
    from (
        select ae.id
        from tcg.automation_events ae
        where ae.id = any(p_event_ids)
          and ae.status='PENDING'
        for update
    ) locked;
    if v_locked <> v_requested then
        raise exception 'Every listed event must exist and still be PENDING (% of % are)',
            v_locked, v_requested
            using errcode='55000';
    end if;

    for v_event in
        select ae.id, ae.event_type, ae.idempotency_key, ae.next_attempt_at
        from tcg.automation_events ae
        where ae.id = any(p_event_ids)
        order by ae.created_at, ae.id
    loop
        update tcg.automation_events
        set status='SUPERSEDED',
            superseded_at=clock_timestamp(),
            superseded_reason=v_reason,
            next_attempt_at='infinity'::timestamptz,
            leased_by=null,
            lease_until=null,
            last_error_code=null,
            updated_at=clock_timestamp()
        where id=v_event.id
          and status='PENDING';

        insert into tcg.audit_events(
          actor,request_id,action,entity_type,entity_id,old_values,new_values
        )
        select
          v_actor,
          null,
          'AUTOMATION_EVENT_SUPERSEDED',
          'AUTOMATION_EVENT',
          ae.id,
          jsonb_build_object(
            'status','PENDING',
            'event_type',v_event.event_type,
            'idempotency_key',v_event.idempotency_key,
            'next_attempt_at',v_event.next_attempt_at
          ),
          jsonb_build_object(
            'status',ae.status,
            'event_type',ae.event_type,
            'idempotency_key',ae.idempotency_key,
            'superseded_at',ae.superseded_at,
            'superseded_reason',ae.superseded_reason
          )
        from tcg.automation_events ae
        where ae.id=v_event.id;

        v_count := v_count + 1;
    end loop;

    return jsonb_build_object(
      'superseded_count',v_count,
      'reason',v_reason,
      'actor',v_actor
    );
end
$function$;

revoke all on function tcg.supersede_undeliverable_automation_events(uuid[],text,text)
  from public;
revoke all on function tcg.supersede_undeliverable_automation_events(uuid[],text,text)
  from anon, authenticated, service_role, tcg_api, tcg_auditor;

commit;
