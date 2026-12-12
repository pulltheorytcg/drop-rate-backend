-- EB01-003: the Collectr row 963b7d91 is the _p2 printing (12 Dec 2026).
--
-- Owner's delegation (12 Dec), lead's choice: map catalogue row 963b7d91 ("Kid & Killer (Offline Regional
-- Participation Pack 2025 Vol.2)", Foil, English, from the Collectr import; no supplier link, so no picture) to the
-- printing EB01-003_p2, the version Sunny's own search pick named (row 4267a33f, which holds _p2). One new HUMAN-verified
-- mapping row; nothing is changed, merged or removed (he said no merges, 11 Dec). The (provider, printing, variant key,
-- language) key is unique, so this row carries its own variant key. Effect: the row shows _p2's picture, and the
-- R6 check treats the two rows as one printing.
-- A fresh database (no such catalogue row), or a mapping already present, changes nothing.
--
-- Reverse:
--   delete from tcg.provider_catalogue_mappings
--    where catalogue_id='963b7d91-efe2-47c3-bd72-bf8a5bb14e1a' and source_provider='Punk Records'
--      and provider_id='EB01-003_p2' and provider_variant_key='collectr-participation-pack-2025-vol2';
do $$
begin
    if not exists (select 1 from tcg.catalogue_products where id = '963b7d91-efe2-47c3-bd72-bf8a5bb14e1a') then
        return;
    end if;
    insert into tcg.provider_catalogue_mappings
        (catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
         provider_language, match_status, verification_basis, confidence, verified_by_user_id, verified_at, metadata)
    values ('963b7d91-efe2-47c3-bd72-bf8a5bb14e1a', 'ONE_PIECE_CARD_GAME', 'Punk Records', 'CARD_PRINTING',
            'EB01-003_p2', 'collectr-participation-pack-2025-vol2', 'English', 'VERIFIED', 'HUMAN', 1.0,
            '6e8291db-0975-4acf-9ce4-f2f25a87d88d', now(),
            jsonb_build_object('note', 'Collectr row 963b7d91 is the _p2 printing: the owner''s own search pick (row 4267a33f) named _p2; delegated 12 Dec 2026',
                               'source', 'migration:20261209210000'))
    on conflict (source_provider, provider_entity_type, provider_id, provider_variant_key, provider_language) do nothing;
end
$$;
