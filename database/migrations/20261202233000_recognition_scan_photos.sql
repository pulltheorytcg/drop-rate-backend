-- Keep scan photos privately so scanning can be measured and tuned
-- (owner decision 2 Dec 2026: "Yes, keep them").
--
-- Until now a card scan kept only the photo's SHA-256
-- (tcg.recognition_runs.source_image_sha256), so the founder scan benchmark
-- could not use real scans. After a scan answers, the app now stores the photo
-- in the PRIVATE object store (Supabase Storage, key
-- <prefix>/scan-photos/<owner id>/<run id>.<jpg|png|webp>, never signed, never
-- public, never on a CDN) and records it here: key, size, type and hash only.
--
-- Retention (applied by the app's hourly cleanup, recognition_scan_photos.py):
--   * kept while the seller's LATEST feedback on the scan is a confirmation
--     (CONFIRMED_TOP, CORRECTED_TO_CANDIDATE, CORRECTED_BY_SEARCH);
--   * REJECTED: the latest feedback is a rejection (REJECTED_ALL);
--   * NOT_CONFIRMED_30_DAYS: no confirmation 30 days after the scan;
--   * ACCOUNT_CLOSED: the owner account is no longer active.
-- Deleting marks the row (deleted_at, delete_reason) and then removes the
-- object (object_removed_at). Rows are never deleted, so every deletion stays
-- on record; every insert and update is copied to tcg.audit_events by a
-- trigger, the same way order labels are audited.
--
-- App access (tcg_api): SELECT and INSERT on the table under RLS (a seller
-- records only their own scan, with the scan's own hash). No UPDATE or DELETE:
-- the cleanup changes rows only through the three SECURITY DEFINER functions
-- below, which require a platform admin and re-check the reason under a row
-- lock, so a scan confirmed meanwhile is not deleted.
--
-- Additive only. Rollback (if never used): drop table tcg.recognition_scan_photos;
-- drop function tcg.recognition_scan_photo_due_reason(uuid);
-- drop function tcg.recognition_scan_photos_due(integer);
-- drop function tcg.retire_recognition_scan_photo(uuid);
-- drop function tcg.recognition_scan_photo_object_removed(uuid);
-- drop function tcg.guard_recognition_scan_photo();
-- drop function tcg.audit_recognition_scan_photo_change();
-- (and delete the scan-photos/ prefix in the bucket).

begin;

create table tcg.recognition_scan_photos (
    run_id uuid primary key references tcg.recognition_runs(id),
    owner_id uuid not null references tcg.owners(id),
    object_key text not null unique
        check (object_key ~ '^[A-Za-z0-9_-]+/scan-photos/[0-9a-f-]{36}/[0-9a-f-]{36}\.(jpg|png|webp)$'),
    content_type text not null
        check (content_type in ('image/jpeg','image/png','image/webp')),
    size_bytes integer not null check (size_bytes > 0 and size_bytes <= 12000000),
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz not null default now(),
    deleted_at timestamptz,
    delete_reason text
        check (delete_reason in ('NOT_CONFIRMED_30_DAYS','REJECTED','ACCOUNT_CLOSED')),
    object_removed_at timestamptz,
    check (position(owner_id::text in object_key) > 0 and position(run_id::text in object_key) > 0),
    check ((deleted_at is null) = (delete_reason is null)),
    check (object_removed_at is null or deleted_at is not null)
);

-- The cleanup reads kept photos oldest first.
create index recognition_scan_photos_kept_idx
    on tcg.recognition_scan_photos(created_at)
    where object_removed_at is null;
create index recognition_scan_photos_owner_idx
    on tcg.recognition_scan_photos(owner_id, created_at desc);

alter table tcg.recognition_scan_photos enable row level security;

create policy admin_access on tcg.recognition_scan_photos
    for all to postgres using (true) with check (true);

-- Same owner boundary as the scans themselves: the owner accounts the caller
-- may see (tcg.owners RLS).
create policy own_records_read on tcg.recognition_scan_photos
    for select to tcg_api
    using (owner_id in (select id from tcg.owners));
create policy own_records_insert on tcg.recognition_scan_photos
    for insert to tcg_api
    with check (owner_id in (select id from tcg.owners));

revoke all on tcg.recognition_scan_photos from anon, authenticated;
grant select, insert on tcg.recognition_scan_photos to tcg_api;
revoke update, delete, truncate on tcg.recognition_scan_photos from tcg_api;

-- A record belongs to its scan: same owner and the scan's own photo hash.
-- After that only the deletion markers may be set, each once.
create function tcg.guard_recognition_scan_photo()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if tg_op = 'INSERT' then
        if not exists (
            select 1 from tcg.recognition_runs r
            where r.id = new.run_id and r.owner_id = new.owner_id
              and r.source_image_sha256 = new.sha256) then
            raise exception 'A kept scan photo must match its own scan'
                using errcode = '42501';
        end if;
        if new.deleted_at is not null or new.delete_reason is not null
           or new.object_removed_at is not null then
            raise exception 'A new scan photo record cannot start deleted'
                using errcode = '55000';
        end if;
        return new;
    end if;
    if (pg_catalog.to_jsonb(new) - 'deleted_at' - 'delete_reason' - 'object_removed_at')
       is distinct from
       (pg_catalog.to_jsonb(old) - 'deleted_at' - 'delete_reason' - 'object_removed_at') then
        raise exception 'A kept scan photo record cannot be changed'
            using errcode = '55000';
    end if;
    if old.deleted_at is not null
       and (new.deleted_at is distinct from old.deleted_at
            or new.delete_reason is distinct from old.delete_reason) then
        raise exception 'This scan photo is already marked deleted'
            using errcode = '55000';
    end if;
    if old.object_removed_at is not null
       and new.object_removed_at is distinct from old.object_removed_at then
        raise exception 'This scan photo is already removed'
            using errcode = '55000';
    end if;
    return new;
end;
$guard$;

create trigger recognition_scan_photo_guard
    before insert or update on tcg.recognition_scan_photos
    for each row execute function tcg.guard_recognition_scan_photo();

-- Same audit trail as order labels (20261202180000). The row holds no photo
-- and no address, only the private key, size and hash.
create function tcg.audit_recognition_scan_photo_change()
returns trigger
language plpgsql
security definer
set search_path = ''
as $audit$
begin
    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(
            nullif(pg_catalog.current_setting('tcg.user_id', true), ''),
            session_user::text
        ),
        nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
        tg_op,
        'recognition_scan_photos',
        coalesce(new.run_id, old.run_id),
        case when tg_op = 'INSERT' then null else pg_catalog.to_jsonb(old) end,
        case when tg_op = 'DELETE' then null else pg_catalog.to_jsonb(new) end
    );
    return null;
end;
$audit$;

create trigger recognition_scan_photos_audit
    after insert or update or delete on tcg.recognition_scan_photos
    for each row execute function tcg.audit_recognition_scan_photo_change();

-- Why a kept photo should go now, or null to keep it. Read across owners (a
-- closed account's rows are invisible through tcg.owners RLS), so it is a
-- definer function and only the two admin functions below may call it.
create function tcg.recognition_scan_photo_due_reason(p_run_id uuid)
returns text
language sql
stable
security definer
set search_path = ''
as $reason$
    select case
        when not o.active then 'ACCOUNT_CLOSED'
        when latest.outcome in ('CONFIRMED_TOP','CORRECTED_TO_CANDIDATE','CORRECTED_BY_SEARCH') then null
        when latest.outcome = 'REJECTED_ALL' then 'REJECTED'
        when r.created_at < pg_catalog.now() - interval '30 days' then 'NOT_CONFIRMED_30_DAYS'
        else null
    end
    from tcg.recognition_scan_photos p
    join tcg.recognition_runs r on r.id = p.run_id
    join tcg.owners o on o.id = p.owner_id
    left join lateral (
        select f.outcome
        from tcg.recognition_feedback f
        where f.run_id = p.run_id
        order by f.created_at desc, f.id desc
        limit 1
    ) latest on true
    where p.run_id = p_run_id
$reason$;

-- Work for the cleanup: photos now due for deletion, and photos already
-- marked whose object removal has not been confirmed yet (retried).
create function tcg.recognition_scan_photos_due(p_limit integer)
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
    cross join lateral (select tcg.recognition_scan_photo_due_reason(p.run_id) as reason) d
    where p.object_removed_at is null
      and (p.deleted_at is not null or d.reason is not null)
    order by p.created_at, p.run_id
    limit least(greatest(coalesce(p_limit, 0), 0), 1000);
end;
$due$;

-- Step 1 of a deletion: re-check the reason under a row lock and mark the row.
-- Returns MARKED, ALREADY_MARKED (a retry), NO_LONGER_DUE (confirmed
-- meanwhile: keep it) or NOT_FOUND. Idempotent.
create function tcg.retire_recognition_scan_photo(p_run_id uuid)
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
    v_reason := tcg.recognition_scan_photo_due_reason(p_run_id);
    if v_reason is null then
        return 'NO_LONGER_DUE';
    end if;
    update tcg.recognition_scan_photos
    set deleted_at = pg_catalog.now(), delete_reason = v_reason
    where run_id = p_run_id;
    return 'MARKED';
end;
$retire$;

-- Step 2: the object is gone from storage. Only after step 1. Idempotent.
create function tcg.recognition_scan_photo_object_removed(p_run_id uuid)
returns boolean
language plpgsql
security definer
set search_path = ''
as $removed$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    update tcg.recognition_scan_photos
    set object_removed_at = pg_catalog.now()
    where run_id = p_run_id and deleted_at is not null and object_removed_at is null;
    return found;
end;
$removed$;

revoke all on function tcg.guard_recognition_scan_photo() from public, anon, authenticated;
revoke all on function tcg.audit_recognition_scan_photo_change() from public, anon, authenticated, tcg_api;
revoke all on function tcg.recognition_scan_photo_due_reason(uuid) from public, anon, authenticated, tcg_api;
revoke all on function tcg.recognition_scan_photos_due(integer) from public, anon, authenticated;
revoke all on function tcg.retire_recognition_scan_photo(uuid) from public, anon, authenticated;
revoke all on function tcg.recognition_scan_photo_object_removed(uuid) from public, anon, authenticated;
grant execute on function tcg.recognition_scan_photos_due(integer) to tcg_api;
grant execute on function tcg.retire_recognition_scan_photo(uuid) to tcg_api;
grant execute on function tcg.recognition_scan_photo_object_removed(uuid) to tcg_api;

commit;
