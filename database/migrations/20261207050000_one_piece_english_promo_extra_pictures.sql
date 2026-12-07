-- 26 English One Piece promo printings that only Bandai's English pictures show (7 Dec 2026).
--
-- Follow-up to 20261207040000. Bandai's English site holds the official English picture for these
-- printings, but its English card list and Punk Records leave them out, so the card library had no
-- row for them (a card of one of these printings could not be matched to its own picture). Checked
-- on 7 Dec 2026: each picture is English and shows the same card name as its base number's English
-- library row (an _pN or _rN of a P-number is the same card with another treatment), and the name
-- here is that base row's name. Every base number had an English name, so none was skipped.
--
-- Added as provider "Bandai Official", English, set 569901 "Promotion card" (the set the English
-- promos source uses), rarity "P" as on Bandai's list, detail_level OFFICIAL_PICTURE_ONLY. Library
-- rows only: no catalogue row is linked or changed, nothing is deleted.
--
-- Rollback (only while nothing links to them):
--   delete from tcg.reference_cards where provider='Bandai Official' and system_code='ONE_PIECE_CARD_GAME'
--     and language='English' and evidence->>'source'='MIGRATION_20261207_ENGLISH_PROMO_EXTRA_PICTURES';

begin;

do $guard$
begin
    if not exists (select 1 from tcg.reference_sets
                    where provider = 'Bandai Official' and system_code = 'ONE_PIECE_CARD_GAME'
                      and language = 'English' and set_id = '569901') then
        raise exception 'English promo extra pictures: the 569901 English set is missing; nothing changed';
    end if;
end
$guard$;

insert into tcg.reference_cards(provider, system_code, language, provider_id, set_id, name, card_number,
                                number_key, finish, rarity, image_url, source_url, evidence)
select 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'English', e.id, '569901', e.name, split_part(e.id, '_', 1),
       'P:' || ltrim(substr(split_part(e.id, '_', 1), 3), '0'), null, 'P',
       'https://en.onepiece-cardgame.com/images/cardlist/card/' || e.id || '.png',
       'https://en.onepiece-cardgame.com/images/cardlist/card/' || e.id || '.png',
       jsonb_build_object('printing_id', e.id, 'detail_level', 'OFFICIAL_PICTURE_ONLY',
                          'source', 'MIGRATION_20261207_ENGLISH_PROMO_EXTRA_PICTURES',
                          'name_from', 'English library row of ' || split_part(e.id, '_', 1),
                          'verification_basis', 'Bandai''s official English picture, same name as the base number; not on Bandai''s English card list (checked 7 Dec 2026)')
from (values
    ('P-014_p1', 'Koby'), ('P-029_p1', 'Bartolomeo'), ('P-029_p2', 'Bartolomeo'),
    ('P-030_p1', 'Jinbe'), ('P-030_p2', 'Jinbe'), ('P-030_p3', 'Jinbe'),
    ('P-041_p2', 'Monkey.D.Luffy'), ('P-047_p1', 'Monkey.D.Luffy'), ('P-048_p1', 'Arlong'),
    ('P-049_p1', 'Usopp'), ('P-050_p1', 'Sanji'), ('P-051_p1', 'Shanks'),
    ('P-052_p1', 'Dracule Mihawk'), ('P-053_p1', 'Nami'), ('P-053_p4', 'Nami'),
    ('P-055_p1', 'Monkey.D.Luffy'), ('P-055_p4', 'Monkey.D.Luffy'), ('P-056_p1', 'Roronoa Zoro'),
    ('P-061_p1', 'Monkey.D.Luffy'), ('P-073_p1', 'Sabo'), ('P-074_p1', 'Portgas.D.Ace'),
    ('P-075_p1', 'Monkey.D.Luffy'), ('P-090_r1', 'Charlotte Smoothie'), ('P-101_r1', 'Tony Tony.Chopper'),
    ('P-105_r1', 'Sabo'), ('P-111_p2', 'Nico Robin')
) as e(id, name)
where exists (select 1 from tcg.reference_cards b
               where b.system_code = 'ONE_PIECE_CARD_GAME' and b.language = 'English'
                 and b.provider_id = split_part(e.id, '_', 1) and b.name = e.name)
on conflict (provider, system_code, language, provider_id) do nothing;

commit;
