-- Keep the live pre-read frames of founder and test-account scans for the scan bench (8 Dec 2026).
--
-- While a founder or listed test account frames a card, the scanner already
-- sends the number strip to /api/v1/recognition/pre-read a few times a second
-- (live_pre_read.py). Until now nothing was stored. The app now keeps the
-- sharpest few strips (at most 5) of each kept scan in the PRIVATE object
-- store under <prefix>/scan-frames/<owner id>/<run id>/<n>.jpg, never signed,
-- never public, and records them here: key, size, hash, sharpness and the
-- pre-read's own answer for that strip. The capture measures and lens class are
-- already kept on the scan (tcg.recognition_runs.provider_evidence).
--
-- A frame belongs to a kept scan photo and goes with it: when the photo is
-- marked deleted (tcg.recognition_scan_photos retention), the cleanup removes
-- the frames' objects and records that here. Rows are never deleted; every
-- insert and update is copied to tcg.audit_events.
--
-- App access (tcg_api): SELECT and INSERT under RLS (own scans only). No UPDATE
-- or DELETE: removal goes through two admin-only SECURITY DEFINER functions.
--
-- Additive only. Rollback (if never used): drop table tcg.recognition_scan_frames;
-- drop function tcg.recognition_scan_frames_due(integer);
-- drop function tcg.recognition_scan_frame_object_removed(uuid, smallint);
-- drop function tcg.guard_recognition_scan_frame();
-- drop function tcg.audit_recognition_scan_frame_change();
-- (and delete the scan-frames/ prefix in the bucket).

begin;

create table tcg.recognition_scan_frames (
    run_id uuid not null references tcg.recognition_scan_photos(run_id),
    frame_index smallint not null check (frame_index between 0 and 4),
    owner_id uuid not null references tcg.owners(id),
    object_key text not null unique
        check (object_key ~ '^[A-Za-z0-9_-]+/scan-frames/[0-9a-f-]{36}/[0-9a-f-]{36}/[0-4]\.jpg$'),
    size_bytes integer not null check (size_bytes > 0 and size_bytes <= 400000),
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    sharpness real not null check (sharpness >= 0),
    seconds_before_scan real not null check (seconds_before_scan >= 0 and seconds_before_scan <= 120),
    pre_read_number text check (pre_read_number is null or length(pre_read_number) <= 40),
    pre_read_confidence real check (pre_read_confidence is null or pre_read_confidence between 0 and 1),
    created_at timestamptz not null default now(),
    object_removed_at timestamptz,
    primary key (run_id, frame_index),
    check (position(owner_id::text in object_key) > 0 and position(run_id::text in object_key) > 0)
);

create index recognition_scan_frames_kept_idx
    on tcg.recognition_scan_frames(run_id)
    where object_removed_at is null;

alter table tcg.recognition_scan_frames enable row level security;

create policy admin_access on tcg.recognition_scan_frames
    for all to postgres using (true) with check (true);
create policy own_records_read on tcg.recognition_scan_frames
    for select to tcg_api
    using (owner_id in (select id from tcg.owners));
create policy own_records_insert on tcg.recognition_scan_frames
    for insert to tcg_api
    with check (owner_id in (select id from tcg.owners));

revoke all on tcg.recognition_scan_frames from anon, authenticated;
grant select, insert on tcg.recognition_scan_frames to tcg_api;
revoke update, delete, truncate on tcg.recognition_scan_frames from tcg_api;

-- A frame belongs to a kept, not deleted scan photo of the same owner. After
-- that only the removal marker may be set, once.
create function tcg.guard_recognition_scan_frame()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if tg_op = 'INSERT' then
        if not exists (
            select 1 from tcg.recognition_scan_photos p
            where p.run_id = new.run_id and p.owner_id = new.owner_id and p.deleted_at is null) then
            raise exception 'A kept scan frame must belong to its own kept scan photo'
                using errcode = '42501';
        end if;
        if new.object_removed_at is not null then
            raise exception 'A new scan frame record cannot start removed'
                using errcode = '55000';
        end if;
        return new;
    end if;
    if (pg_catalog.to_jsonb(new) - 'object_removed_at') is distinct from (pg_catalog.to_jsonb(old) - 'object_removed_at') then
        raise exception 'A kept scan frame record cannot be changed'
            using errcode = '55000';
    end if;
    if old.object_removed_at is not null and new.object_removed_at is distinct from old.object_removed_at then
        raise exception 'This scan frame is already removed'
            using errcode = '55000';
    end if;
    return new;
end;
$guard$;

create trigger recognition_scan_frame_guard
    before insert or update on tcg.recognition_scan_frames
    for each row execute function tcg.guard_recognition_scan_frame();

create function tcg.audit_recognition_scan_frame_change()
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
        'recognition_scan_frames',
        coalesce(new.run_id, old.run_id),
        case when tg_op = 'INSERT' then null else pg_catalog.to_jsonb(old) end,
        case when tg_op = 'DELETE' then null else pg_catalog.to_jsonb(new) end
    );
    return null;
end;
$audit$;

create trigger recognition_scan_frames_audit
    after insert or update or delete on tcg.recognition_scan_frames
    for each row execute function tcg.audit_recognition_scan_frame_change();

-- Work for the cleanup: frames whose scan photo is marked deleted and whose
-- object is not yet removed.
create function tcg.recognition_scan_frames_due(p_limit integer)
returns table(run_id uuid, frame_index smallint, object_key text)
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
    select f.run_id, f.frame_index, f.object_key
    from tcg.recognition_scan_frames f
    join tcg.recognition_scan_photos p on p.run_id = f.run_id
    where f.object_removed_at is null and p.deleted_at is not null
    order by f.run_id, f.frame_index
    limit least(greatest(coalesce(p_limit, 0), 0), 1000);
end;
$due$;

-- The object is gone from storage. Only for a frame whose photo is marked deleted. Idempotent.
create function tcg.recognition_scan_frame_object_removed(p_run_id uuid, p_frame_index smallint)
returns boolean
language plpgsql
security definer
set search_path = ''
as $removed$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    update tcg.recognition_scan_frames f
    set object_removed_at = pg_catalog.now()
    where f.run_id = p_run_id and f.frame_index = p_frame_index and f.object_removed_at is null
      and exists (select 1 from tcg.recognition_scan_photos p
                  where p.run_id = f.run_id and p.deleted_at is not null);
    return found;
end;
$removed$;

revoke all on function tcg.guard_recognition_scan_frame() from public, anon, authenticated;
revoke all on function tcg.audit_recognition_scan_frame_change() from public, anon, authenticated, tcg_api;
revoke all on function tcg.recognition_scan_frames_due(integer) from public, anon, authenticated;
revoke all on function tcg.recognition_scan_frame_object_removed(uuid, smallint) from public, anon, authenticated;
grant execute on function tcg.recognition_scan_frames_due(integer) to tcg_api;
grant execute on function tcg.recognition_scan_frame_object_removed(uuid, smallint) to tcg_api;

commit;
