-- Plan 31 (13 Dec 2026): the founders' growth page, "measurement first".
--
-- One read-only function for founders: live store stock by price band (the stock-mix target), how many
-- sellers have live stock and how many listed in the period, and the "Want this card" demand
-- (tcg.store_card_wants, private) with the most-wanted cards. Shopify's own figures (visits, baskets,
-- checkouts, orders) are read by the API from Shopify; nothing here is written.
-- Rollback: drop the function.

begin;

create or replace function tcg_private.store_growth_snapshot(p_days integer default 30)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
declare
    v_days integer := least(greatest(coalesce(p_days, 30), 1), 365);
    v_result jsonb;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Founders only' using errcode = '42501';
    end if;

    with live as (
        select l.owner_id, coalesce(l.synced_price_minor, 0) as price_minor
          from tcg.shopify_inventory_links l
         where l.sync_state = 'PUBLISHED' and not l.test_mode and l.sold_at is null
    ), bands as (
        select case when price_minor < 200 then 'UNDER_2'
                    when price_minor < 1000 then 'FROM_2_TO_10'
                    when price_minor < 5000 then 'FROM_10_TO_50'
                    else 'FROM_50' end as band,
               count(*)::integer as items,
               coalesce(sum(price_minor), 0)::bigint as value_minor
          from live group by 1
    ), wants as (
        select card_handle, count(*)::integer as wants
          from tcg.store_card_wants
         where wanted_on > current_date - v_days
         group by card_handle
    )
    select jsonb_build_object(
        'days', v_days,
        'stock_bands', coalesce((select jsonb_agg(jsonb_build_object('band', band, 'items', items,
                                   'value_minor', value_minor) order by band) from bands), '[]'::jsonb),
        'stock_items', (select count(*)::integer from live),
        'stock_value_minor', (select coalesce(sum(price_minor), 0)::bigint from live),
        'sellers_with_stock', (select count(distinct owner_id)::integer from live),
        'sellers_listed_in_period', (select count(distinct l.owner_id)::integer
                                       from tcg.shopify_inventory_links l
                                      where not l.test_mode and l.linked_at > now() - make_interval(days => v_days)),
        'wants', (select coalesce(sum(wants), 0)::integer from wants),
        'wanted_cards', (select count(*)::integer from wants),
        'top_wanted', coalesce((select jsonb_agg(jsonb_build_object('card', card_handle, 'wants', wants)
                                                  order by wants desc, card_handle)
                                  from (select * from wants order by wants desc, card_handle limit 20) t), '[]'::jsonb)
    ) into v_result;
    return v_result;
end;
$function$;

revoke all on function tcg_private.store_growth_snapshot(integer)
    from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.store_growth_snapshot(integer) to tcg_api;

commit;
