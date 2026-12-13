-- Plan 31 (14 Dec 2026): the scan-time wanted note by exact printing.
--
-- Most scanned printings have no verified catalogue link yet (a link is made when someone first holds the card),
-- so the scan result names the library printing itself (reference_selection: system, language, printing id).
-- This answers the same question as tcg_private.wanted_for_catalogue for that printing: is it on the latest
-- wanted list? Read only. Rollback: drop the function.

begin;

create or replace function tcg_private.wanted_for_printing(p_system_code text, p_language text, p_provider_id text)
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $function$
    select jsonb_build_object('card_key', s.card_key, 'name', s.name, 'number', s.card_number,
                              'price_minor', s.price_minor, 'price_label', s.price_label, 'wants', s.wants,
                              'views', s.views, 'searches', s.searches, 'sold_out', s.sold_out,
                              'demand_score', s.demand_score, 'reasons', s.reasons)
      from tcg.card_demand_scores s
     where s.system_code = p_system_code and s.language = p_language and s.provider_id = p_provider_id
       and s.refreshed_at >= (select max(refreshed_at) from tcg.card_demand_scores) - interval '1 hour'
       and not s.in_stock and s.demand_score > 0 and coalesce(s.price_minor, 0) >= 100
     order by s.rank_score desc
     limit 1;
$function$;

revoke all on function tcg_private.wanted_for_printing(text, text, text)
    from public, anon, authenticated, service_role, tcg_api;
grant execute on function tcg_private.wanted_for_printing(text, text, text) to tcg_api;

commit;
