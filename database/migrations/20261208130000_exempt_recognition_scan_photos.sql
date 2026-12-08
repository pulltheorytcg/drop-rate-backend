-- Scan-photo retention exemption for founder and listed test accounts (8 Dec 2026).
--
-- The scan bench (Plan 25, Section D2) labels stored scan photos. A bench label
-- is not seller feedback, so the hourly cleanup (20261202233000) would delete
-- those photos: within the hour when the seller tapped "none of these", or 30
-- days after the scan when nobody confirmed it.
--
-- Photos from founder accounts (owner_type FOUNDER) and from the owners the app
-- passes in (its existing founder/test allow-lists) are exempt from those two
-- rules. A closed account is still cleaned up. Every other seller is cleaned up
-- exactly as before: the reason itself comes from the unchanged
-- tcg.recognition_scan_photo_due_reason(uuid).
--
-- New overloads only; the existing functions are not changed, so the app can
-- switch back to them (TCG_SCAN_PHOTO_FOUNDER_EXEMPT_ENABLED=false).
--
-- Additive only. Rollback (if never used):
-- drop function tcg.recognition_scan_photo_due_reason(uuid, uuid[]);
-- drop function tcg.recognition_scan_photos_due(integer, uuid[]);
-- drop function tcg.retire_recognition_scan_photo(uuid, uuid[]);

begin;

create function tcg.recognition_scan_photo_due_reason(p_run_id uuid, p_exempt_owner_ids uuid[])
returns text
language sql
stable
security definer
set search_path = ''
as $reason$
    select case
        when d.reason in ('REJECTED', 'NOT_CONFIRMED_30_DAYS')
         and (p.owner_id = any(coalesce(p_exempt_owner_ids, '{}'::uuid[]))
              or o.owner_type = 'FOUNDER')
            then null
        else d.reason
    end
    from tcg.recognition_scan_photos p
    join tcg.owners o on o.id = p.owner_id
    cross join lateral (select tcg.recognition_scan_photo_due_reason(p.run_id) as reason) d
    where p.run_id = p_run_id
$reason$;

create function tcg.recognition_scan_photos_due(p_limit integer, p_exempt_owner_ids uuid[])
returns table(run_id uuid, object_key text, reason text)
language plpgsql
stable
security definer
set search_path = ''
as $due$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return query
    select p.run_id, p.object_key, coalesce(p.delete_reason, d.reason)
    from tcg.recognition_scan_photos p
    cross join lateral (
        select tcg.recognition_scan_photo_due_reason(p.run_id, p_exempt_owner_ids) as reason
    ) d
    where p.object_removed_at is null
      and (p.deleted_at is not null or d.reason is not null)
    order by p.created_at, p.run_id
    limit least(greatest(coalesce(p_limit, 0), 0), 1000);
end;
$due$;

create function tcg.retire_recognition_scan_photo(p_run_id uuid, p_exempt_owner_ids uuid[])
returns text
language plpgsql
security definer
set search_path = ''
as $retire$
declare
    v_row tcg.recognition_scan_photos%rowtype;
    v_reason text;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    select * into v_row from tcg.recognition_scan_photos
    where run_id = p_run_id for update;
    if not found then
        return 'NOT_FOUND';
    end if;
    if v_row.deleted_at is not null then
        return 'ALREADY_MARKED';
    end if;
    v_reason := tcg.recognition_scan_photo_due_reason(p_run_id, p_exempt_owner_ids);
    if v_reason is null then
        return 'NO_LONGER_DUE';
    end if;
    update tcg.recognition_scan_photos
    set deleted_at = pg_catalog.now(), delete_reason = v_reason
    where run_id = p_run_id;
    return 'MARKED';
end;
$retire$;

revoke all on function tcg.recognition_scan_photo_due_reason(uuid, uuid[]) from public, anon, authenticated, tcg_api;
revoke all on function tcg.recognition_scan_photos_due(integer, uuid[]) from public, anon, authenticated;
revoke all on function tcg.retire_recognition_scan_photo(uuid, uuid[]) from public, anon, authenticated;
grant execute on function tcg.recognition_scan_photos_due(integer, uuid[]) to tcg_api;
grant execute on function tcg.retire_recognition_scan_photo(uuid, uuid[]) to tcg_api;

commit;
