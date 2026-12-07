-- A confirmed scan may fill a held card's BLANK catalogue language (7 Dec 2026, lead-approved).
--
-- 119 held catalogue cards have no language, so they get no printing link and no price. Sellers
-- scan their copies: a confirmed scan (the seller kept the top suggestion, picked another
-- candidate, or picked one from search) names the exact library printing. Where that printing
-- exists in exactly one language, that is the card's language, unless something we hold says
-- otherwise.
--
-- tcg.scan_language_fill(p_apply, p_limit): platform admins only (the catalogue maintenance
-- actor), because it reads every seller's confirmed scans. For each blank-language CARD whose
-- scanning seller holds a copy (not WITHDRAWN or SOLD), with the confirmed feedback not
-- superseded, it decides:
--   * FILL: every scanned printing is in the card library in exactly one language, the same one;
--     no scan reading (the photo's read language) and none of that seller's held copies' item
--     language (Unknown ignored) says another language;
--   * NOT_IN_LIBRARY / PRINTING_IN_SEVERAL_LANGUAGES / SCANS_DISAGREE: nothing to go on;
--   * DISAGREES_WITH_SCAN_READING / DISAGREES_WITH_ITEM_LANGUAGE: never filled; reported so a
--     founder can look (e.g. a Japanese printing whose photo reads Korean).
-- Only with p_apply, and at most p_limit cards a call, a FILL goes through
-- tcg.set_legacy_card_language: card rows only, blanks only, platform admins only, with its own
-- audit event carrying the rule SCAN_CONFIRMED_PRINTING_20261207 and the evidence. Nothing else
-- is written. Returns {apply, filled, counts, cards}.
-- Rollback: drop function tcg.scan_language_fill(boolean, integer); languages it set are listed in
-- tcg.audit_events (action LEGACY_CARD_LANGUAGE_SET, evidence rule SCAN_CONFIRMED_PRINTING_20261207).

begin;

create or replace function tcg.scan_language_fill(p_apply boolean, p_limit integer)
returns jsonb
language plpgsql
security definer
set search_path to ''
as $fill$
declare
    v_card record;
    v_counts jsonb := '{}'::jsonb;
    v_cards jsonb := '[]'::jsonb;
    v_filled integer := 0;
    v_done boolean;
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may fill card languages from scans' using errcode = '42501';
    end if;
    if p_apply is null or p_limit is null or p_limit < 1 or p_limit > 200 then
        raise exception 'p_apply and a limit of 1 to 200 are required' using errcode = '22023';
    end if;

    for v_card in
        with scans as (
            select p.id as catalogue_id, f.id as feedback_id, c.provider || ':' || c.provider_id as printing,
                   (select array_agg(distinct r.language order by r.language) from tcg.reference_cards r
                     where (r.provider, r.system_code, r.provider_id) = (c.provider, c.system_code, c.provider_id)) as lib_langs,
                   lower(nullif(btrim(run.ai_observation->>'language'), '')) as scan_read,
                   (select array_agg(distinct lower(i.language)) from tcg.inventory_items i
                     where i.catalogue_id = p.id and i.owner_id = run.owner_id and i.status not in ('WITHDRAWN', 'SOLD')
                       and nullif(nullif(btrim(i.language), ''), 'Unknown') is not null) as item_langs
              from tcg.recognition_feedback f
              join tcg.catalogue_products p on p.id = f.selected_catalogue_id and p.product_type = 'CARD'
                                           and p.language is null
              join tcg.recognition_runs run on run.id = f.run_id
              join tcg.recognition_candidates c on c.run_id = f.run_id and c.catalogue_id = p.id
                                               and c.provider_id is not null
             where f.outcome in ('CONFIRMED_TOP', 'CORRECTED_TO_CANDIDATE', 'CORRECTED_BY_SEARCH')
               and not exists (select 1 from tcg.recognition_feedback g where g.supersedes_feedback_id = f.id)
               and exists (select 1 from tcg.inventory_items i where i.catalogue_id = p.id and i.owner_id = run.owner_id
                             and i.status not in ('WITHDRAWN', 'SOLD'))),
        cards as (
            select s.catalogue_id,
                   count(*) filter (where s.lib_langs is not null) as in_library,
                   coalesce(bool_or(cardinality(s.lib_langs) > 1), false) as several,
                   array_agg(distinct s.lib_langs[1]) filter (where cardinality(s.lib_langs) = 1) as langs,
                   array_agg(distinct s.scan_read) filter (where s.scan_read is not null) as reads,
                   (select array_agg(distinct x) from scans s2 cross join lateral unnest(s2.item_langs) x
                     where s2.catalogue_id = s.catalogue_id) as items,
                   array_agg(distinct s.printing) as printings,
                   array_agg(distinct s.feedback_id) as feedback
              from scans s group by s.catalogue_id)
        select k.*, case
                   when k.in_library = 0 then 'NOT_IN_LIBRARY'
                   when k.several then 'PRINTING_IN_SEVERAL_LANGUAGES'
                   when cardinality(k.langs) <> 1 then 'SCANS_DISAGREE'
                   when exists (select 1 from unnest(k.reads) x where x <> lower(k.langs[1])) then 'DISAGREES_WITH_SCAN_READING'
                   when exists (select 1 from unnest(k.items) x where x <> lower(k.langs[1])) then 'DISAGREES_WITH_ITEM_LANGUAGE'
                   else 'FILL' end as decision
          from cards k
         order by k.catalogue_id
    loop
        v_counts := v_counts || jsonb_build_object(v_card.decision, coalesce((v_counts->>v_card.decision)::integer, 0) + 1);
        v_done := false;
        if v_card.decision = 'FILL' and p_apply and v_filled < p_limit then
            v_done := tcg.set_legacy_card_language(
                v_card.catalogue_id, v_card.langs[1],
                jsonb_build_object('rule', 'SCAN_CONFIRMED_PRINTING_20261207', 'printings', to_jsonb(v_card.printings),
                                   'feedback_ids', to_jsonb(v_card.feedback), 'scan_reads', to_jsonb(v_card.reads),
                                   'item_languages', to_jsonb(v_card.items)));
            if v_done then
                v_filled := v_filled + 1;
            end if;
        end if;
        if jsonb_array_length(v_cards) < 200 then
            v_cards := v_cards || jsonb_build_array(jsonb_build_object(
                'catalogue_id', v_card.catalogue_id, 'decision', v_card.decision,
                'language', case when cardinality(v_card.langs) = 1 then v_card.langs[1] end,
                'scan_reads', to_jsonb(v_card.reads), 'item_languages', to_jsonb(v_card.items),
                'printings', to_jsonb(v_card.printings), 'filled', v_done));
        end if;
    end loop;

    return jsonb_build_object('apply', p_apply, 'filled', v_filled, 'counts', v_counts, 'cards', v_cards);
end
$fill$;

revoke all on function tcg.scan_language_fill(boolean, integer) from public, anon, authenticated, service_role;
grant execute on function tcg.scan_language_fill(boolean, integer) to tcg_api;

comment on function tcg.scan_language_fill(boolean, integer) is
  'Lead-approved 7 Dec 2026: a confirmed scan of a held copy fills a blank card language through tcg.set_legacy_card_language when the scanned printing exists in exactly one language and no scan reading or item language disagrees. Platform admins only; dry run unless p_apply.';

commit;
