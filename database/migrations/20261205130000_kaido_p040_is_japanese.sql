begin;

-- Kaido P-040 "Event Pack Vol. 9" is a Japanese card (the owner checked the
-- physical card, 4 Dec 2026). It was imported in November as English, but
-- Bandai's English card list has no P-040; the card library holds P-040 only
-- in Japanese (Punk Records, set 550901, official picture on
-- www.onepiece-cardgame.com). As English it had no stock picture and could not
-- list.
--
-- One card, one catalogue row, both used by nothing else (checked below):
--   inventory 234d57c2-743c-478b-a1cf-71ff9411c3d3   English -> Japanese
--   catalogue 9d880e4e-fb2b-4621-a38b-eb6016a781bc   English -> Japanese
--   + one VERIFIED DETERMINISTIC_EXACT link to Punk Records / Japanese / P-040
-- Name, set, number, variant, rarity, condition, price and owner are unchanged.
-- No Shopify product, eBay listing, picture, order or listing exists for it, so
-- nothing is relisted; the next listing uses the Japanese official picture and
-- says "JP" / "Language:Japanese". The audit triggers on both tables record
-- the before and after; one more audit event records the owner's evidence.
-- The migration refuses to run if any of that is no longer true.

do $guard$
begin
    if not exists (select 1 from tcg.catalogue_products
                    where id = '9d880e4e-fb2b-4621-a38b-eb6016a781bc' and language = 'English'
                      and card_number = 'P-040' and product_type = 'CARD')
       or not exists (select 1 from tcg.inventory_items
                       where id = '234d57c2-743c-478b-a1cf-71ff9411c3d3' and language = 'English'
                         and catalogue_id = '9d880e4e-fb2b-4621-a38b-eb6016a781bc' and status <> 'SOLD')
       or (select count(*) from tcg.inventory_items where catalogue_id = '9d880e4e-fb2b-4621-a38b-eb6016a781bc') <> 1
       or exists (select 1 from tcg.media_assets where catalogue_id = '9d880e4e-fb2b-4621-a38b-eb6016a781bc')
       or exists (select 1 from tcg.shopify_inventory_links where inventory_id = '234d57c2-743c-478b-a1cf-71ff9411c3d3')
       or exists (select 1 from tcg.ebay_inventory_links where inventory_id = '234d57c2-743c-478b-a1cf-71ff9411c3d3')
       or exists (select 1 from tcg.order_items where inventory_id = '234d57c2-743c-478b-a1cf-71ff9411c3d3')
       or exists (select 1 from tcg.provider_catalogue_mappings
                   where catalogue_id = '9d880e4e-fb2b-4621-a38b-eb6016a781bc'
                      or (source_provider = 'Punk Records' and provider_entity_type = 'CARD_PRINTING'
                          and provider_id = 'P-040' and provider_variant_key = '' and provider_language = 'Japanese'))
       or not exists (select 1 from tcg.reference_cards
                       where provider = 'Punk Records' and system_code = 'ONE_PIECE_CARD_GAME'
                         and language = 'Japanese' and provider_id = 'P-040') then
        raise exception 'Kaido P-040 is no longer in the state this fix was checked against; nothing changed';
    end if;
end
$guard$;

update tcg.catalogue_products set language = 'Japanese'
 where id = '9d880e4e-fb2b-4621-a38b-eb6016a781bc';

update tcg.inventory_items set language = 'Japanese', version = version + 1, updated_at = now()
 where id = '234d57c2-743c-478b-a1cf-71ff9411c3d3';

insert into tcg.provider_catalogue_mappings(
    catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
    provider_language, source_reference, match_status, verification_basis, confidence, verified_by_user_id,
    verified_at, metadata)
values ('9d880e4e-fb2b-4621-a38b-eb6016a781bc', 'ONE_PIECE_CARD_GAME', 'Punk Records', 'CARD_PRINTING', 'P-040', '',
        'Japanese', null, 'VERIFIED', 'DETERMINISTIC_EXACT', 1, null, clock_timestamp(),
        jsonb_build_object('source', 'OWNER_CHECKED_PHYSICAL_CARD_20261204',
                           'evidence', 'Owner checked the card: Japanese. No English P-040 in Bandai''s English list.'));

insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
values ('migration:20261205130000', null, 'CARD_LANGUAGE_CORRECTED_BY_OWNER_CHECK', 'inventory_items',
        '234d57c2-743c-478b-a1cf-71ff9411c3d3',
        jsonb_build_object('language', 'English', 'catalogue_language', 'English'),
        jsonb_build_object('language', 'Japanese', 'catalogue_language', 'Japanese',
                           'printing', 'Punk Records:Japanese:P-040',
                           'evidence', 'Owner checked the physical card on 4 Dec 2026'));

commit;
