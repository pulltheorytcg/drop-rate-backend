-- Grader certificate look-ups: a content-free call log that is also the daily cap (8 Dec 2026).
--
-- The grader's licence asks for a log of every API call (who, when, which system, the outcome) kept
-- for two years WITHOUT the grader's data in it, and gives a daily call limit counted per calendar
-- day in Pacific Time. One row per call:
--   * called_at, the Pacific day, the user and owner, an optional item, the purpose;
--   * cert_hmac: an HMAC of the certificate number made by the API with a secret key, never the
--     number itself (the number comes back in the response, so it counts as the grader's data);
--   * the HTTP status, an outcome code and the duration.
-- tcg.reserve_grader_call takes the per-day advisory lock, counts the day's rows and refuses (returns
-- null) once the limit is reached, so two sellers can never both take the last call.
-- tcg.finish_grader_call records the outcome. Nothing else is stored: no response field, no picture.
-- Rollback: drop the two functions and the table (no other object depends on them).

begin;

create table tcg.grader_api_calls (
    id uuid primary key default gen_random_uuid(),
    provider text not null check (provider in ('PSA')),
    called_at timestamptz not null default clock_timestamp(),
    pacific_day date not null,
    user_id uuid not null,
    owner_id uuid,
    inventory_id uuid,
    purpose text not null check (purpose in ('SELLER_ADD', 'FOUNDER_CHECK')),
    cert_hmac text not null check (cert_hmac ~ '^[0-9a-f]{64}$'),
    http_status integer,
    outcome text not null default 'RESERVED'
        check (outcome in ('RESERVED', 'OK', 'NOT_FOUND', 'LIMIT', 'REFUSED', 'ERROR')),
    duration_ms integer check (duration_ms is null or duration_ms >= 0)
);
create index grader_api_calls_day on tcg.grader_api_calls (provider, pacific_day);

alter table tcg.grader_api_calls enable row level security;
-- No policy for tcg_api: rows are written and read only through the functions below.
revoke all on tcg.grader_api_calls from public, anon, authenticated;

create or replace function tcg.reserve_grader_call(
    p_provider text, p_limit integer, p_purpose text, p_cert_hmac text,
    p_owner_id uuid default null, p_inventory_id uuid default null)
returns uuid
language plpgsql
security definer
set search_path to ''
as $reserve$
declare
    v_user uuid := tcg.current_user_id();
    v_day date := (clock_timestamp() at time zone 'America/Los_Angeles')::date;
    v_used integer;
    v_id uuid;
begin
    if v_user is null then
        raise exception 'Sign in required' using errcode = '42501';
    end if;
    if p_limit is null or p_limit < 1 or p_limit > 100000 then
        raise exception 'A daily limit of 1 to 100000 is required' using errcode = '22023';
    end if;
    perform pg_advisory_xact_lock(hashtextextended('grader-calls:' || p_provider || ':' || v_day::text, 0));
    select count(*) into v_used from tcg.grader_api_calls where provider = p_provider and pacific_day = v_day;
    if v_used >= p_limit then
        return null;
    end if;
    insert into tcg.grader_api_calls(provider, pacific_day, user_id, owner_id, inventory_id, purpose, cert_hmac)
    values (p_provider, v_day, v_user, p_owner_id, p_inventory_id, p_purpose, p_cert_hmac)
    returning id into v_id;
    return v_id;
end
$reserve$;

create or replace function tcg.finish_grader_call(
    p_id uuid, p_http_status integer, p_outcome text, p_duration_ms integer)
returns boolean
language plpgsql
security definer
set search_path to ''
as $finish$
begin
    update tcg.grader_api_calls
       set http_status = p_http_status, outcome = p_outcome, duration_ms = p_duration_ms
     where id = p_id and user_id = tcg.current_user_id() and outcome = 'RESERVED';
    return found;
end
$finish$;

-- How many calls are left today (Pacific day), for the "try tomorrow" message.
create or replace function tcg.grader_calls_left(p_provider text, p_limit integer)
returns integer
language sql
stable
security definer
set search_path to ''
as $left$
    select greatest(0, p_limit - count(*)::integer) from tcg.grader_api_calls
     where provider = p_provider
       and pacific_day = (clock_timestamp() at time zone 'America/Los_Angeles')::date
$left$;

revoke all on function tcg.reserve_grader_call(text, integer, text, text, uuid, uuid) from public, anon, authenticated;
revoke all on function tcg.finish_grader_call(uuid, integer, text, integer) from public, anon, authenticated;
revoke all on function tcg.grader_calls_left(text, integer) from public, anon, authenticated;
grant execute on function tcg.reserve_grader_call(text, integer, text, text, uuid, uuid) to tcg_api;
grant execute on function tcg.finish_grader_call(uuid, integer, text, integer) to tcg_api;
grant execute on function tcg.grader_calls_left(text, integer) to tcg_api;

commit;
