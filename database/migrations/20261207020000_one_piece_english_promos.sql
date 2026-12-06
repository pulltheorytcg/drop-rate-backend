-- English One Piece promotion cards that no source lists (7 Dec 2026).
--
-- Follow-up to 20261207010000 (English Kaido P-040). Our English promotion
-- printings come from Punk Records (90 numbers) and Bandai's English card list
-- (series 569901, 99 numbers). Comparing them with the Japanese numbers we
-- hold, these English printings are in neither, yet each is listed in English
-- on TCGplayer and on Cardmarket (checked via Limitless TCG's English card
-- database, 7 Dec 2026):
--   P-038 Trafalgar Law: Event Pack Vol.4; Championship 2024 Event Pack
--   P-064 Kouzuki Momonosuke: Event Pack Vol.4; Championship 2024 Event Pack
--   P-066 Boa Hancock; P-067 Eustass"Captain"Kid (and its prize card)
--   P-072 Ryuma: Premium Card Collection -Best Selection Vol.3-
--   P-080 Monkey.D.Luffy; P-093 Trafalgar Law; P-114 Roronoa Zoro
--   P-108 Monkey.D.Luffy, P-116 Nico Robin, P-118 Lilith: Event Pack Vol.9
--   P-152 Edward.Newgate, P-153 Portgas.D.Ace, P-154 Monkey.D.Luffy:
--     Premium Card Collection -Flame-Flame Fruit Coliseum Edition-
-- Left out: P-086 (its Cardmarket link is for P-084, so not certain).
--
-- One English catalogue row per printing, in the shape of the English promo
-- rows already in the catalogue (set "One Piece Promotion Cards", Foil, PR),
-- with its catalogue profile (STRUCTURED, evidence in attributes). Not linked
-- to a library printing, so no picture yet. No existing row is changed.
--
-- Rollback (only while no inventory item uses them): delete the profiles, then the
-- products, whose identity_key starts with 'card:v1:one_piece_card_game:' and ends ':en'
-- and whose profile attributes->>'identity_source' = 'MIGRATION_20261207_ENGLISH_PROMOS'.

begin;

insert into tcg.catalogue_products(
    identity_key, product_type, game, name, set_name, card_number, variant, rarity, language
)
select e.identity_key, 'CARD', 'One Piece', e.name, 'One Piece Promotion Cards', e.card_number, 'Foil', 'PR', 'English'
from (values
    ('card:v1:one_piece_card_game:p-038:event_pack_vol_4:en', 'Trafalgar Law (Event Pack Vol. 4)', 'P-038'),
    ('card:v1:one_piece_card_game:p-038:championship_2024_event_pack:en', 'Trafalgar Law (Championship 2024 Event Pack)', 'P-038'),
    ('card:v1:one_piece_card_game:p-064:event_pack_vol_4:en', 'Kouzuki Momonosuke (Event Pack Vol. 4)', 'P-064'),
    ('card:v1:one_piece_card_game:p-064:championship_2024_event_pack:en', 'Kouzuki Momonosuke (Championship 2024 Event Pack)', 'P-064'),
    ('card:v1:one_piece_card_game:p-066:promo:en', 'Boa Hancock', 'P-066'),
    ('card:v1:one_piece_card_game:p-067:promo:en', 'Eustass"Captain"Kid', 'P-067'),
    ('card:v1:one_piece_card_game:p-067:prize_card:en', 'Eustass"Captain"Kid (Prize Card)', 'P-067'),
    ('card:v1:one_piece_card_game:p-072:premium_card_collection_best_selection_vol_3:en', 'Ryuma (Premium Card Collection -Best Selection Vol.3-)', 'P-072'),
    ('card:v1:one_piece_card_game:p-080:promo:en', 'Monkey.D.Luffy', 'P-080'),
    ('card:v1:one_piece_card_game:p-093:promo:en', 'Trafalgar Law', 'P-093'),
    ('card:v1:one_piece_card_game:p-108:event_pack_vol_9:en', 'Monkey.D.Luffy (Event Pack Vol. 9)', 'P-108'),
    ('card:v1:one_piece_card_game:p-114:promo:en', 'Roronoa Zoro', 'P-114'),
    ('card:v1:one_piece_card_game:p-116:event_pack_vol_9:en', 'Nico Robin (Event Pack Vol. 9)', 'P-116'),
    ('card:v1:one_piece_card_game:p-118:event_pack_vol_9:en', 'Lilith (Event Pack Vol. 9)', 'P-118'),
    ('card:v1:one_piece_card_game:p-152:premium_card_collection_flame_flame_fruit_coliseum:en', 'Edward.Newgate (Premium Card Collection -Flame-Flame Fruit Coliseum Edition-)', 'P-152'),
    ('card:v1:one_piece_card_game:p-153:premium_card_collection_flame_flame_fruit_coliseum:en', 'Portgas.D.Ace (Premium Card Collection -Flame-Flame Fruit Coliseum Edition-)', 'P-153'),
    ('card:v1:one_piece_card_game:p-154:premium_card_collection_flame_flame_fruit_coliseum:en', 'Monkey.D.Luffy (Premium Card Collection -Flame-Flame Fruit Coliseum Edition-)', 'P-154')
) as e(identity_key, name, card_number)
on conflict (identity_key) do nothing;

insert into tcg.catalogue_product_profiles(
    catalogue_id, system_code, collectible_type, identity_status, set_code,
    printing_code, release_region, release_date, attributes
)
select
    p.id, 'ONE_PIECE_CARD_GAME', 'CARD', 'STRUCTURED', null, null, null, null,
    jsonb_build_object(
        'identity_source', 'MIGRATION_20261207_ENGLISH_PROMOS',
        'language', 'English',
        'verification_basis', 'English printing listed by TCGplayer and Cardmarket (via Limitless TCG, 7 Dec 2026); absent from Bandai''s English card list and Punk Records'
    )
from tcg.catalogue_products p
where p.identity_key like 'card:v1:one_piece_card_game:p-%:en'
  and p.language = 'English'
  and p.identity_key <> 'card:v1:one_piece_card_game:p-040:event_pack_vol_9:en'
on conflict (catalogue_id) do nothing;

commit;
