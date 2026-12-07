-- Recall replay: the seller's answer for each kept scan photo of named owners (7 Dec 2026).
--
-- The replay (tools/picture_benchmark_readonly/recall_replay.py) reads kept photos through
-- tcg.benchmark_kept_photos, but read each run's answer with ordinary queries. Row-level security
-- let the founder's connection see only the founder's own runs, so 4 of 106 answered scans were
-- measured. This function is the matching narrow read for the answers, and nothing else:
--   * platform admins only; fixed search_path; read-only (the one insert is the audit event);
--   * the caller names the owners (an explicit list of 1 to 10, never "all owners"), the same
--     owners the photo function is called with;
--   * it returns the latest answer per run and what identifies the chosen card (number, name,
--     game, language, mapped library printings, the picture the scan showed for it), plus the
--     language the scan read; the label policy (which answers may measure) is applied by the
--     caller in app.recognition_label_policy, the one place that decides it;
--   * no photo, link or personal field is returned;
--   * every call writes one audit event with the caller, the owners named and the rows returned.
--
-- Rollback: drop function tcg.benchmark_kept_answers(uuid[]);

create function tcg.benchmark_kept_answers(p_owner_ids uuid[])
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

revoke all on function tcg.benchmark_kept_answers(uuid[]) from public;
grant execute on function tcg.benchmark_kept_answers(uuid[]) to tcg_api;

comment on function tcg.benchmark_kept_answers(uuid[]) is
  'Recall replay (7 Dec 2026): the latest answer per kept scan of the named owners, platform admins only, read-only, one audit event per call; the label policy is applied by the caller.';
