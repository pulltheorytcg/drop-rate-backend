-- Plan 31 (13 Dec 2026): "Want this card" on the store's card pages.
--
-- A shopper presses "Want this card" on droprate.co.uk/pages/card/<handle>. The API records one row per card,
-- per visitor, per day, and answers with how many visitors want the card. This is the first demand signal of
-- the wanted list (Plan 31, engine 2): cards we do not stock, ranked by demand and price, are shown to sellers.
--
-- No personal data: the visitor is a keyed hash the API makes from the connection and the day, so the same
-- person counts once a day and cannot be followed from one day to the next. No email, no IP, no cookie.
-- The table is private: browser roles cannot reach it; the API's tcg_api role may only call the two fixed
-- functions below. A visitor can record at most 60 wants a day (flooding is ignored, not an error).
-- Rollback: drop the two functions and the table (it holds only counts).

begin;

create table if not exists tcg.store_card_wants (
    id bigint generated always as identity primary key,
    card_handle text not null,
    visitor_key text not null,
    wanted_on date not null default current_date,
    created_at timestamptz not null default now(),
    constraint store_card_wants_handle_format check (card_handle ~ '^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$'),
    constraint store_card_wants_visitor_format check (visitor_key ~ '^[0-9a-f]{64}$')
);

create unique index if not exists store_card_wants_once_a_day
    on tcg.store_card_wants (card_handle, visitor_key, wanted_on);
create index if not exists store_card_wants_by_visitor_day
    on tcg.store_card_wants (visitor_key, wanted_on);
create index if not exists store_card_wants_recent
    on tcg.store_card_wants (wanted_on, card_handle);

alter table tcg.store_card_wants enable row level security;
alter table tcg.store_card_wants force row level security;
revoke all on tcg.store_card_wants from public, anon, authenticated, service_role, tcg_api;

-- Record one want (idempotent per card, visitor and day) and return the card's wants over the last 90 days.
create or replace function tcg_private.record_store_card_want(p_card_handle text, p_visitor_key text)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_handle text := lower(btrim(coalesce(p_card_handle, '')));
    v_today_count integer;
begin
    if v_handle !~ '^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$'
       or coalesce(p_visitor_key, '') !~ '^[0-9a-f]{64}$' then
        raise exception 'Invalid card want' using errcode = '22023';
    end if;

    select count(*) into v_today_count
      from tcg.store_card_wants
     where visitor_key = p_visitor_key and wanted_on = current_date;

    if v_today_count < 60 then
        insert into tcg.store_card_wants (card_handle, visitor_key)
        values (v_handle, p_visitor_key)
        on conflict (card_handle, visitor_key, wanted_on) do nothing;
    end if;

    return (select count(distinct (visitor_key, wanted_on))::integer
              from tcg.store_card_wants
             where card_handle = v_handle and wanted_on > current_date - 90);
end;
$function$;

-- A card's wants over the last 90 days (shown on its page).
create or replace function tcg_private.store_card_want_count(p_card_handle text)
returns integer
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    select count(distinct (visitor_key, wanted_on))::integer
      from tcg.store_card_wants
     where card_handle = lower(btrim(coalesce(p_card_handle, '')))
       and wanted_on > current_date - 90;
$function$;

revoke all on function tcg_private.record_store_card_want(text, text)
    from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.store_card_want_count(text)
    from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.record_store_card_want(text, text) to tcg_api;
grant execute on function tcg_private.store_card_want_count(text) to tcg_api;

commit;
