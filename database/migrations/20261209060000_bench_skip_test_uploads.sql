-- Pane checks are not phone photos (9 Dec 2026, follows #1536).
--
-- The scanner tags a pane check's upload (a stock or shop picture sent through the scanner to test it) with
-- provider_evidence.capture_quality.test_upload = true. The two benchmark reads that feed the scan bench and its
-- labelling queue now leave tagged runs out, so new pane checks never need adding to
-- backend/app/data/pane_test_uploads.json (the reviewed list stays for the runs from before the tag).
--
-- Both functions are replaced with the same signature, return columns, owner, grants and comments; each body is
-- the current one (20261207030000, 20261209040000) with one added condition on the tag. Nothing else changes.
--
-- Rollback: re-run the two function definitions from 20261207030000_benchmark_kept_answers.sql and
-- 20261209040000_scan_bench_admin_reads.sql with "create or replace".

create or replace function tcg.benchmark_kept_answers(p_owner_ids uuid[])
returns table (
    run_id uuid,
    outcome text,
    label_provenance text,
    selected_catalogue_id uuid,
    truth_number text,
    truth_name text,
    truth_game text,
    truth_language text,
    truth_system text,
    read_language text,
    truth_provider_ids text[],
    truth_image_urls text[]
)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may read benchmark answers' using errcode = '42501';
    end if;
    if p_owner_ids is null or cardinality(p_owner_ids) = 0 or cardinality(p_owner_ids) > 10 then
        raise exception 'Name between 1 and 10 owners' using errcode = '22023';
    end if;

    return query
    select r.id, lab.outcome, lab.label_provenance, lab.selected_catalogue_id,
           cp.card_number, cp.name, cp.game, cp.language, pr.system_code,
           r.ai_observation->>'language',
           coalesce((select array_agg(distinct m.provider_id)
                     from tcg.provider_catalogue_mappings m
                     where m.catalogue_id = cp.id and m.provider_id is not null), '{}'::text[]),
           coalesce((select array_agg(distinct coalesce(nullif(c.candidate_snapshot->>'reference_image_url', ''),
                                                        nullif(c.candidate_snapshot->>'image_url', '')))
                     from tcg.recognition_candidates c
                     where c.run_id = r.id and c.catalogue_id = lab.selected_catalogue_id), '{}'::text[])
    from tcg.recognition_runs r
    join lateral (
        select f.outcome, f.selected_catalogue_id, f.label_provenance
        from tcg.recognition_feedback f
        where f.run_id = r.id
        order by f.created_at desc, f.id desc
        limit 1
    ) lab on true
    join tcg.catalogue_products cp on cp.id = lab.selected_catalogue_id
    left join tcg.catalogue_product_profiles pr on pr.catalogue_id = cp.id
    where r.owner_id = any(p_owner_ids)
      -- 9 Dec 2026: a pane check's upload (tagged by the scanner) is never a benchmark answer.
      and coalesce(r.provider_evidence->'capture_quality'->>'test_upload', 'false') <> 'true'
      and exists (select 1 from tcg.recognition_scan_photos k
                  where k.run_id = r.id and k.owner_id = r.owner_id and k.deleted_at is null);

    get diagnostics v_count = row_count;
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values (coalesce(nullif(current_setting('tcg.user_id', true), ''), session_user::text),
            nullif(current_setting('tcg.request_id', true), ''),
            'BENCHMARK_KEPT_ANSWERS_READ', 'recognition_feedback',
            coalesce(tcg.current_user_id(), p_owner_ids[1]),
            null,
            jsonb_build_object('owner_ids', to_jsonb(p_owner_ids), 'rows', v_count));
end
$$;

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
                          where l.run_id = s.run_id and l.labelled_by = tcg.current_user_id())
          and s.run_id <> all(coalesce(p_skip, '{}'::uuid[]))
    ), grouped as (
        select m.run_id, m.created_at,
               case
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
    order by array_position(array['UNLABELLED','RANK_BUG_8DEC','PRINTING_UNKNOWN','FOUNDER_ADDED',
                                  'CARDSIGHT_ASSISTED','SELLER_RECHECK'], g.reason),
             g.created_at, g.run_id
    limit least(greatest(coalesce(p_limit, 1), 1), 50);
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_QUEUE_READ', p_owner_ids, v_count);
end
$$;
