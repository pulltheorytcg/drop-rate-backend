-- Backfill: library-made catalogue cards get a finish in "variant", not the provider id (7 Dec 2026).
--
-- Follows 20261207080000 (new cards already get a finish). 105 existing cards still hold a library
-- provider id in variant ("sv02-265", "OP10-111_p1", "428018:BT18-004.png"), so no price job can
-- read them. Lead-approved counts (read-only check on production, 7 Dec):
--   * finish certain (tcg.reference_certain_finish): 47 -> that finish (One Piece by rarity,
--     parallels Foil; Pokemon where the printing's quotes name one finish);
--   * not certain: 57 -> 'Unknown' (never priced; the seller taps the finish, POST
--     /api/v1/inventory/{id}/finish);
--   * missing VERIFIED printing links: 33 inserted (provider_variant_key '');
--   * excluded: 1 card with a live channel link or a copy for sale, reserved or sold
--     (EB01-003_p2, on Shopify). It keeps its variant and is listed on the founders'
--     "Needs a printing pick" list.
-- identity_key, catalogue ids, items, owners, prices and history are unchanged. Afterwards every
-- one of these cards (and the excluded one) holds the printing's VERIFIED '' link, which every
-- library add path looks up first, so a later scan of the printing returns the same card and can
-- never create a v2 duplicate. Refuses unless exactly these counts change; one audit event.
-- Rollback: variants are kept in the audit event (old_values) per card id.

begin;

create or replace function tcg.backfill_library_variants(
    p_expect_finish integer, p_expect_unknown integer, p_expect_links integer, p_expect_excluded integer)
returns jsonb
language plpgsql
security definer
set search_path to ''
as $backfill$
declare
    v_finish integer;
    v_unknown integer;
    v_links integer;
    v_excluded integer;
    v_old jsonb;
begin
    create temporary table backfill_rows on commit drop as
    select p.id, p.variant as old_variant, r.provider, r.system_code, r.language, r.provider_id,
           tcg.reference_certain_finish(r.provider, r.system_code, r.language, r.provider_id) as finish,
           exists(select 1 from tcg.inventory_items i where i.catalogue_id = p.id
                    and (i.sale_intent = 'FOR_SALE' or i.status in ('SOLD','RESERVED')
                         or exists(select 1 from tcg.shopify_inventory_links l where l.inventory_id = i.id)
                         or exists(select 1 from tcg.ebay_inventory_links l where l.inventory_id = i.id)
                         or exists(select 1 from tcg.whatnot_inventory_links l where l.inventory_id = i.id)
                         or exists(select 1 from tcg.listing_inventory_members l where l.inventory_id = i.id)))
             as live
      from tcg.catalogue_products p
      join tcg.reference_cards r on r.provider_id = p.variant and r.language = p.language
     where p.product_type = 'CARD';
    if exists(select id from backfill_rows group by id having count(*) > 1) then
        raise exception 'A card matches more than one library printing; nothing changed' using errcode = '23514';
    end if;

    select count(*) filter (where live) into v_excluded from backfill_rows;
    select jsonb_agg(jsonb_build_object('catalogue_id', id, 'variant', old_variant) order by id)
      into v_old from backfill_rows where not live;

    insert into tcg.provider_catalogue_mappings(
        catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
        provider_language, source_reference, match_status, verification_basis, confidence, verified_by_user_id,
        verified_at, metadata)
    select b.id, b.system_code, b.provider, 'CARD_PRINTING', b.provider_id, '', b.language, null,
           'VERIFIED', 'DETERMINISTIC_EXACT', 1, null, clock_timestamp(),
           jsonb_build_object('source', 'MIGRATION_20261207_LIBRARY_VARIANT_BACKFILL')
      from backfill_rows b
     where not b.live
       and not exists(select 1 from tcg.provider_catalogue_mappings m
                       where m.catalogue_id = b.id and m.provider_entity_type = 'CARD_PRINTING'
                         and m.provider_variant_key = '' and m.match_status = 'VERIFIED')
    on conflict (source_provider, provider_entity_type, provider_id, provider_variant_key, provider_language) do nothing;
    get diagnostics v_links = row_count;

    update tcg.catalogue_products p set variant = b.finish
      from backfill_rows b where b.id = p.id and not b.live and b.finish is not null;
    get diagnostics v_finish = row_count;
    update tcg.catalogue_products p set variant = 'Unknown'
      from backfill_rows b where b.id = p.id and not b.live and b.finish is null;
    get diagnostics v_unknown = row_count;

    if v_finish <> p_expect_finish or v_unknown <> p_expect_unknown or v_links <> p_expect_links
       or v_excluded <> p_expect_excluded then
        raise exception 'Library variant backfill: % finish, % unknown, % links, % excluded (expected %, %, %, %); nothing changed',
            v_finish, v_unknown, v_links, v_excluded, p_expect_finish, p_expect_unknown, p_expect_links, p_expect_excluded
            using errcode = '23514';
    end if;
    -- Every backfilled card now holds the printing's VERIFIED '' link (the add paths' first lookup).
    if exists(select 1 from backfill_rows b where not b.live and not exists(
            select 1 from tcg.provider_catalogue_mappings m
             where m.catalogue_id = b.id and m.provider_variant_key = '' and m.match_status = 'VERIFIED'
               and m.provider_id = b.provider_id and m.provider_language = b.language)) then
        raise exception 'A backfilled card lacks its printing link; nothing changed' using errcode = '23514';
    end if;

    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values ('migration:20261207090000', null, 'LIBRARY_VARIANT_BACKFILL', 'catalogue_products',
            '00000000-0000-0000-0000-000000000000'::uuid,
            jsonb_build_object('cards', coalesce(v_old, '[]'::jsonb)),
            jsonb_build_object('finish', v_finish, 'unknown', v_unknown, 'links', v_links, 'excluded', v_excluded));
    return jsonb_build_object('finish', v_finish, 'unknown', v_unknown, 'links', v_links, 'excluded', v_excluded);
end
$backfill$;

revoke all on function tcg.backfill_library_variants(integer,integer,integer,integer)
from public,anon,authenticated,service_role;

select tcg.backfill_library_variants(47, 57, 33, 1);

drop function tcg.backfill_library_variants(integer,integer,integer,integer);

commit;
