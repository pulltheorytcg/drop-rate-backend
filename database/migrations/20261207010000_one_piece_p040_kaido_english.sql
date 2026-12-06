-- English Kaido P-040 (Event Pack Vol.9) in the catalogue (scan test, 6 Dec 2026).
--
-- A seller's English Kaido P-040 could only be saved as Japanese: card search
-- offered just the Japanese catalogue row (Collectr import, 29 Nov) and the
-- Japanese library printing (Punk Records P-040). The English printing is in
-- neither source: Bandai's English card list (series 569901, 375 promotion
-- cards) skips P-038, P-040 and P-044, and Punk Records' English promos skip
-- P-040. The English card exists: TCGplayer lists "Kaido - Event Pack Vol. 9"
-- (One Piece Promotion Cards) and Cardmarket lists Kaido P-040, both English.
--
-- This adds one English catalogue row with the same identity as the Japanese
-- row (name, set, number, rarity, finish), language English, and its catalogue
-- profile. It is not linked to any library printing (none exists), so it has
-- no picture until a source lists it. No existing row is changed; the
-- seller's card saved as Japanese is left for a founder or the seller to move.
--
-- Rollback: delete from tcg.catalogue_product_profiles where catalogue_id in (select id from
--   tcg.catalogue_products where identity_key='card:v1:one_piece_card_game:p-040:event_pack_vol_9:en');
--   delete from tcg.catalogue_products where identity_key='card:v1:one_piece_card_game:p-040:event_pack_vol_9:en';
--   (only while no inventory item uses it)

begin;

insert into tcg.catalogue_products(
    identity_key, product_type, game, name, set_name, card_number, variant, rarity, language
)
values(
    'card:v1:one_piece_card_game:p-040:event_pack_vol_9:en',
    'CARD',
    'One Piece',
    'Kaido (Event Pack Vol. 9)',
    'One Piece Promotion Cards',
    'P-040',
    'Foil',
    'PR',
    'English'
)
on conflict (identity_key) do nothing;

insert into tcg.catalogue_product_profiles(
    catalogue_id, system_code, collectible_type, identity_status, set_code,
    printing_code, release_region, release_date, attributes
)
select
    p.id,
    'ONE_PIECE_CARD_GAME',
    'CARD',
    'STRUCTURED',
    null,
    null,
    null,
    null,
    jsonb_build_object(
        'identity_source', 'MIGRATION_20261207_P040_ENGLISH',
        'language', 'English',
        'event_pack', 'Event Pack Vol.9',
        'verification_basis', 'English printing listed by TCGplayer and Cardmarket; absent from Bandai''s English card list and Punk Records',
        'japanese_counterpart', 'Punk Records P-040 (Japanese)'
    )
from tcg.catalogue_products p
where p.identity_key = 'card:v1:one_piece_card_game:p-040:event_pack_vol_9:en'
on conflict (catalogue_id) do nothing;

commit;
