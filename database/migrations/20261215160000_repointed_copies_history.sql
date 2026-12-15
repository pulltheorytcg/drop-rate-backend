-- Founder read of the duplicate-row moves already made (15 Dec 2026).
--
-- GET /api/v1/founder/catalogue/library-links/duplicate-row-stock/report failed live with 42501: the
-- report read tcg.audit_events directly, and the app's role tcg_api has no SELECT on that table (by
-- design: audit history is written by triggers and SECURITY DEFINER functions, never read by the app).
-- Instead of granting the app the whole audit table, this function returns only the moves made by
-- tcg.repoint_copy_to_linked_row (action INVENTORY_REPOINTED_TO_LINKED_ROW) for the named copies,
-- founder only. No table grant changes. Read only.

create or replace function tcg.repointed_copies(p_inventory_ids uuid[])
returns table(inventory_id uuid, from_catalogue_id uuid, to_catalogue_id uuid, moved_at timestamptz)
language plpgsql
stable
security definer
set search_path to ''
as $repointed$
begin
    if tcg.current_user_id() is null or coalesce(tcg.current_access_role(),'') <> 'PLATFORM_ADMIN' then
        raise exception 'Founder access required' using errcode='42501';
    end if;
    if coalesce(cardinality(p_inventory_ids), 0) > 1000 then
        raise exception 'At most 1000 copies per call' using errcode='22023';
    end if;
    return query
    select a.entity_id, (a.old_values->>'catalogue_id')::uuid, (a.new_values->>'catalogue_id')::uuid, a.occurred_at
      from tcg.audit_events a
     where a.action = 'INVENTORY_REPOINTED_TO_LINKED_ROW'
       and a.entity_type = 'inventory_items'
       and a.entity_id = any(p_inventory_ids)
     order by a.occurred_at, a.id;
end
$repointed$;

revoke all on function tcg.repointed_copies(uuid[]) from public, anon, authenticated, service_role;
grant execute on function tcg.repointed_copies(uuid[]) to tcg_api;
