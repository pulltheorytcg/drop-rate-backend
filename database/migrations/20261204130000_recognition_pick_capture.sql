-- Scan answers recorded when the seller chooses (package 24-B, 3 Dec 2026).
--
-- Additive only. Two things:
--
-- 1. tcg.recognition_runs.intake_dismissed_at: the seller pressed Discard on a
--    scan they had already picked a card for but never added to their
--    collection. The pick (tcg.recognition_feedback) stays exactly as it was:
--    it is still what the card really was. The scan only stops being offered
--    as "waiting to be added". tcg_api already has UPDATE on
--    tcg.recognition_runs (RLS api_update: the seller's own runs only) and
--    every update is copied to tcg.audit_events by the existing
--    recognition_runs_audit trigger. No grant or policy change.
--
-- 2. tcg.recognition_test_set_runs: a fixed, named list of scan ids used to
--    compare scanner settings on the same photos every time (test set "v1").
--    Rows are never changed or deleted once frozen. Only a platform admin may
--    read or add rows, and only for scans they can already see (RLS on
--    tcg.recognition_runs still applies). It holds ids only: no photo, no
--    card, no label. Same grant pattern as tcg.recognition_scan_photos:
--    SELECT and INSERT for tcg_api, never UPDATE, DELETE or TRUNCATE.
--
-- Graded-slab scans need no schema change: their tcg.recognition_runs row
-- (status NEEDS_REVIEW, ai_observation.object_type GRADED_CARD) and their
-- feedback (CORRECTED_BY_SEARCH) already pass every table check.
--
-- Rollback (if never used): drop table tcg.recognition_test_set_runs;
-- alter table tcg.recognition_runs drop column intake_dismissed_at;

begin;

alter table tcg.recognition_runs
    add column if not exists intake_dismissed_at timestamptz;

comment on column tcg.recognition_runs.intake_dismissed_at is
    'When the seller discarded this picked-but-not-added scan from "waiting to be added". '
    'The pick in tcg.recognition_feedback is kept unchanged.';

create table tcg.recognition_test_set_runs (
    id uuid primary key default gen_random_uuid(),
    test_set text not null check (test_set ~ '^v[0-9]{1,3}$'),
    run_id uuid not null references tcg.recognition_runs(id),
    frozen_at timestamptz not null default now(),
    frozen_by_user_id uuid not null,
    unique (test_set, run_id)
);

create index recognition_test_set_runs_run_idx
    on tcg.recognition_test_set_runs(run_id);

comment on table tcg.recognition_test_set_runs is
    'Fixed lists of scan ids (test set v1, ...) for the founder scan benchmark. Ids only; never changed once frozen.';

alter table tcg.recognition_test_set_runs enable row level security;

create policy admin_access on tcg.recognition_test_set_runs
    for all to postgres using (true) with check (true);
create policy platform_admin_read on tcg.recognition_test_set_runs
    for select to tcg_api
    using (tcg.is_platform_admin());
-- A scan the admin cannot see through tcg.recognition_runs RLS cannot be added.
create policy platform_admin_insert on tcg.recognition_test_set_runs
    for insert to tcg_api
    with check (
        tcg.is_platform_admin()
        and frozen_by_user_id = tcg.current_user_id()
        and exists (select 1 from tcg.recognition_runs r where r.id = run_id)
    );

revoke all on tcg.recognition_test_set_runs from public, anon, authenticated;
grant select, insert on tcg.recognition_test_set_runs to tcg_api;
revoke update, delete, truncate on tcg.recognition_test_set_runs from tcg_api;

-- Frozen means frozen (same guard as recognition candidates and feedback), and
-- every insert is copied to tcg.audit_events like the other recognition tables.
create trigger recognition_test_set_runs_immutable
    before update or delete on tcg.recognition_test_set_runs
    for each row execute function tcg.prevent_recognition_candidate_mutation();
create trigger recognition_test_set_runs_audit
    after insert or update or delete on tcg.recognition_test_set_runs
    for each row execute function tcg.audit_recognition_change();

commit;
