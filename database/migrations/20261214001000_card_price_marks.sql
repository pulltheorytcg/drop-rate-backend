-- Plan 30 part 2 / Plan 31 (13 Dec 2026): price marks for set guides and the monthly UK price index.
--
-- The nightly card-pages job already works out each card printing's UK price with the existing rule
-- (eBay UK asking from 3+ sellers, else Cardmarket). Until now that answer was not kept, so there was
-- no way to say how a card's price moved over a week or a month. This table keeps it: one row per card
-- printing only on the days its price changes (plus the first day it is seen), so the price of a card on
-- any date is its latest mark on or before that date.
--
-- Used by: the "biggest movers this week" part of each set guide and the monthly "UK price index" pages.
-- Only public price facts are stored (no stock, owners, buyers or personal data).
-- The table is private: the API's tcg_api role may only call the three fixed functions below.
-- Rollback: drop the three functions and the table.

begin;

create table if not exists tcg.card_price_marks (
    card_key text not null,
    system_code text not null,
    language text not null,
    set_name text not null default '',
    card_title text not null default '',
    card_number text not null default '',
    card_handle text not null default '',
    marked_on date not null,
    price_minor integer,
    source text not null default '',
    sellers integer,
    recorded_at timestamptz not null default now(),
    primary key (card_key, marked_on),
    constraint card_price_marks_key_length check (length(card_key) between 3 and 300),
    constraint card_price_marks_price_positive check (price_minor is null or price_minor > 0)
);

create index if not exists card_price_marks_by_system_day
    on tcg.card_price_marks (system_code, marked_on);

alter table tcg.card_price_marks enable row level security;
alter table tcg.card_price_marks force row level security;
revoke all on tcg.card_price_marks from public, anon, authenticated, service_role, tcg_api;

-- Record today's prices. A row is written only when the card's price differs from its latest earlier mark
-- (or it has none and now has a price). Re-running on the same day overwrites that day's row.
-- p_marks: [{"card_key","system_code","language","set_name","card_title","card_number","card_handle",
--            "price_minor","source","sellers"}]. Returns the number of rows written.
create or replace function tcg_private.record_card_price_marks(p_marks jsonb, p_on date)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_written integer;
begin
    if jsonb_typeof(coalesce(p_marks, '[]'::jsonb)) <> 'array' or p_on is null
       or p_on > current_date + 1 or jsonb_array_length(coalesce(p_marks, '[]'::jsonb)) > 50000 then
        raise exception 'Invalid price marks' using errcode = '22023';
    end if;

    with incoming as (
        select distinct on (x.card_key) x.*
          from jsonb_to_recordset(p_marks) as x(
              card_key text, system_code text, language text, set_name text, card_title text,
              card_number text, card_handle text, price_minor integer, source text, sellers integer)
         where x.card_key is not null and x.system_code is not null and x.language is not null
           and (x.price_minor is null or x.price_minor > 0)
         order by x.card_key
    ), previous as (
        select distinct on (m.card_key) m.card_key, m.price_minor
          from tcg.card_price_marks m
          join incoming i using (card_key)
         where m.marked_on < p_on
         order by m.card_key, m.marked_on desc
    ), changed as (
        select i.* from incoming i
          left join previous p using (card_key)
         where (p.card_key is null and i.price_minor is not null)
            or (p.card_key is not null and p.price_minor is distinct from i.price_minor)
            or exists (select 1 from tcg.card_price_marks t where t.card_key = i.card_key and t.marked_on = p_on)
    ), written as (
        insert into tcg.card_price_marks as m (card_key, system_code, language, set_name, card_title,
                                               card_number, card_handle, marked_on, price_minor, source, sellers)
        select card_key, system_code, language, coalesce(set_name, ''), coalesce(card_title, ''),
               coalesce(card_number, ''), coalesce(card_handle, ''), p_on, price_minor,
               coalesce(source, ''), sellers
          from changed
        on conflict (card_key, marked_on) do update set
            price_minor = excluded.price_minor, source = excluded.source, sellers = excluded.sellers,
            set_name = excluded.set_name, card_title = excluded.card_title,
            card_number = excluded.card_number, card_handle = excluded.card_handle, recorded_at = now()
        returning 1
    )
    select count(*)::integer into v_written from written;
    return v_written;
end;
$function$;

-- Every card of one game with its price at the start of a period (latest mark on or before p_from, else its
-- first mark inside the period) and at the end (latest mark on or before p_to).
create or replace function tcg_private.card_price_marks_between(p_system_code text, p_from date, p_to date)
returns table (
    card_key text, language text, set_name text, card_title text, card_number text, card_handle text,
    start_minor integer, start_on date, end_minor integer, end_on date, source text, sellers integer
)
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    with s as (
        select distinct on (m.card_key) m.card_key, m.price_minor, m.marked_on
          from tcg.card_price_marks m
         where m.system_code = p_system_code and m.marked_on <= p_from
         order by m.card_key, m.marked_on desc
    ), f as (
        select distinct on (m.card_key) m.card_key, m.price_minor, m.marked_on
          from tcg.card_price_marks m
         where m.system_code = p_system_code and m.marked_on > p_from and m.marked_on <= p_to
         order by m.card_key, m.marked_on asc
    ), e as (
        select distinct on (m.card_key) m.*
          from tcg.card_price_marks m
         where m.system_code = p_system_code and m.marked_on <= p_to
         order by m.card_key, m.marked_on desc
    )
    select e.card_key, e.language, e.set_name, e.card_title, e.card_number, e.card_handle,
           case when s.card_key is not null and s.price_minor is not null then s.price_minor else f.price_minor end,
           case when s.card_key is not null and s.price_minor is not null then s.marked_on else f.marked_on end,
           e.price_minor, e.marked_on, e.source, e.sellers
      from e
      left join s using (card_key)
      left join f using (card_key);
$function$;

-- Which games have marks, and the first and last day of their marks.
create or replace function tcg_private.card_price_mark_range()
returns table (system_code text, first_on date, last_on date)
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    select m.system_code, min(m.marked_on), max(m.marked_on)
      from tcg.card_price_marks m
     group by m.system_code;
$function$;

revoke all on function tcg_private.record_card_price_marks(jsonb, date)
    from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.card_price_marks_between(text, date, date)
    from public, anon, authenticated, service_role, tcg_api;
revoke all on function tcg_private.card_price_mark_range()
    from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.record_card_price_marks(jsonb, date) to tcg_api;
grant execute on function tcg_private.card_price_marks_between(text, date, date) to tcg_api;
grant execute on function tcg_private.card_price_mark_range() to tcg_api;

commit;
