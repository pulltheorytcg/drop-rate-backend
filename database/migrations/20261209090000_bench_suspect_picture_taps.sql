-- Scan bench: labels that may have been picture taps (11 Dec 2026, Fable's rule after #1534).
--
-- From #1534's deploy (2026-12-08 22:47:18 UTC) until #1535's (2026-12-11 11:25:03 UTC), tapping a card's picture in step A
-- chose the card, and a card with one version was labelled at once. The page did not record which control made a
-- label, so every PRINTING label picked from the scan's own candidates in that window may be a tap: 52 labels over
-- 50 scans, one founder. SEARCH, CANT_TELL, CARD-level labels and labels from before the window are safe.
--
-- * tcg.recognition_bench_label_suspect_reason(...) is the one rule (mirrored in app/benchmark_exclusions.py):
--   'SUSPECT_PICTURE_TAP' for those labels, null for every other. The labels are kept (nothing is changed or
--   deleted); they are never used as truth, and the scan bench's done and disputed counts leave them out.
-- * Fable's rule for them (11 Dec 2026): the founder rechecks each one blind, at the FRONT of their queue. A recheck
--   that agrees with the earlier label makes it trusted (two independent answers: tier A); one that differs is
--   disputed: the scan comes back once more and that third answer decides. tcg.recognition_bench_label_recheck_state
--   says AGREES or DIFFERS for a label that rechecks a suspect one (looking past Undo withdrawals), and
--   tcg.recognition_bench_label_trusted(id) is the one test every read uses: not suspect and not a differing recheck.
-- * tcg.scan_bench_queue: a scan whose current label (this founder's) is not trusted comes back, group
--   SUSPECT_TAP_RECHECK, first in the queue. The new label supersedes the old one.
--   The function is the current one (20261209060000) plus those two conditions and the group.
-- * picked_via: from now on every label records the control that made it (null on older rows). A label with
--   picked_via set is never suspect.
-- * The current-label view is recreated to carry picked_via (same rows as 20261209080000).
--
-- * tcg.scan_bench_recheck_rows (seller-recheck agreement) leaves them out as well.
--
-- Rollback (only while no label has picked_via or queue_reason SUSPECT_TAP_RECHECK): re-run the scan_bench_queue
-- definition from 20261209060000, scan_bench_recheck_rows from 20261209040000 and the view from 20261209080000; drop function
-- tcg.recognition_bench_label_trusted(uuid), tcg.recognition_bench_label_recheck_state(uuid) and
-- tcg.recognition_bench_label_suspect_reason(text, text, text, timestamptz); restore the queue_reason check
-- without 'SUSPECT_TAP_RECHECK'; alter table tcg.recognition_bench_labels drop column picked_via.

begin;

alter table tcg.recognition_bench_labels
    add column picked_via text check (picked_via is null or picked_via in (
        'ROW_BUTTON', 'TILE_BUTTON', 'COMPARE_BUTTON', 'SEARCH_RESULT', 'NOT_SURE_BUTTON', 'CANT_TELL_BUTTON',
        'NOT_IN_CATALOGUE_BUTTON'));

alter table tcg.recognition_bench_labels drop constraint recognition_bench_labels_queue_reason_check;
alter table tcg.recognition_bench_labels add constraint recognition_bench_labels_queue_reason_check
    check (queue_reason in ('UNLABELLED', 'RANK_BUG_8DEC', 'PRINTING_UNKNOWN', 'FOUNDER_ADDED',
                            'CARDSIGHT_ASSISTED', 'SELLER_RECHECK', 'OTHER', 'SUSPECT_TAP_RECHECK'));

create or replace view tcg.recognition_bench_label_current with (security_invoker = true) as
select l.*
from tcg.recognition_bench_labels l
where l.level <> 'WITHDRAWN'
  and not exists (select 1 from tcg.recognition_bench_labels later
                  where later.supersedes_label_id = l.id);

revoke all on tcg.recognition_bench_label_current from anon, authenticated;
grant select on tcg.recognition_bench_label_current to tcg_api;

create function tcg.recognition_bench_label_suspect_reason(p_level text, p_picked_from text, p_picked_via text,
                                                           p_labelled_at timestamptz)
returns text
language sql
immutable
set search_path to 'pg_catalog'
as $$
    select case
             when p_level = 'PRINTING' and p_picked_from = 'CANDIDATES' and p_picked_via is null
              and p_labelled_at >= timestamptz '2026-12-08 22:47:18+00'
              and p_labelled_at < timestamptz '2026-12-11 11:25:03+00'
               then 'SUSPECT_PICTURE_TAP'
           end
$$;

revoke all on function tcg.recognition_bench_label_suspect_reason(text, text, text, timestamptz) from public;
grant execute on function tcg.recognition_bench_label_suspect_reason(text, text, text, timestamptz) to tcg_api;

-- For a label that rechecks a suspect one: 'AGREES' (same answer: level, game, card number, and the printing when
-- both name one) or 'DIFFERS'. The answer it rechecks is the nearest earlier one in its chain that was not withdrawn
-- (an Undo during the recheck is looked past). Null for every other label.
create function tcg.recognition_bench_label_recheck_state(p_label_id uuid)
returns text
language sql
stable
set search_path to 'pg_catalog'
as $$
    with recursive walk(id, level, supersedes_label_id, depth) as (
        select e.id, e.level, e.supersedes_label_id, 1
        from tcg.recognition_bench_labels l
        join tcg.recognition_bench_labels e on e.id = l.supersedes_label_id
        where l.id = p_label_id
        union all
        -- a WITHDRAWN row: skip it and the label it withdrew
        select y.id, y.level, y.supersedes_label_id, w.depth + 1
        from walk w
        join tcg.recognition_bench_labels z on z.id = w.supersedes_label_id
        join tcg.recognition_bench_labels y on y.id = z.supersedes_label_id
        where w.level = 'WITHDRAWN' and w.depth < 20
    ), earlier as (
        select id from walk where level <> 'WITHDRAWN' order by depth limit 1
    )
    select case
             when tcg.recognition_bench_label_suspect_reason(s.level, s.picked_from, s.picked_via, s.labelled_at)
                  is null then null
             when l.level = s.level
              and lower(coalesce(l.game, '')) = lower(coalesce(s.game, ''))
              and upper(coalesce(l.card_number, '')) = upper(coalesce(s.card_number, ''))
              and (l.level <> 'PRINTING' or coalesce(l.provider_id, '') = coalesce(s.provider_id, ''))
               then 'AGREES'
             else 'DIFFERS'
           end
    from tcg.recognition_bench_labels l
    join earlier e on true
    join tcg.recognition_bench_labels s on s.id = e.id
    where l.id = p_label_id
$$;

-- The one test every read uses: a label counts (as truth, in counts and in the queue) unless it may be a picture tap
-- or is a recheck that differs from one (then a third answer decides).
create function tcg.recognition_bench_label_trusted(p_label_id uuid)
returns boolean
language sql
stable
set search_path to 'pg_catalog'
as $$
    select tcg.recognition_bench_label_suspect_reason(l.level, l.picked_from, l.picked_via, l.labelled_at) is null
       and tcg.recognition_bench_label_recheck_state(l.id) is distinct from 'DIFFERS'
    from tcg.recognition_bench_labels l
    where l.id = p_label_id
$$;

revoke all on function tcg.recognition_bench_label_recheck_state(uuid) from public;
revoke all on function tcg.recognition_bench_label_trusted(uuid) from public;
grant execute on function tcg.recognition_bench_label_recheck_state(uuid) to tcg_api;
grant execute on function tcg.recognition_bench_label_trusted(uuid) to tcg_api;

create or replace function tcg.scan_bench_queue(p_owner_ids uuid[], p_skip uuid[], p_limit integer)
returns table (run_id uuid, queue_reason text, remaining bigint, remaining_in_group bigint, group_counts jsonb)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    perform tcg.scan_bench_check(p_owner_ids);
    return query
    with scope as (
        select p.run_id, r.created_at
        from tcg.recognition_scan_photos p
        join tcg.recognition_runs r on r.id = p.run_id
        join tcg.owners o on o.id = p.owner_id
        where p.deleted_at is null
          -- 9 Dec 2026: a pane check's upload (tagged by the scanner) is never offered for labelling.
          and coalesce(r.provider_evidence->'capture_quality'->>'test_upload', 'false') <> 'true'
          and (o.owner_type = 'FOUNDER' or p.owner_id = any(coalesce(p_owner_ids, '{}'::uuid[])))
    ), recheck as (
        select s.run_id
        from scope s
        where s.created_at < timestamptz '2026-12-09 00:00+00'
          and not (s.created_at >= timestamptz '2026-12-08 13:00+00' and s.created_at < timestamptz '2026-12-08 13:20+00')
          and not exists (select 1 from tcg.recognition_bench_suspects b where b.run_id = s.run_id)
          and not exists (select 1 from tcg.recognition_feedback f where f.run_id = s.run_id and f.assist_provider is not null)
          and (select f.outcome from tcg.recognition_feedback f where f.run_id = s.run_id
                order by f.created_at desc, f.id desc limit 1)
              in ('CONFIRMED_TOP', 'CORRECTED_TO_CANDIDATE', 'CORRECTED_BY_SEARCH')
        order by md5(s.run_id::text)
        limit 20
    ), mine as (
        select s.run_id, s.created_at
        from scope s
        where not exists (select 1 from tcg.recognition_bench_label_current l
                          where l.run_id = s.run_id and l.labelled_by = tcg.current_user_id()
                            -- 11 Dec 2026: a label that may have been a picture tap does not take the scan out
                            and tcg.recognition_bench_label_trusted(l.id))
          and s.run_id <> all(coalesce(p_skip, '{}'::uuid[]))
    ), grouped as (
        select m.run_id, m.created_at,
               case
                 -- 11 Dec 2026: this founder's own label may have been a picture tap: a blind recheck
                 when exists (select 1 from tcg.recognition_bench_label_current l
                              where l.run_id = m.run_id and l.labelled_by = tcg.current_user_id()
                                and not tcg.recognition_bench_label_trusted(l.id))
                   then 'SUSPECT_TAP_RECHECK'
                 when not exists (select 1 from tcg.recognition_feedback f where f.run_id = m.run_id)
                   then 'UNLABELLED'
                 when m.created_at >= timestamptz '2026-12-08 13:00+00'
                  and m.created_at < timestamptz '2026-12-08 13:20+00'
                   then 'RANK_BUG_8DEC'
                 when exists (select 1 from tcg.recognition_bench_suspects b where b.run_id = m.run_id)
                   then 'PRINTING_UNKNOWN'
                 when exists (select 1 from tcg.recognition_bench_queue_extra x where x.run_id = m.run_id)
                   then 'FOUNDER_ADDED'
                 when exists (select 1 from tcg.recognition_feedback f
                              where f.run_id = m.run_id and f.assist_provider is not null)
                   then 'CARDSIGHT_ASSISTED'
                 when exists (select 1 from recheck c where c.run_id = m.run_id)
                   then 'SELLER_RECHECK'
               end as reason
        from mine m
    )
    select g.run_id, g.reason, count(*) over (), count(*) over (partition by g.reason),
           (select jsonb_object_agg(x.reason, x.n)
              from (select g2.reason, count(*) as n from grouped g2 where g2.reason is not null
                    group by g2.reason) x)
    from grouped g
    where g.reason is not null
    order by array_position(array['SUSPECT_TAP_RECHECK','UNLABELLED','RANK_BUG_8DEC','PRINTING_UNKNOWN',
                                  'FOUNDER_ADDED','CARDSIGHT_ASSISTED','SELLER_RECHECK'], g.reason),
             g.created_at, g.run_id
    limit least(greatest(coalesce(p_limit, 1), 1), 50);
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_QUEUE_READ', p_owner_ids, v_count);
end
$$;

-- The seller-recheck comparison leaves those labels out too: tcg.scan_bench_recheck_rows is the current one
-- (20261209040000) plus that condition.
create or replace function tcg.scan_bench_recheck_rows(p_owner_ids uuid[])
returns table (run_id uuid, level text, labelled_by uuid, label_number text, label_catalogue_id uuid,
               seller_number text, seller_catalogue_id uuid)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    perform tcg.scan_bench_check(p_owner_ids);
    return query
    with scope as (
        select p.run_id, r.created_at
        from tcg.recognition_scan_photos p
        join tcg.recognition_runs r on r.id = p.run_id
        join tcg.owners o on o.id = p.owner_id
        where p.deleted_at is null
          and (o.owner_type = 'FOUNDER' or p.owner_id = any(coalesce(p_owner_ids, '{}'::uuid[])))
    ), recheck as (
        select s.run_id
        from scope s
        where s.created_at < timestamptz '2026-12-09 00:00+00'
          and not (s.created_at >= timestamptz '2026-12-08 13:00+00' and s.created_at < timestamptz '2026-12-08 13:20+00')
          and not exists (select 1 from tcg.recognition_bench_suspects b where b.run_id = s.run_id)
          and not exists (select 1 from tcg.recognition_feedback f where f.run_id = s.run_id and f.assist_provider is not null)
          and (select f.outcome from tcg.recognition_feedback f where f.run_id = s.run_id
                order by f.created_at desc, f.id desc limit 1)
              in ('CONFIRMED_TOP', 'CORRECTED_TO_CANDIDATE', 'CORRECTED_BY_SEARCH')
        order by md5(s.run_id::text)
        limit 20
    ), seller as (
        select distinct on (f.run_id) f.run_id, f.selected_catalogue_id
        from tcg.recognition_feedback f
        where f.run_id in (select rc.run_id from recheck rc)
        order by f.run_id, f.created_at desc, f.id desc
    )
    select l.run_id, l.level::text, l.labelled_by, upper(coalesce(l.card_number::text, '')),
           coalesce(l.catalogue_id, c.catalogue_id),
           upper(coalesce(cp.card_number::text, '')), s.selected_catalogue_id
    from tcg.recognition_bench_label_current l
    join recheck rc on rc.run_id = l.run_id
    join seller s on s.run_id = l.run_id
    left join tcg.recognition_candidates c on c.id = l.candidate_id
    left join tcg.catalogue_products cp on cp.id = s.selected_catalogue_id
    -- 11 Dec 2026: a label that may have been a picture tap (or a recheck that differs from one) is not compared
    where tcg.recognition_bench_label_trusted(l.id);
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_RECHECK_READ', p_owner_ids, v_count);
end
$$;

commit;
