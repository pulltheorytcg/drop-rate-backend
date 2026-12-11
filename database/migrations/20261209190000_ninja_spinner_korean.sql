-- Korean Ninja Spinner cards: language Korean (owner's yes, 11 Dec 2026).
--
-- The owner confirmed these Ninja Spinner (/083) cards are Korean ("yeah have them set to korean"; "we aren't
-- selling the korean cards"). They came in through a Collectr import with no language, were later recorded as
-- Japanese and listed; the Korean guard (20261207140000) keys on the recorded language, so it never saw them.
-- On 11 Dec 21:01-21:02 UTC the founder's five copies were taken off sale through the normal route (Shopify
-- products archived/draft, eBay listings ended). This migration then sets:
--   * five catalogue rows (product_type CARD, language still empty) -> Korean, audited exactly as
--     tcg.set_legacy_card_language does (LEGACY_CARD_LANGUAGE_SET, old null, new language + evidence);
--       9ab4c57d-f21d-4ce5-ad4f-d7bb46986af6  Kakuna  002/083
--       4bf0021f-0131-4bce-a11f-94050469975f  Xerneas 042/083
--       15f2e868-3746-43ba-bc9b-b88160518188  Baltoy  046/083
--       8d6156f2-e756-49d1-80c7-b878d5d176da  Goomy   064/083
--       951fbed2-c637-4982-a219-a3cda7c01776  Tauros  067/083
--   * the founder's five copies (APPROVED, PERSONAL_COLLECTION, recorded Japanese) -> Korean;
--       a7157364-c6a1-4807-9431-42d4b1053854  b1c1729b-6da5-4c04-b68f-b2636be14f7e  04141604-9f42-49c6-bb29-a846e29ddc37
--       166bf62b-0b9a-4b4e-a39e-320d9685d7d7  9ab2d79d-c235-4fee-b9ea-466cf3010d4f
--   * the test seller's Xerneas draft ea31e479-d806-4f0c-981f-fd1e4d99e2d9 (recorded Unknown) -> Korean.
--   (The test seller's other four drafts were set Korean by 20261209160000.)
-- Each copy's before values (language, version, store price) go to tcg.audit_events (LANGUAGE_CORRECTION), and the
-- inventory_audit trigger records each row before and after. Owner, status and sale intent are not changed. The
-- Korean guard then empties the copies' prices (the founder's copies were at a £1.00 store price) and keeps them
-- unsellable.
--
-- Guard: a database without these rows (a fresh test database) changes nothing. In production it stops, with
-- nothing changed, unless every catalogue row is a CARD with an empty language and EVERY copy of these five rows
-- is not for sale, has no published Shopify link and no live eBay link.
--
-- Reverse (the before values are in tcg.audit_events, action LANGUAGE_CORRECTION, request ninja-spinner-korean):
--   update tcg.catalogue_products set language = null
--    where id in ('9ab4c57d-f21d-4ce5-ad4f-d7bb46986af6','4bf0021f-0131-4bce-a11f-94050469975f',
--                 '15f2e868-3746-43ba-bc9b-b88160518188','8d6156f2-e756-49d1-80c7-b878d5d176da',
--                 '951fbed2-c637-4982-a219-a3cda7c01776') and language = 'Korean';
--   update tcg.inventory_items set language = 'Japanese', store_price_minor = 100, version = version + 1,
--          updated_at = clock_timestamp()
--    where id in ('a7157364-c6a1-4807-9431-42d4b1053854','b1c1729b-6da5-4c04-b68f-b2636be14f7e',
--                 '04141604-9f42-49c6-bb29-a846e29ddc37','166bf62b-0b9a-4b4e-a39e-320d9685d7d7',
--                 '9ab2d79d-c235-4fee-b9ea-466cf3010d4f') and language = 'Korean';
--   update tcg.inventory_items set language = 'Unknown', version = version + 1, updated_at = clock_timestamp()
--    where id = 'ea31e479-d806-4f0c-981f-fd1e4d99e2d9' and language = 'Korean';
--   (The catalogue rows must go back first: a copy of a Korean catalogue row stays Korean whatever its own field.)
begin;

do $$
declare
    v_cards uuid[] := array['9ab4c57d-f21d-4ce5-ad4f-d7bb46986af6','4bf0021f-0131-4bce-a11f-94050469975f',
                            '15f2e868-3746-43ba-bc9b-b88160518188','8d6156f2-e756-49d1-80c7-b878d5d176da',
                            '951fbed2-c637-4982-a219-a3cda7c01776']::uuid[];
    v_founder uuid[] := array['a7157364-c6a1-4807-9431-42d4b1053854','b1c1729b-6da5-4c04-b68f-b2636be14f7e',
                              '04141604-9f42-49c6-bb29-a846e29ddc37','166bf62b-0b9a-4b4e-a39e-320d9685d7d7',
                              '9ab2d79d-c235-4fee-b9ea-466cf3010d4f']::uuid[];
    v_test uuid := 'ea31e479-d806-4f0c-981f-fd1e4d99e2d9';
    v_evidence jsonb := jsonb_build_object('rule', 'OWNER_CONFIRMED_KOREAN',
        'note', 'Owner confirmed Korean Ninja Spinner cards, 11 Dec 2026; 30 scans read Korean');
begin
    if not exists (select 1 from tcg.catalogue_products where id = any(v_cards)) then
        return;
    end if;
    if (select count(*) from tcg.catalogue_products
         where id = any(v_cards) and product_type = 'CARD' and language is null) <> 5 then
        raise exception 'Ninja Spinner catalogue rows are not five empty-language cards: nothing changed';
    end if;
    if exists (select 1 from tcg.inventory_items i where i.catalogue_id = any(v_cards)
                and (i.sale_intent = 'FOR_SALE'
                     or exists (select 1 from tcg.shopify_inventory_links l
                                 where l.inventory_id = i.id and l.sync_state = 'PUBLISHED')
                     or exists (select 1 from tcg.ebay_inventory_links e
                                 where e.inventory_id = i.id and e.state in ('LIVE', 'ERROR')))) then
        raise exception 'A Ninja Spinner copy is still for sale or listed: nothing changed';
    end if;
    if (select count(*) from tcg.inventory_items where id = any(v_founder)
         and status = 'APPROVED' and sale_intent = 'PERSONAL_COLLECTION' and language = 'Japanese') <> 5
       or not exists (select 1 from tcg.inventory_items where id = v_test and status = 'DRAFT'
                       and coalesce(nullif(btrim(language), ''), 'Unknown') = 'Unknown') then
        raise exception 'The Ninja Spinner copies are not in the expected state: nothing changed';
    end if;

    -- Catalogue rows, audited as tcg.set_legacy_card_language does.
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    select 'migration:20261209190000', 'ninja-spinner-korean', 'LEGACY_CARD_LANGUAGE_SET', 'catalogue_products', p.id,
           jsonb_build_object('language', null), jsonb_build_object('language', 'Korean', 'evidence', v_evidence)
      from tcg.catalogue_products p where p.id = any(v_cards);
    update tcg.catalogue_products set language = 'Korean' where id = any(v_cards) and language is null;

    -- The copies: before values first, then the change.
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    select 'migration:20261209190000', 'ninja-spinner-korean', 'LANGUAGE_CORRECTION', 'inventory_item', i.id,
           jsonb_build_object('language', i.language, 'version', i.version, 'store_price_minor', i.store_price_minor),
           jsonb_build_object('language', 'Korean', 'reason', v_evidence->>'note')
      from tcg.inventory_items i where i.id = any(v_founder) or i.id = v_test;
    update tcg.inventory_items set language = 'Korean', version = version + 1, updated_at = clock_timestamp()
     where id = any(v_founder) or id = v_test;
end;
$$;

commit;
