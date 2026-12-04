-- Record of each person's choice about keeping their collection on a device
-- (plan 24-H part 3; owner decision 3 Dec 2026: "stay signed in, but also
-- consent when they sign up").
--
-- Keeping someone signed in at their request needs clear information, not
-- consent. Keeping their collection and card data on the device purely so the
-- app opens faster is optional: it is off until the person says yes, and this
-- table is the record of every yes, no and withdrawal (PECR regulation 6 and
-- Schedule A1; UK GDPR accountability). One row per decision:
--   who (auth user and the owner account they were using), which version of
--   the storage notice they were shown, what they chose, where they chose it
--   (sign-up, the one-off question at sign-in, or the profile switch), the
--   class of device (phone / tablet / desktop: never a device identifier),
--   and when (set by the database, not by the browser).
--
-- Append-only. The app (tcg_api) may SELECT and INSERT its own rows under
-- RLS; it has no UPDATE or DELETE. A trigger refuses any UPDATE by any role,
-- so a recorded choice cannot be rewritten; a later choice is a new row.
-- DELETE stays possible for the table owner only (a lawful erasure request)
-- and is audited. Every insert and delete is copied to tcg.audit_events by a
-- trigger, the same way scan-photo records and order labels are audited.
--
-- Additive only: no existing table, grant, policy or row changes.
-- Rollback (if never used): drop table tcg.device_storage_consents;
-- drop function tcg.guard_device_storage_consent();
-- drop function tcg.audit_device_storage_consent_change();

begin;

create table tcg.device_storage_consents (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id),
    owner_id uuid not null references tcg.owners(id),
    notice_version integer not null check (notice_version >= 1),
    choice text not null check (choice in ('GRANTED','REFUSED','WITHDRAWN')),
    source text not null check (source in ('SIGN_UP','SIGN_IN_PROMPT','PROFILE')),
    device_class text not null check (device_class in ('PHONE','TABLET','DESKTOP','UNKNOWN')),
    decided_at timestamptz not null default now()
);

-- "What did this person last choose?" and the per-person history.
create index device_storage_consents_user_idx
    on tcg.device_storage_consents(user_id, decided_at desc, id desc);

alter table tcg.device_storage_consents enable row level security;

create policy admin_access on tcg.device_storage_consents
    for all to postgres using (true) with check (true);

-- A person sees and records only their own choices, and only against an owner
-- account they may see (tcg.owners RLS).
create policy own_records_read on tcg.device_storage_consents
    for select to tcg_api
    using (user_id = tcg.current_user_id());
create policy own_records_insert on tcg.device_storage_consents
    for insert to tcg_api
    with check (user_id = tcg.current_user_id()
                and owner_id in (select id from tcg.owners));

revoke all on tcg.device_storage_consents from anon, authenticated;
grant select, insert on tcg.device_storage_consents to tcg_api;
revoke update, delete, truncate on tcg.device_storage_consents from tcg_api;

-- The time of a choice is the database's, never the browser's; a recorded
-- choice is never changed.
create function tcg.guard_device_storage_consent()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if tg_op = 'INSERT' then
        new.decided_at := pg_catalog.now();
        return new;
    end if;
    raise exception 'A recorded device storage choice cannot be changed'
        using errcode = '55000';
end;
$guard$;

create trigger device_storage_consent_guard
    before insert or update on tcg.device_storage_consents
    for each row execute function tcg.guard_device_storage_consent();

create function tcg.audit_device_storage_consent_change()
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
        'device_storage_consents',
        coalesce(new.id, old.id),
        case when tg_op = 'INSERT' then null else pg_catalog.to_jsonb(old) end,
        case when tg_op = 'DELETE' then null else pg_catalog.to_jsonb(new) end
    );
    return null;
end;
$audit$;

create trigger device_storage_consents_audit
    after insert or delete on tcg.device_storage_consents
    for each row execute function tcg.audit_device_storage_consent_change();

revoke all on function tcg.guard_device_storage_consent() from public, anon, authenticated, tcg_api;
revoke all on function tcg.audit_device_storage_consent_change() from public, anon, authenticated, tcg_api;

commit;
