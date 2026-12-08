-- Scan bench truth labels (Plan 25 Section D2, 8 Dec 2026).
--
-- A founder looks at one kept scan photo and taps what the card truly is: the
-- exact printing, the right card when the printing cannot be told, "not in our
-- catalogue", or "can't tell". Each tap is one row here, with who and when.
-- This is separate from seller feedback (tcg.recognition_feedback is never
-- read for the answer shown, written or changed by the bench).
--
-- * Append-only: the app role may INSERT and SELECT, never UPDATE or DELETE.
--   Changing a label is a new row naming the one it supersedes (same scan,
--   same founder, not already superseded). labelled_by and labelled_at are set
--   by the database, never by the client.
-- * Founders only (tcg.is_platform_admin()) through RLS and the guard.
-- * Card level and printing level: level PRINTING names the exact printing;
--   level CARD names the card (game, number, name) only.
-- * Every insert is copied to tcg.audit_events.
-- * tcg.recognition_bench_queue_extra lets a founder add named scans to the
--   queue; also append-only.
-- * tcg.recognition_bench_suspects holds the scans of the 5 physical cards
--   whose printing is unknown (seeded below from the kept photos that exist;
--   read-only for the app).
--
-- Additive only. Rollback (if never used): drop view tcg.recognition_bench_label_current;
-- drop table tcg.recognition_bench_labels; drop table tcg.recognition_bench_queue_extra;
-- drop function tcg.guard_recognition_bench_label(); drop function tcg.audit_recognition_bench_label();
-- drop function tcg.guard_recognition_bench_queue_extra(); drop table tcg.recognition_bench_suspects;

begin;

create table tcg.recognition_bench_labels (
    id uuid primary key default gen_random_uuid(),
    run_id uuid not null references tcg.recognition_scan_photos(run_id),
    level text not null check (level in ('PRINTING', 'CARD', 'NOT_IN_CATALOGUE', 'CANT_TELL')),
    candidate_id uuid references tcg.recognition_candidates(id),
    catalogue_id uuid references tcg.catalogue_products(id),
    provider text check (provider is null or length(provider) between 1 and 120),
    provider_id text check (provider_id is null or length(provider_id) between 1 and 200),
    game text check (game is null or length(game) <= 80),
    card_number text check (card_number is null or length(card_number) <= 60),
    card_name text check (card_name is null or length(card_name) <= 200),
    picked_from text check (picked_from in ('CANDIDATES', 'SEARCH')),
    queue_reason text not null
        check (queue_reason in ('UNLABELLED', 'RANK_BUG_8DEC', 'PRINTING_UNKNOWN', 'FOUNDER_ADDED',
                                'CARDSIGHT_ASSISTED', 'SELLER_RECHECK', 'OTHER')),
    seconds_on_screen real check (seconds_on_screen is null or seconds_on_screen between 0 and 3600),
    labelled_by uuid not null,
    labelled_at timestamptz not null default now(),
    supersedes_label_id uuid references tcg.recognition_bench_labels(id),
    check ((level in ('PRINTING', 'CARD')) = (picked_from is not null)),
    check (level not in ('PRINTING', 'CARD')
           or (candidate_id is not null or catalogue_id is not null)),
    check (level in ('PRINTING', 'CARD')
           or (candidate_id is null and catalogue_id is null and provider is null and provider_id is null
               and card_number is null and card_name is null))
);

create unique index recognition_bench_labels_superseded_once
    on tcg.recognition_bench_labels(supersedes_label_id) where supersedes_label_id is not null;
create index recognition_bench_labels_run_idx
    on tcg.recognition_bench_labels(run_id, labelled_by, labelled_at desc);

alter table tcg.recognition_bench_labels enable row level security;
create policy admin_access on tcg.recognition_bench_labels
    for all to postgres using (true) with check (true);
create policy founders_read on tcg.recognition_bench_labels
    for select to tcg_api using (tcg.is_platform_admin());
create policy founders_insert on tcg.recognition_bench_labels
    for insert to tcg_api with check (tcg.is_platform_admin());

revoke all on tcg.recognition_bench_labels from anon, authenticated;
grant select, insert on tcg.recognition_bench_labels to tcg_api;
revoke update, delete, truncate on tcg.recognition_bench_labels from tcg_api;

create function tcg.guard_recognition_bench_label()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
declare
    v_old tcg.recognition_bench_labels%rowtype;
begin
    if tg_op <> 'INSERT' then
        raise exception 'Scan bench labels cannot be changed or removed' using errcode = '55000';
    end if;
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    new.labelled_by := tcg.current_user_id();
    new.labelled_at := pg_catalog.now();
    if new.labelled_by is null then
        raise exception 'A label needs a signed-in founder' using errcode = '42501';
    end if;
    if not exists (select 1 from tcg.recognition_scan_photos p
                   where p.run_id = new.run_id and p.deleted_at is null) then
        raise exception 'Only a kept scan photo can be labelled' using errcode = '55000';
    end if;
    if new.candidate_id is not null and not exists (
        select 1 from tcg.recognition_candidates c where c.id = new.candidate_id and c.run_id = new.run_id) then
        raise exception 'The candidate must belong to this scan' using errcode = '23514';
    end if;
    if new.supersedes_label_id is not null then
        select * into v_old from tcg.recognition_bench_labels where id = new.supersedes_label_id;
        if not found or v_old.run_id <> new.run_id or v_old.labelled_by <> new.labelled_by then
            raise exception 'A label can only replace the same founder''s label of the same scan'
                using errcode = '23514';
        end if;
    end if;
    return new;
end;
$guard$;

create trigger recognition_bench_label_guard
    before insert or update or delete on tcg.recognition_bench_labels
    for each row execute function tcg.guard_recognition_bench_label();

create function tcg.audit_recognition_bench_label()
returns trigger
language plpgsql
security definer
set search_path = ''
as $audit$
begin
    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(nullif(pg_catalog.current_setting('tcg.user_id', true), ''), session_user::text),
        nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
        tg_op,
        'recognition_bench_labels',
        new.id,
        null,
        pg_catalog.to_jsonb(new)
    );
    return null;
end;
$audit$;

create trigger recognition_bench_labels_audit
    after insert on tcg.recognition_bench_labels
    for each row execute function tcg.audit_recognition_bench_label();

-- Each founder's current label per scan: their latest one that no later label replaces.
create view tcg.recognition_bench_label_current with (security_invoker = true) as
select l.*
from tcg.recognition_bench_labels l
where not exists (select 1 from tcg.recognition_bench_labels later
                  where later.supersedes_label_id = l.id);

revoke all on tcg.recognition_bench_label_current from anon, authenticated;
grant select on tcg.recognition_bench_label_current to tcg_api;

create table tcg.recognition_bench_queue_extra (
    run_id uuid primary key references tcg.recognition_scan_photos(run_id),
    added_by uuid not null,
    added_at timestamptz not null default now(),
    note text check (note is null or length(note) <= 200)
);

alter table tcg.recognition_bench_queue_extra enable row level security;
create policy admin_access on tcg.recognition_bench_queue_extra
    for all to postgres using (true) with check (true);
create policy founders_read on tcg.recognition_bench_queue_extra
    for select to tcg_api using (tcg.is_platform_admin());
create policy founders_insert on tcg.recognition_bench_queue_extra
    for insert to tcg_api with check (tcg.is_platform_admin());
revoke all on tcg.recognition_bench_queue_extra from anon, authenticated;
grant select, insert on tcg.recognition_bench_queue_extra to tcg_api;
revoke update, delete, truncate on tcg.recognition_bench_queue_extra from tcg_api;

create function tcg.guard_recognition_bench_queue_extra()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if tg_op <> 'INSERT' then
        raise exception 'The scan bench queue only grows' using errcode = '55000';
    end if;
    new.added_by := tcg.current_user_id();
    new.added_at := pg_catalog.now();
    if new.added_by is null or not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    return new;
end;
$guard$;

create trigger recognition_bench_queue_extra_guard
    before insert or update or delete on tcg.recognition_bench_queue_extra
    for each row execute function tcg.guard_recognition_bench_queue_extra();

-- The printing-unknown scans (8 Dec 2026): 20 kept scans of five physical cards
-- (BT18-043, BT18-004, OP10-046, OP10-111, 046/080) whose exact printing is
-- not known. Only ids that are kept photos here are inserted.
create table tcg.recognition_bench_suspects (
    run_id uuid primary key references tcg.recognition_scan_photos(run_id),
    reason text not null check (reason in ('PRINTING_UNKNOWN')),
    card_number text check (card_number is null or length(card_number) <= 60)
);
alter table tcg.recognition_bench_suspects enable row level security;
create policy admin_access on tcg.recognition_bench_suspects
    for all to postgres using (true) with check (true);
create policy founders_read on tcg.recognition_bench_suspects
    for select to tcg_api using (tcg.is_platform_admin());
revoke all on tcg.recognition_bench_suspects from anon, authenticated, tcg_api;
grant select on tcg.recognition_bench_suspects to tcg_api;

insert into tcg.recognition_bench_suspects(run_id, reason, card_number)
select p.run_id, 'PRINTING_UNKNOWN', s.card_number
from (values
    ('6e07bf83-42c6-4d3a-9997-0f884dcb98c3'::uuid, 'OP10-046'), ('101db7cb-b309-41b7-97c2-a527b5ddaca4'::uuid, 'OP10-046'),
    ('47ac3b49-304c-4885-82a6-8b3bdfc6bd4a'::uuid, 'BT18-043'), ('368888dc-aa72-41e5-84c4-39e26f1d0d5e'::uuid, 'BT18-004'),
    ('01ec67b3-c3df-48d6-99c1-7acf681f5c04'::uuid, '046/080'), ('7523f31b-b76c-4ed4-a235-b2ba40d76524'::uuid, 'BT18-043'),
    ('ecbb641d-33d2-406c-9207-667c650921da'::uuid, 'BT18-004'), ('a6fcb285-0873-464f-8745-2a8b1be82c7d'::uuid, 'OP10-111'),
    ('0f072b3c-3ee2-4504-91a6-f49f8fb3e93c'::uuid, 'OP10-046'), ('00bb4967-193e-4a49-a436-786c76fe867b'::uuid, 'BT18-043'),
    ('050b2e81-4ca8-4f29-8aec-ae6dc829ba17'::uuid, 'OP10-111'), ('9342fead-3a78-4951-ba59-dd46bd78b79c'::uuid, 'BT18-004'),
    ('47f83bb5-4b5e-4b7f-88b9-f880678bd3c0'::uuid, 'BT18-043'), ('090b4dcf-57db-489b-b445-4304774fa184'::uuid, 'OP10-046'),
    ('08ff2f9d-3480-4cea-aba8-aea668e0d31b'::uuid, 'OP10-111'), ('3da8f1b6-fc13-4612-b204-c4fea11d13f0'::uuid, 'BT18-043'),
    ('f7600b67-2fb5-477f-ba02-168d5b3dd29c'::uuid, 'BT18-004'), ('86af5cc5-d4c0-4df9-819a-66bc32614920'::uuid, '046/080'),
    ('e37da8fd-929b-4a01-9d9c-9c030b8ae008'::uuid, 'OP10-111'), ('f53bb7c2-2177-4381-b6be-9beb2557a12b'::uuid, 'OP10-046')
) as s(run_id, card_number)
join tcg.recognition_scan_photos p on p.run_id = s.run_id;

revoke all on function tcg.guard_recognition_bench_label() from public, anon, authenticated;
revoke all on function tcg.audit_recognition_bench_label() from public, anon, authenticated, tcg_api;
revoke all on function tcg.guard_recognition_bench_queue_extra() from public, anon, authenticated;

commit;
