-- Free-path benchmark: read kept scan photos of named owners (4 Dec 2026).
--
-- Row-level security lets a signed-in user read only scan runs of the owners
-- they belong to, so the founder's benchmark saw 10 of the 119 kept photos; the
-- other 109 belong to the owner's own test account ("Drop Rate - TEST
-- ACCOUNT"). The owner agreed to use those for measurement.
--
-- This function is the one narrow read for that, and nothing else:
--   * platform admins only; fixed search_path; read-only on the photo and run
--     tables (no update, no delete);
--   * the caller names the owners (an explicit list, never "all owners"); the
--     API route only accepts the caller's own owners and the ids in the
--     TCG_BENCHMARK_PHOTO_OWNER_IDS setting, so a customer's photos are never
--     read this way by default;
--   * it returns the photo's storage key for the server to read the bytes
--     itself: no link or URL to a photo is made or returned;
--   * every call writes one audit event with the caller, the owners named and
--     the number of rows returned.
--
-- Rollback: drop function tcg.benchmark_kept_photos(uuid[]);

create function tcg.benchmark_kept_photos(p_owner_ids uuid[])
returns table (
    run_id uuid,
    owner_id uuid,
    object_key text,
    sha256 text,
    size_bytes integer,
    kept_at timestamptz,
    ai_game text,
    ai_number text,
    ai_number_confidence numeric,
    source_fingerprints jsonb,
    label_outcome text,
    label_provenance text,
    label_number text,
    label_system text
)
language plpgsql
volatile
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may read benchmark photos' using errcode = '42501';
    end if;
    if p_owner_ids is null or cardinality(p_owner_ids) = 0 or cardinality(p_owner_ids) > 10 then
        raise exception 'Name between 1 and 10 owners' using errcode = '22023';
    end if;

    return query
    select k.run_id, k.owner_id, k.object_key, k.sha256, k.size_bytes, k.created_at,
           r.ai_observation->>'game',
           r.ai_observation->>'card_number',
           case when (r.ai_observation->>'card_number_confidence') ~ '^[0-9.]+$'
                then (r.ai_observation->>'card_number_confidence')::numeric end,
           r.source_fingerprints,
           lab.outcome, lab.label_provenance, cp.card_number, pr.system_code
    from tcg.recognition_scan_photos k
    join tcg.recognition_runs r
      on r.id = k.run_id and r.owner_id = k.owner_id and r.source_image_sha256 = k.sha256
    left join lateral (
        select f.outcome, f.selected_catalogue_id, f.label_provenance
        from tcg.recognition_feedback f
        where f.run_id = r.id
        order by f.created_at desc, f.id desc
        limit 1
    ) lab on true
    left join tcg.catalogue_products cp on cp.id = lab.selected_catalogue_id
    left join tcg.catalogue_product_profiles pr on pr.catalogue_id = cp.id
    where k.deleted_at is null
      and k.owner_id = any(p_owner_ids)
    order by k.created_at desc, k.run_id;

    get diagnostics v_count = row_count;
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values (coalesce(nullif(current_setting('tcg.user_id', true), ''), session_user::text),
            nullif(current_setting('tcg.request_id', true), ''),
            'BENCHMARK_KEPT_PHOTOS_READ', 'recognition_scan_photos',
            coalesce(tcg.current_user_id(), p_owner_ids[1]),
            null,
            jsonb_build_object('owner_ids', to_jsonb(p_owner_ids), 'rows', v_count));
end
$$;

revoke all on function tcg.benchmark_kept_photos(uuid[]) from public;
grant execute on function tcg.benchmark_kept_photos(uuid[]) to tcg_api;

comment on function tcg.benchmark_kept_photos(uuid[]) is
  'Free-path benchmark (4 Dec 2026): kept scan photo rows of the named owners, platform admins only, read-only, one audit event per call; no photo link leaves the server.';
