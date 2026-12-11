-- PSA certificate look-up from a scan, an expiring cache and a founder shape probe (11 Dec 2026).
--
-- PSA's written terms (10 Dec 2026, wording kept in the PSA plan document, not here): ordinary hosting of
-- listing and slab information is fine, no model training on it, and caching for up to 60 days with no
-- permanent storage. So:
--   * the call log gains two purposes: SCAN (a seller's scan of a PSA slab triggered the look-up) and PROBE
--     (a founder's one-off look-up to learn the response's shape), and a response_shape column that holds
--     field NAMES and KINDS only (never a value), written only for a PROBE;
--   * tcg.grader_cert_cache keeps the fields shown to the seller for at most 60 days: every row has an expiry
--     no more than 60 days after it was fetched, tcg.purge_grader_cert_cache() deletes expired rows (run daily
--     by catalogue maintenance and logged as a job, so the scheduled-job alert covers it), and the rows are
--     reached only through the functions below. The certificate is held as the call log's HMAC, never the
--     number. Writing to the cache is behind its own switch (TCG_PSA_CACHE_ENABLED, default off) in the API.
-- Nothing here is read by the scanner, the bench, training or picture matching.
-- Rollback: drop the cache table and its functions, drop the shape function and column, and restore the
-- purpose check to ('SELLER_ADD','FOUNDER_CHECK').

begin;

alter table tcg.grader_api_calls drop constraint if exists grader_api_calls_purpose_check;
alter table tcg.grader_api_calls add constraint grader_api_calls_purpose_check
    check (purpose in ('SELLER_ADD', 'FOUNDER_CHECK', 'SCAN', 'PROBE'));
alter table tcg.grader_api_calls add column response_shape jsonb;
alter table tcg.grader_api_calls add constraint grader_api_calls_shape_probe_only
    check (response_shape is null or purpose = 'PROBE');

-- The shape of a PROBE's response, by the founder who made the call.
create or replace function tcg.record_grader_call_shape(p_id uuid, p_shape jsonb)
returns boolean
language plpgsql
security definer
set search_path to ''
as $shape$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Founders only' using errcode = '42501';
    end if;
    update tcg.grader_api_calls
       set response_shape = p_shape
     where id = p_id and user_id = tcg.current_user_id() and purpose = 'PROBE';
    return found;
end
$shape$;

-- The probes' shapes and the day's use, for founders.
create or replace function tcg.grader_call_shapes(p_limit integer default 20)
returns table(called_at timestamptz, outcome text, http_status integer, response_shape jsonb)
language plpgsql
stable
security definer
set search_path to ''
as $shapes$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Founders only' using errcode = '42501';
    end if;
    return query
        select c.called_at, c.outcome, c.http_status, c.response_shape
          from tcg.grader_api_calls c
         where c.purpose = 'PROBE'
         order by c.called_at desc
         limit greatest(1, least(coalesce(p_limit, 20), 100));
end
$shapes$;

create table tcg.grader_cert_cache (
    provider text not null check (provider in ('PSA')),
    cert_hmac text not null check (cert_hmac ~ '^[0-9a-f]{64}$'),
    shown jsonb not null,
    fetched_at timestamptz not null default clock_timestamp(),
    expires_at timestamptz not null,
    primary key (provider, cert_hmac),
    check (expires_at > fetched_at and expires_at <= fetched_at + interval '60 days')
);
create index grader_cert_cache_expires on tcg.grader_cert_cache (expires_at);

alter table tcg.grader_cert_cache enable row level security;
-- No policy for tcg_api: rows are reached only through the functions below.
revoke all on tcg.grader_cert_cache from public, anon, authenticated;

create or replace function tcg.get_grader_cert_cache(p_provider text, p_cert_hmac text)
returns jsonb
language sql
stable
security definer
set search_path to ''
as $get$
    select c.shown from tcg.grader_cert_cache c
     where c.provider = p_provider and c.cert_hmac = p_cert_hmac and c.expires_at > clock_timestamp()
$get$;

create or replace function tcg.put_grader_cert_cache(p_provider text, p_cert_hmac text, p_shown jsonb, p_days integer)
returns boolean
language plpgsql
security definer
set search_path to ''
as $put$
begin
    if tcg.current_user_id() is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    if p_days is null or p_days < 1 or p_days > 60 then
        raise exception 'A cache life of 1 to 60 days is required' using errcode = '22023';
    end if;
    insert into tcg.grader_cert_cache(provider, cert_hmac, shown, fetched_at, expires_at)
    values (p_provider, p_cert_hmac, p_shown, clock_timestamp(), clock_timestamp() + make_interval(days => p_days))
    on conflict (provider, cert_hmac) do update
       set shown = excluded.shown, fetched_at = excluded.fetched_at, expires_at = excluded.expires_at;
    return true;
end
$put$;

-- Deletes expired rows; returns how many. Run daily by catalogue maintenance (job PSA_CACHE_PURGE).
create or replace function tcg.purge_grader_cert_cache()
returns integer
language plpgsql
security definer
set search_path to ''
as $purge$
declare
    v_count integer;
begin
    delete from tcg.grader_cert_cache where expires_at <= clock_timestamp();
    get diagnostics v_count = row_count;
    return v_count;
end
$purge$;

revoke all on function tcg.record_grader_call_shape(uuid, jsonb) from public, anon, authenticated;
revoke all on function tcg.grader_call_shapes(integer) from public, anon, authenticated;
revoke all on function tcg.get_grader_cert_cache(text, text) from public, anon, authenticated;
revoke all on function tcg.put_grader_cert_cache(text, text, jsonb, integer) from public, anon, authenticated;
revoke all on function tcg.purge_grader_cert_cache() from public, anon, authenticated;
grant execute on function tcg.record_grader_call_shape(uuid, jsonb) to tcg_api;
grant execute on function tcg.grader_call_shapes(integer) to tcg_api;
grant execute on function tcg.get_grader_cert_cache(text, text) to tcg_api;
grant execute on function tcg.put_grader_cert_cache(text, text, jsonb, integer) to tcg_api;
grant execute on function tcg.purge_grader_cert_cache() to tcg_api;

commit;
