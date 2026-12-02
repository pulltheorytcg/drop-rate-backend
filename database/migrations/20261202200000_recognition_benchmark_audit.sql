-- Founder-only vision benchmark (2 Dec 2026): one audit row per run.
--
-- The benchmark route only measures: it reads confirmed past scans and their
-- stored photos, calls the vision provider and returns the scores. It writes
-- nothing to recognition, media or settings tables, so no table trigger
-- records it. tcg_api has no direct INSERT on tcg.audit_events, so this
-- additive, platform-admin-only function records the run (profile, photo
-- count, totals). The route refuses to call the provider until it exists.
-- Rollback: drop function tcg.record_recognition_benchmark_audit(text, uuid, text, jsonb);

begin;

create or replace function tcg.record_recognition_benchmark_audit(
    p_request_id text,
    p_benchmark_id uuid,
    p_action text,
    p_new_values jsonb
)
returns bigint
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_user_id uuid := tcg.current_user_id();
    v_id bigint;
begin
    if v_user_id is null then
        raise exception 'Authenticated user required' using errcode = '42501';
    end if;

    if not tcg.is_platform_admin() then
        raise exception 'Platform administrator access required' using errcode = '42501';
    end if;

    if p_benchmark_id is null then
        raise exception 'Benchmark id required' using errcode = '22023';
    end if;

    if p_action not in ('RECOGNITION_BENCHMARK_STARTED', 'RECOGNITION_BENCHMARK_FINISHED') then
        raise exception 'Unknown benchmark audit action' using errcode = '22023';
    end if;

    if p_new_values is null or jsonb_typeof(p_new_values) <> 'object'
            or octet_length(p_new_values::text) > 20000 then
        raise exception 'Benchmark audit values must be a small JSON object' using errcode = '22023';
    end if;

    insert into tcg.audit_events(
        actor,
        request_id,
        action,
        entity_type,
        entity_id,
        old_values,
        new_values
    ) values (
        v_user_id::text,
        nullif(p_request_id, ''),
        p_action,
        'RECOGNITION_BENCHMARK',
        p_benchmark_id,
        null,
        p_new_values
    )
    returning id into v_id;
    return v_id;
end;
$function$;

revoke all on function tcg.record_recognition_benchmark_audit(text, uuid, text, jsonb) from public;
grant execute on function tcg.record_recognition_benchmark_audit(text, uuid, text, jsonb) to tcg_api;

commit;
