-- Free-reader health counts across every account, for founders (7 Dec 2026).
--
-- The founders' "Free reader health" card counted tcg.recognition_runs as the founder's own connection.
-- Row-level security (policy api_read) shows a member only the runs of owners they belong to, so after
-- Sunny's 33 scans on the test seller account the card said "Today: 0 scans". The reader-error alert
-- (free_reader_speed_check.py) had the same blind spot. This function is the narrow read both need:
--   * platform admins only; fixed search_path; read only (no writes at all, so it runs in a read-only
--     snapshot);
--   * it returns COUNTS ONLY for a time window (scans, free reader ran / answered / silent / errors,
--     taps, paid calls, silence causes, the newest scan time): no run, owner, card, photo or person.
--
-- Rollback: drop function tcg.free_reader_health_counts(timestamptz, timestamptz);

create or replace function tcg.free_reader_health_counts(p_from timestamptz, p_to timestamptz)
returns table (
    scans bigint, shadow_ran bigint, free_answered bigint, free_silent bigint, free_errors bigint,
    reader_errors bigint, free_agrees_with_paid bigint, free_right_by_tap bigint, free_wrong_by_tap bigint,
    tapped bigint, tapped_right bigint, tapped_wrong bigint, paid_called bigint, paid_fallback bigint,
    live_answered bigint, silence_causes jsonb, last_scan_at timestamptz
)
language plpgsql
stable
security definer
set search_path to 'pg_catalog'
as $function$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may read free-reader health' using errcode = '42501';
    end if;
    if p_from is null or p_to is null or p_to <= p_from or p_to - p_from > interval '31 days' then
        raise exception 'Name a window of at most 31 days' using errcode = '22023';
    end if;

    return query
    with runs as (
        select r.provider_evidence as e, r.created_at
        from tcg.recognition_runs r
        where r.created_at >= p_from and r.created_at < p_to
    )
    select
        count(*),
        count(*) filter (where e ? 'free_reader_shadow'),
        count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true'),
        count(*) filter (where e ? 'free_reader_shadow' and (e->'free_reader_shadow'->>'would_accept') is distinct from 'true'
                         and nullif(e->'free_reader_shadow'->>'error','') is null),
        count(*) filter (where nullif(e->'free_reader_shadow'->>'error','') is not null),
        count(*) filter (where e->'free_reader_shadow'->>'silence_cause' = 'READER_ERROR'),
        count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true'
                         and (e->'free_reader_shadow'->>'agrees_with_paid') = 'true'),
        count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true'
                         and (e->'free_reader_shadow'->>'agrees_with_paid') = 'true'
                         and e->'score_tap'->>'tap' = 'RIGHT'),
        count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true'
                         and (e->'free_reader_shadow'->>'agrees_with_paid') = 'true'
                         and e->'score_tap'->>'tap' = 'WRONG'),
        count(*) filter (where e ? 'score_tap'),
        count(*) filter (where e->'score_tap'->>'tap' = 'RIGHT'),
        count(*) filter (where e->'score_tap'->>'tap' = 'WRONG'),
        count(*) filter (where e ? 'vision_telemetry'),
        count(*) filter (where e ? 'vision_telemetry'
                         and (e->'free_reader_shadow'->>'would_accept') is distinct from 'true'),
        count(*) filter (where e ? 'free_reader_live'),
        coalesce((select jsonb_object_agg(c.cause, c.n) from (
            select s.e->'free_reader_shadow'->>'silence_cause' as cause, count(*) as n
            from runs s
            where s.e ? 'free_reader_shadow' and (s.e->'free_reader_shadow'->>'would_accept') is distinct from 'true'
              and nullif(s.e->'free_reader_shadow'->>'silence_cause','') is not null
            group by 1) c), '{}'::jsonb),
        max(created_at)
    from runs;
end
$function$;

revoke all on function tcg.free_reader_health_counts(timestamptz, timestamptz) from public;
grant execute on function tcg.free_reader_health_counts(timestamptz, timestamptz) to tcg_api;

comment on function tcg.free_reader_health_counts(timestamptz, timestamptz) is
  'Founders (7 Dec 2026): free-reader health counts for a window across every account, platform admins only, read-only, counts only.';
