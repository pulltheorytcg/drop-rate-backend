-- Scan bench: audited platform-admin reads across founder and listed test-account owners (9 Dec 2026).
--
-- The labelling page read the queue, the photo and the candidates with ordinary queries. Row-level
-- security let the founder's connection see only the founder's own scans, so the queue showed 13 of the
-- ~230 kept scans: the test seller account's 364 kept photos (206 never labelled) were invisible. This is
-- the same cause as the bench's paid-baseline fault, fixed there with tcg.benchmark_kept_scan_candidates.
-- These functions are the matching narrow reads, and nothing else:
--   * platform admins only; fixed search_path; read-only apart from the audit event (and the one queue
--     insert in scan_bench_queue_add);
--   * the scans of founder-type owners, plus the owners the app names (its existing founder/test allow-list,
--     the same owners the photo retention exemption uses: 0 to 20 ids, never "all owners");
--   * only runs with a kept, undeleted photo; no owner, account or personal field is returned, and the photo
--     comes back only as its private key, hash, size and type for the server to stream;
--   * candidates carry identity fields and the stock picture link only: never rank, score, signals,
--     rejection or evidence, and never CardSight or PSA rows;
--   * every call writes one audit event with the caller, the owners named and the rows returned.
--
-- Queue order (owner direction 9 Dec): every never-labelled scan first, then the suspect groups
-- (8 Dec rank-bug window, printing unknown, founder-added, CardSight-assisted), then the fixed 20-scan
-- seller recheck.
--
-- Rollback: drop function tcg.scan_bench_queue(uuid[], uuid[], integer);
-- drop function tcg.scan_bench_photo(uuid, uuid[]); drop function tcg.scan_bench_candidates(uuid, uuid[]);
-- drop function tcg.scan_bench_recheck_rows(uuid[]); drop function tcg.scan_bench_queue_add(uuid[], text, uuid[]);
-- drop function tcg.scan_bench_check(uuid[]); drop function tcg.scan_bench_audit(text, uuid[], integer);

begin;

-- Shared guard: platform admin, and a bounded owner list.
create function tcg.scan_bench_check(p_owner_ids uuid[])
returns void
language plpgsql
stable
security definer
set search_path to 'pg_catalog'
as $$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may read the scan bench' using errcode = '42501';
    end if;
    if coalesce(cardinality(p_owner_ids), 0) > 20 then
        raise exception 'Name at most 20 owners' using errcode = '22023';
    end if;
end
$$;

create function tcg.scan_bench_audit(p_action text, p_owner_ids uuid[], p_rows integer)
returns void
language sql
security definer
set search_path to 'pg_catalog'
as $$
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values (coalesce(nullif(current_setting('tcg.user_id', true), ''), session_user::text),
            nullif(current_setting('tcg.request_id', true), ''),
            p_action, 'recognition_scan_photos',
            coalesce(tcg.current_user_id(), '00000000-0000-0000-0000-000000000000'::uuid),
            null,
            jsonb_build_object('owner_ids', to_jsonb(coalesce(p_owner_ids, '{}'::uuid[])), 'rows', p_rows));
$$;

-- The next scans for the calling founder to label, with the remaining counts per group.
create function tcg.scan_bench_queue(p_owner_ids uuid[], p_skip uuid[], p_limit integer)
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

-- One kept photo's private key, hash, size and type, for the server to stream (never a link).
create function tcg.scan_bench_photo(p_run_id uuid, p_owner_ids uuid[])
returns table (object_key text, sha256 text, size_bytes integer, content_type text)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    perform tcg.scan_bench_check(p_owner_ids);
    return query
    select p.object_key::text, p.sha256::text, p.size_bytes::integer, p.content_type::text
    from tcg.recognition_scan_photos p
    join tcg.owners o on o.id = p.owner_id
    where p.run_id = p_run_id and p.deleted_at is null
      and (o.owner_type = 'FOUNDER' or p.owner_id = any(coalesce(p_owner_ids, '{}'::uuid[])));
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_PHOTO_READ', p_owner_ids, v_count);
end
$$;

-- One kept scan's candidates: identity fields and the stock picture link only.
create function tcg.scan_bench_candidates(p_run_id uuid, p_owner_ids uuid[])
returns table (candidate_id uuid, catalogue_id uuid, provider text, provider_id text, provider_language text,
               game text, name text, card_number text, set_code text, set_name text, rarity text, version text,
               finish text, language text, image_url text, label_provider text, label_system text,
               label_language text, label_provider_id text)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    perform tcg.scan_bench_check(p_owner_ids);
    return query
    select c.id, c.catalogue_id, c.provider::text, c.provider_id::text, c.provider_language::text,
           coalesce(nullif(c.candidate_snapshot->>'game', ''), c.system_code::text, cp.game::text),
           coalesce(nullif(c.candidate_snapshot->>'name', ''), cp.name::text),
           coalesce(nullif(c.candidate_snapshot->>'card_number', ''), nullif(c.candidate_snapshot->>'base_card_id', ''),
                    nullif(c.candidate_snapshot->>'provider_local_id', ''), cp.card_number::text),
           coalesce(nullif(c.candidate_snapshot->>'set_id', ''), nullif(c.candidate_snapshot->>'pack_id', ''),
                    nullif(split_part(coalesce(c.candidate_snapshot->>'card_number', cp.card_number::text, ''), '-', 1), '')),
           coalesce(nullif(c.candidate_snapshot->>'set_name', ''), cp.set_name::text),
           coalesce(nullif(c.candidate_snapshot->>'rarity', ''), cp.rarity::text),
           coalesce(nullif(c.candidate_snapshot->>'variant', ''), nullif(c.candidate_snapshot->>'art_treatment', ''),
                    nullif(c.candidate_snapshot->>'event_label', ''), cp.variant::text),
           coalesce(nullif(c.candidate_snapshot->>'finish', ''),
                    nullif(c.candidate_snapshot->'printing_attributes'->>'finish', '')),
           coalesce(nullif(c.candidate_snapshot->>'language', ''), c.provider_language::text, cp.language::text),
           coalesce(nullif(c.candidate_snapshot->>'reference_image_url', ''), nullif(c.candidate_snapshot->>'image_url', '')),
           case when c.provider_id is not null then c.provider::text else m.source_provider::text end,
           case when c.provider_id is not null then c.system_code::text else m.system_code::text end,
           case when c.provider_id is not null then c.provider_language::text else m.provider_language::text end,
           coalesce(c.provider_id::text, m.provider_id::text)
    from tcg.recognition_candidates c
    join tcg.recognition_scan_photos p on p.run_id = c.run_id and p.deleted_at is null
    join tcg.owners o on o.id = p.owner_id
    left join tcg.catalogue_products cp on cp.id = c.catalogue_id
    left join lateral (
        select pm.source_provider, pm.system_code, pm.provider_language, pm.provider_id
        from tcg.provider_catalogue_mappings pm
        where pm.catalogue_id = c.catalogue_id and pm.provider_entity_type = 'CARD_PRINTING'
          and pm.match_status = 'VERIFIED'
        order by pm.provider_id
        limit 1
    ) m on c.catalogue_id is not null
    where c.run_id = p_run_id
      and (o.owner_type = 'FOUNDER' or p.owner_id = any(coalesce(p_owner_ids, '{}'::uuid[])))
      and coalesce(c.provider::text, '') !~* 'cardsight|psa'
      and coalesce(c.source_kind::text, '') !~* 'cardsight|psa';
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_CANDIDATES_READ', p_owner_ids, v_count);
end
$$;

-- Founder report: the founders' blind labels on the 20 recheck scans against the seller's own answer.
create function tcg.scan_bench_recheck_rows(p_owner_ids uuid[])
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
    left join tcg.catalogue_products cp on cp.id = s.selected_catalogue_id;
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_RECHECK_READ', p_owner_ids, v_count);
end
$$;

-- Add named kept scans of the same owners to the queue; unknown, deleted or out-of-scope ids are ignored.
create function tcg.scan_bench_queue_add(p_run_ids uuid[], p_note text, p_owner_ids uuid[])
returns table (run_id uuid)
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
declare
    v_count integer;
begin
    perform tcg.scan_bench_check(p_owner_ids);
    if coalesce(cardinality(p_run_ids), 0) > 100 then
        raise exception 'Add at most 100 scans at once' using errcode = '22023';
    end if;
    return query
    with added as (
        insert into tcg.recognition_bench_queue_extra as x (run_id, added_by, note)
        select p.run_id, tcg.current_user_id(), left(p_note, 200)
        from tcg.recognition_scan_photos p
        join tcg.owners o on o.id = p.owner_id
        where p.run_id = any(coalesce(p_run_ids, '{}'::uuid[])) and p.deleted_at is null
          and (o.owner_type = 'FOUNDER' or p.owner_id = any(coalesce(p_owner_ids, '{}'::uuid[])))
        on conflict on constraint recognition_bench_queue_extra_pkey do nothing
        returning x.run_id as added_run
    )
    select a.added_run from added a;
    get diagnostics v_count = row_count;
    perform tcg.scan_bench_audit('SCAN_BENCH_QUEUE_ADD', p_owner_ids, v_count);
end
$$;

revoke all on function tcg.scan_bench_check(uuid[]) from public, anon, authenticated, tcg_api;
revoke all on function tcg.scan_bench_audit(text, uuid[], integer) from public, anon, authenticated, tcg_api;
revoke all on function tcg.scan_bench_queue(uuid[], uuid[], integer) from public, anon, authenticated;
revoke all on function tcg.scan_bench_photo(uuid, uuid[]) from public, anon, authenticated;
revoke all on function tcg.scan_bench_candidates(uuid, uuid[]) from public, anon, authenticated;
revoke all on function tcg.scan_bench_recheck_rows(uuid[]) from public, anon, authenticated;
revoke all on function tcg.scan_bench_queue_add(uuid[], text, uuid[]) from public, anon, authenticated;
grant execute on function tcg.scan_bench_queue(uuid[], uuid[], integer) to tcg_api;
grant execute on function tcg.scan_bench_photo(uuid, uuid[]) to tcg_api;
grant execute on function tcg.scan_bench_candidates(uuid, uuid[]) to tcg_api;
grant execute on function tcg.scan_bench_recheck_rows(uuid[]) to tcg_api;
grant execute on function tcg.scan_bench_queue_add(uuid[], text, uuid[]) to tcg_api;

commit;
