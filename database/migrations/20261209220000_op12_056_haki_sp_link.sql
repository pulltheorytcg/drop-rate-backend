-- OP12-056: the Collectr row f1bd836d is the Bandai OP12-056_p2 printing (Japanese SP), 12 Dec 2026.
--
-- Owner's delegation (12 Dec), lead's choice: map catalogue row f1bd836d ("Monkey.D.Garp (Haki SP Ver.)", Foil,
-- Japanese, from the Collectr import; no supplier link, so no picture and ranked under ten library rows in his scan
-- 78d9d0ae) to Bandai Official OP12-056_p2 (Japanese, SPカード), the printing Sunny picked in that scan's search (its
-- own catalogue row is 9cf9633c). One new HUMAN-verified mapping row; nothing is changed, merged or removed. The
-- (provider, printing, variant key, language) key is unique, so this row carries its own variant key. Effect: the row
-- shows _p2's picture, and the R6 check treats the two rows as one printing.
-- A fresh database (no such catalogue row), or a mapping already present, changes nothing.
--
-- Reverse:
--   delete from tcg.provider_catalogue_mappings
--    where catalogue_id='f1bd836d-7bb4-4d35-989f-d61aba93d296' and source_provider='Bandai Official'
--      and provider_id='OP12-056_p2' and provider_variant_key='collectr-haki-sp-ver';
do $$
begin
    if not exists (select 1 from tcg.catalogue_products where id = 'f1bd836d-7bb4-4d35-989f-d61aba93d296') then
        return;
    end if;
    insert into tcg.provider_catalogue_mappings
        (catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
         provider_language, match_status, verification_basis, confidence, verified_by_user_id, verified_at, metadata)
    values ('f1bd836d-7bb4-4d35-989f-d61aba93d296', 'ONE_PIECE_CARD_GAME', 'Bandai Official', 'CARD_PRINTING',
            'OP12-056_p2', 'collectr-haki-sp-ver', 'Japanese', 'VERIFIED', 'HUMAN', 1.0,
            '6e8291db-0975-4acf-9ce4-f2f25a87d88d', now(),
            jsonb_build_object('note', 'Collectr row f1bd836d (Haki SP Ver.) is OP12-056_p2: the owner''s own search pick in scan 78d9d0ae; delegated 12 Dec 2026',
                               'source', 'migration:20261209220000'))
    on conflict (source_provider, provider_entity_type, provider_id, provider_variant_key, provider_language) do nothing;
end
$$;
