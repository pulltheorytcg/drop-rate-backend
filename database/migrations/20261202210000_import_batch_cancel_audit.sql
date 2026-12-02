-- Audit every import batch status change (owner's "cancel this import").
-- Additive only: one SECURITY DEFINER trigger function and one trigger.
-- The runtime role has no INSERT on tcg.audit_events, so the audit row is
-- written by the trigger, as for import candidates and sale intent.
-- No grant, row, column or existing trigger changes. Not applied by this PR.
begin;

create or replace function tcg.audit_import_batch_status_change()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    if old.status is not distinct from new.status then
        return null;
    end if;

    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(
            nullif(pg_catalog.current_setting('tcg.user_id', true), ''),
            session_user::text
        ),
        nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
        case when new.status = 'CANCELLED' then 'IMPORT_BATCH_CANCELLED'
             else 'IMPORT_BATCH_STATUS_CHANGED' end,
        'import_batches',
        new.id,
        pg_catalog.jsonb_build_object(
            'status', old.status, 'version', old.version, 'owner_id', old.owner_id
        ),
        pg_catalog.jsonb_build_object(
            'status', new.status, 'version', new.version, 'owner_id', new.owner_id
        )
    );
    return null;
end;
$$;

revoke all on function tcg.audit_import_batch_status_change() from public;

drop trigger if exists import_batches_status_audit on tcg.import_batches;
create trigger import_batches_status_audit
after update of status on tcg.import_batches
for each row
execute function tcg.audit_import_batch_status_change();

commit;

-- Rollback (by hand, only if needed):
--   drop trigger if exists import_batches_status_audit on tcg.import_batches;
--   drop function if exists tcg.audit_import_batch_status_change();
