-- Scan bench: each kept scan's stored candidates and the facts its truth rule needs (8 Dec 2026).
--
-- The scan bench (tools/picture_benchmark_readonly/scan_bench.py, Plan 25 section D2) read the stored paid
-- candidates and the latest feedback with ordinary queries. Row-level security let the founder's connection
-- see only the founder's own runs, so the paid baseline was measured on 1 scan of 125 and the CardSight and
-- 8 Dec rank-bug exclusions were not applied to the other founder's scans. This function is the matching
-- narrow read, the companion of tcg.benchmark_kept_answers, and nothing else:
--   * platform admins only; fixed search_path; read-only (the one insert is the audit event);
--   * the caller names the owners (an explicit list of 1 to 10, never "all owners"), the same owners the
--     photo and answer functions are called with; only runs with a kept, undeleted photo;
--   * per run: the latest feedback's time and whether a card-recognition service assisted it, the paid
--     reading time; per stored candidate: rank, kind, catalogue id, provider printing, rejected or not, and
--     the public card fields (number, name, language, picture link of the card, never of the photo);
--   * no photo, owner, account or personal field is returned;
--   * every call writes one audit event with the caller, the owners named and the rows returned.
--
-- Rollback: drop function tcg.benchmark_kept_scan_candidates(uuid[]);

create function tcg.benchmark_kept_scan_candidates(p_owner_ids uuid[])
returns table (
    run_id uuid,
    feedback_at timestamptz,
    assist_provider text,
    paid_ms numeric,
    rank integer,
    source_kind text,
    catalogue_id uuid,
    provider text,
    provider_id text,
    hard_rejected boolean,
    number text,
    name text,
    language text,
    image_url text
)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may read benchmark candidates' using errcode = '42501';
    end if;
    if p_owner_ids is null or cardinality(p_owner_ids) = 0 or cardinality(p_owner_ids) > 10 then
        raise exception 'Name between 1 and 10 owners' using errcode = '22023';
    end if;

    return query
    select r.id, lab.created_at, lab.assist_provider::text,
           (extract(epoch from (r.completed_at - r.started_at)) * 1000)::numeric,
           c.rank::integer, c.source_kind::text, c.catalogue_id, c.provider::text, c.provider_id::text,
           c.hard_rejected,
           coalesce(c.candidate_snapshot->>'card_number', c.candidate_snapshot->>'base_card_id'),
           c.candidate_snapshot->>'name',
           coalesce(c.candidate_snapshot->>'language', c.provider_language::text),
           coalesce(nullif(c.candidate_snapshot->>'reference_image_url', ''), nullif(c.candidate_snapshot->>'image_url', ''))
    from tcg.recognition_runs r
    left join lateral (
        select f.created_at, f.assist_provider
        from tcg.recognition_feedback f
        where f.run_id = r.id
        order by f.created_at desc, f.id desc
        limit 1
    ) lab on true
    left join tcg.recognition_candidates c on c.run_id = r.id
    where r.owner_id = any(p_owner_ids)
      and exists (select 1 from tcg.recognition_scan_photos k
                  where k.run_id = r.id and k.owner_id = r.owner_id and k.deleted_at is null)
    order by r.id, c.rank;

    get diagnostics v_count = row_count;
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values (coalesce(nullif(current_setting('tcg.user_id', true), ''), session_user::text),
            nullif(current_setting('tcg.request_id', true), ''),
            'BENCHMARK_KEPT_SCAN_CANDIDATES_READ', 'recognition_candidates',
            coalesce(tcg.current_user_id(), p_owner_ids[1]),
            null,
            jsonb_build_object('owner_ids', to_jsonb(p_owner_ids), 'rows', v_count));
end
$$;

revoke all on function tcg.benchmark_kept_scan_candidates(uuid[]) from public;
grant execute on function tcg.benchmark_kept_scan_candidates(uuid[]) to tcg_api;

comment on function tcg.benchmark_kept_scan_candidates(uuid[]) is
  'Scan bench (8 Dec 2026): stored candidates, latest feedback time and assist, and paid reading time per kept scan of the named owners; platform admins only, read-only, one audit event per call.';
