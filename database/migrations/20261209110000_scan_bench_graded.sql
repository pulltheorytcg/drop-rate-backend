-- Scan bench: which queued scans are graded slabs (11 Dec 2026).
--
-- The bench page cuts name and number close-ups from the card it finds in a photo. A graded slab's label and case are
-- not the card's printed layout, so the page shows no close-ups for one. Whether a scan is a slab is the scan's own
-- reading (tcg.recognition_runs.ai_observation object_type GRADED_CARD), which row-level security hides from the
-- founder's connection for the listed test-account owners; this is the matching narrow read, like the other
-- scan_bench_* functions (20261209040000): platform admins only, the same owner scope, at most 50 named scans, only
-- the run ids that are slabs (nothing else about the scan), and one audit event per call.
--
-- Rollback: drop function tcg.scan_bench_graded(uuid[], uuid[]);

begin;

create function tcg.scan_bench_graded(p_run_ids uuid[], p_owner_ids uuid[])
returns table (run_id uuid)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    perform tcg.scan_bench_check(p_owner_ids);
    if coalesce(cardinality(p_run_ids), 0) > 50 then
        raise exception 'Name at most 50 scans' using errcode = '22023';
    end if;
    return query
    select r.id
    from tcg.recognition_runs r
    join tcg.recognition_scan_photos p on p.run_id = r.id and p.deleted_at is null
    join tcg.owners o on o.id = p.owner_id
    where r.id = any(coalesce(p_run_ids, '{}'::uuid[]))
      and (o.owner_type = 'FOUNDER' or p.owner_id = any(coalesce(p_owner_ids, '{}'::uuid[])))
      and r.ai_observation->>'object_type' = 'GRADED_CARD';
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_GRADED_READ', p_owner_ids, v_count);
end
$$;

revoke all on function tcg.scan_bench_graded(uuid[], uuid[]) from public, anon, authenticated;
grant execute on function tcg.scan_bench_graded(uuid[], uuid[]) to tcg_api;

commit;
