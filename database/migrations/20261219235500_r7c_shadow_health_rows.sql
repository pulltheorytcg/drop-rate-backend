-- R7c shadow health, for founders (12 Dec 2026, R7c live part 4).
-- Renumbered 19 Dec 2026 from 20261212230000 (never applied): 18 later migrations were applied first, and an
-- out-of-order version is skipped by an ordinary push.
--
-- The R7c shadow (backend/app/r7c_shadow.py) keeps provider_evidence.r7c_shadow on founder and test accounts' scans.
-- The founders' health card compares it with the card the seller confirmed. The test accounts are other owners, and
-- row-level security shows a founder's own connection only their own owners' runs, so the card needs this narrow read
-- (the same reason as tcg.free_reader_health_counts):
--   * platform admins only; fixed search_path; read only (stable, no writes);
--   * only runs that carry r7c_shadow (the shadow runs for founder and test accounts only), from a given time, at
--     most 366 days back;
--   * per run: its id and time, the shadow's record, and its LATEST feedback (outcome, provenance, assist provider,
--     when) with the confirmed catalogue card's game, number and name. No owner, person, photo or price.
--
-- Rollback: drop function tcg.r7c_shadow_health_rows(timestamptz);

create or replace function tcg.r7c_shadow_health_rows(p_from timestamptz)
returns table (
    run_id uuid, created_at timestamptz, shadow jsonb,
    feedback_outcome text, label_provenance text, assist_provider text, feedback_at timestamptz,
    confirmed_game text, confirmed_number text, confirmed_name text
)
language plpgsql
stable
security definer
set search_path to 'pg_catalog'
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may read R7c shadow health' using errcode = '42501';
    end if;
    if p_from is null or p_from < now() - interval '366 days' then
        raise exception 'Name a start within the last 366 days' using errcode = '22023';
    end if;

    return query
    select r.id, r.created_at, r.provider_evidence->'r7c_shadow',
           f.outcome, f.label_provenance, f.assist_provider, f.created_at,
           p.game, p.card_number, p.name
    from tcg.recognition_runs r
    left join lateral (
        select fb.outcome, fb.label_provenance, fb.assist_provider, fb.created_at, fb.selected_catalogue_id
        from tcg.recognition_feedback fb
        where fb.run_id = r.id
        order by fb.created_at desc, fb.id desc
        limit 1
    ) f on true
    left join tcg.catalogue_products p on p.id = f.selected_catalogue_id
    where r.created_at >= p_from
      and r.provider_evidence ? 'r7c_shadow'
    order by r.created_at;
end
$function$;

revoke all on function tcg.r7c_shadow_health_rows(timestamptz) from public;
grant execute on function tcg.r7c_shadow_health_rows(timestamptz) to tcg_api;

comment on function tcg.r7c_shadow_health_rows(timestamptz) is
  'Founders (12 Dec 2026): each R7c-shadowed scan with its latest feedback and confirmed card, platform admins only, read-only.';
