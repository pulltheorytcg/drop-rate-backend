-- Founder review of on-read printing labels (Fable approved, 8 Dec 2026).
--
-- Printing labels (base / parallel / reprint / promo / "same art, different release") are worked
-- out on read in app/printing_labels.py and never stored. Before they are stored or shown to
-- sellers, founders review about 50 sample groups on the scan bench page and the error rate is
-- reported. This table keeps those review verdicts only: which group, its class, the labels that
-- were shown, the verdict, who and when.
--
-- Append-only: the app role may INSERT and SELECT, never UPDATE or DELETE. reviewed_by and
-- reviewed_at are set by the database. Founders only (tcg.is_platform_admin()). Audited.
--
-- Additive only. Rollback (if never used): drop table tcg.printing_label_reviews;
-- drop function tcg.guard_printing_label_review(); drop function tcg.audit_printing_label_review();

begin;

create table tcg.printing_label_reviews (
    id uuid primary key default gen_random_uuid(),
    provider text not null check (length(provider) between 1 and 120),
    system_code text not null check (length(system_code) between 1 and 80),
    language text not null check (length(language) between 1 and 40),
    number_key text not null check (length(number_key) between 1 and 80),
    sample_class text not null check (sample_class in ('TEXT', 'PICTURE', 'SAME_ART', 'UNCLEAR')),
    labels_shown jsonb not null check (jsonb_typeof(labels_shown) = 'object'),
    verdict text not null check (verdict in ('RIGHT', 'WRONG', 'CANT_TELL')),
    note text check (note is null or length(note) <= 500),
    reviewed_by uuid not null,
    reviewed_at timestamptz not null default now()
);

create index printing_label_reviews_group_idx
    on tcg.printing_label_reviews(provider, system_code, language, number_key, reviewed_by);

alter table tcg.printing_label_reviews enable row level security;
create policy admin_access on tcg.printing_label_reviews
    for all to postgres using (true) with check (true);
create policy founders_read on tcg.printing_label_reviews
    for select to tcg_api using (tcg.is_platform_admin());
create policy founders_insert on tcg.printing_label_reviews
    for insert to tcg_api with check (tcg.is_platform_admin());

revoke all on tcg.printing_label_reviews from anon, authenticated;
grant select, insert on tcg.printing_label_reviews to tcg_api;
revoke update, delete, truncate on tcg.printing_label_reviews from tcg_api;

create function tcg.guard_printing_label_review()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if tg_op <> 'INSERT' then
        raise exception 'Printing label reviews cannot be changed or removed' using errcode = '55000';
    end if;
    if not tcg.is_platform_admin() then
        raise exception 'Platform admin required' using errcode = '42501';
    end if;
    new.reviewed_by := tcg.current_user_id();
    new.reviewed_at := pg_catalog.now();
    if new.reviewed_by is null then
        raise exception 'A review needs a signed-in founder' using errcode = '42501';
    end if;
    return new;
end;
$guard$;

create trigger printing_label_review_guard
    before insert or update or delete on tcg.printing_label_reviews
    for each row execute function tcg.guard_printing_label_review();

create function tcg.audit_printing_label_review()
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
        'printing_label_reviews',
        new.id,
        null,
        pg_catalog.to_jsonb(new)
    );
    return null;
end;
$audit$;

create trigger printing_label_reviews_audit
    after insert on tcg.printing_label_reviews
    for each row execute function tcg.audit_printing_label_review();

revoke all on function tcg.guard_printing_label_review() from public, anon, authenticated;
revoke all on function tcg.audit_printing_label_review() from public, anon, authenticated, tcg_api;

commit;
