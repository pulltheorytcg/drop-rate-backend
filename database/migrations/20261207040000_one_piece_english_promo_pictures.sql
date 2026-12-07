-- English One Piece promos: Bandai's official English picture for four catalogue rows (7 Dec 2026).
--
-- Scan test, 7 Dec: English Kaido P-040 showed in search with no artwork while the Japanese
-- P-040 had Bandai's Japanese picture. Cause: the English promo catalogue rows added on 7 Dec
-- (20261207010000 P-040, 20261207020000 seventeen more) are linked to no card-library printing,
-- because no library source lists them, and a catalogue row's picture comes only from a linked
-- library printing in the same language (or its approved stock picture). A row is never given a
-- picture from another language.
--
-- Bandai's English site does hold its official picture for four of them, although its English
-- card list leaves them out (checked 7 Dec 2026; each one is English, the same name and number,
-- and Bandai has no second English printing of that number):
--   P-093 Trafalgar Law, P-152 Edward.Newgate, P-153 Portgas.D.Ace, P-154 Monkey.D.Luffy
-- This adds those four English printings to the card library as provider "Bandai Official"
-- (English, set 569901 "Promotion card", the set the English promos source uses) with Bandai's
-- English picture, and links each catalogue row to its printing (VERIFIED, DETERMINISTIC_EXACT).
--
-- The other fourteen stay without a picture (the search shows its "Artwork unavailable" label):
-- P-038 (2), P-040, P-064 (2), P-066, P-067 (2), P-080, P-108, P-114, P-116, P-118 have no English
-- picture on Bandai's site; P-072 Ryuma has one, but Japanese P-072 has two printings and the
-- catalogue row is the Best Selection Vol.3 reprint, so it is not certain to be that picture.
--
-- No existing row is changed or deleted. Rollback (only while nothing else uses them):
--   delete from tcg.provider_catalogue_mappings where metadata->>'source'='MIGRATION_20261207_ENGLISH_PROMO_PICTURES';
--   delete from tcg.reference_cards where provider='Bandai Official' and system_code='ONE_PIECE_CARD_GAME'
--     and language='English' and evidence->>'detail_level'='OFFICIAL_PICTURE_ONLY';

begin;

do $guard$
begin
    if (select count(*) from tcg.catalogue_products where language = 'English' and identity_key in (
            'card:v1:one_piece_card_game:p-093:promo:en',
            'card:v1:one_piece_card_game:p-152:premium_card_collection_flame_flame_fruit_coliseum:en',
            'card:v1:one_piece_card_game:p-153:premium_card_collection_flame_flame_fruit_coliseum:en',
            'card:v1:one_piece_card_game:p-154:premium_card_collection_flame_flame_fruit_coliseum:en')) <> 4
       or exists (select 1 from tcg.reference_cards
                   where system_code = 'ONE_PIECE_CARD_GAME' and language = 'English'
                     and provider_id in ('P-093', 'P-152', 'P-153', 'P-154')) then
        raise exception 'English promo pictures: state changed since 7 Dec check; nothing changed';
    end if;
end
$guard$;

insert into tcg.reference_sets(provider, system_code, language, set_id, name, release_date, declared_card_count, source_url)
values ('Bandai Official', 'ONE_PIECE_CARD_GAME', 'English', '569901', 'Promotion card', null, null,
        'https://en.onepiece-cardgame.com/cardlist/?series=569901')
on conflict (provider, system_code, language, set_id) do nothing;

insert into tcg.reference_cards(provider, system_code, language, provider_id, set_id, name, card_number,
                                number_key, finish, rarity, image_url, source_url, evidence)
select 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'English', e.id, '569901', e.name, e.id, 'P:' || ltrim(substr(e.id, 3), '0'),
       null, 'P', 'https://en.onepiece-cardgame.com/images/cardlist/card/' || e.id || '.png',
       'https://en.onepiece-cardgame.com/images/cardlist/card/' || e.id || '.png',
       jsonb_build_object('printing_id', e.id, 'detail_level', 'OFFICIAL_PICTURE_ONLY',
                          'verification_basis', 'Bandai''s official English picture; not on Bandai''s English card list (checked 7 Dec 2026)')
from (values ('P-093', 'Trafalgar Law'), ('P-152', 'Edward.Newgate'),
             ('P-153', 'Portgas.D.Ace'), ('P-154', 'Monkey.D.Luffy')) as e(id, name)
on conflict (provider, system_code, language, provider_id) do nothing;

insert into tcg.provider_catalogue_mappings(
    catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
    provider_language, source_reference, match_status, verification_basis, confidence, verified_by_user_id,
    verified_at, metadata)
select p.id, 'ONE_PIECE_CARD_GAME', 'Bandai Official', 'CARD_PRINTING', p.card_number, '', 'English', null,
       'VERIFIED', 'DETERMINISTIC_EXACT', 1, null, clock_timestamp(),
       jsonb_build_object('source', 'MIGRATION_20261207_ENGLISH_PROMO_PICTURES',
                          'evidence', 'Same number and name; Bandai''s only English printing of this number'))
from tcg.catalogue_products p
where p.language = 'English' and p.identity_key in (
    'card:v1:one_piece_card_game:p-093:promo:en',
    'card:v1:one_piece_card_game:p-152:premium_card_collection_flame_flame_fruit_coliseum:en',
    'card:v1:one_piece_card_game:p-153:premium_card_collection_flame_flame_fruit_coliseum:en',
    'card:v1:one_piece_card_game:p-154:premium_card_collection_flame_flame_fruit_coliseum:en')
on conflict (source_provider, provider_entity_type, provider_id, provider_variant_key, provider_language) do nothing;

commit;
