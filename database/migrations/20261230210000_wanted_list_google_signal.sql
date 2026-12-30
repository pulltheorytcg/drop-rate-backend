-- 30 Dec 2026: the wanted list may count Google searches that showed a card's price page.
--
-- One read-only function over tcg.search_console_rows (Plan 31): for each card price page
-- (https://droprate.co.uk/pages/card/<handle>), how many times Google showed it in the last p_days
-- days. Page totals only (query = ''), so no search terms leave the table. Founders only, like the
-- other wanted-list reads; the API role may call it, nobody may read the table directly.
-- Nothing is created, changed or deleted in any table.
-- Rollback: drop function tcg_private.search_console_card_impressions(integer).

begin;

create or replace function tcg_private.search_console_card_impressions(p_days integer default 30)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_days integer := least(greatest(coalesce(p_days, 30), 1), 90);
begin
    if not tcg.is_platform_admin() then
        raise exception 'Founders only' using errcode = '42501';
    end if;
    return coalesce((
        select jsonb_object_agg(handle, impressions)
          from (select substring(page from '^https://[^/]+/pages/card/([a-z0-9][a-z0-9-]*)$') as handle,
                       sum(impressions)::bigint as impressions
                  from tcg.search_console_rows
                 where query = ''
                   and day >= current_date - v_days
                   and page ~ '^https://[^/]+/pages/card/[a-z0-9][a-z0-9-]*$'
                 group by 1
                having sum(impressions) > 0) pages), '{}'::jsonb);
end;
$function$;

revoke all on function tcg_private.search_console_card_impressions(integer)
    from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.search_console_card_impressions(integer) to tcg_api;

commit;
