-- TCGdex Pokemon references filled from the TCGCSV catalogue export
-- (backend/app/tcgcsv_pokemon_artwork.py) point at TCGplayer's product
-- picture host. The private R2 reference worker must be able to record its
-- cached copy so the app serves our copy rather than hotlinking TCGplayer.
-- Adds exactly one URL shape (the product-picture path) for TCGdex Pokemon
-- only; every previously permitted host and the exact reference/source pair
-- check are unchanged. Permissions, RLS mode and existing rows stay unchanged.

alter policy reference_image_mirrors_insert on tcg.reference_image_mirrors
    to tcg_api with check (exists (
        select 1 from tcg.reference_cards r
        where (r.provider,r.system_code,r.language,r.provider_id)=
              (reference_image_mirrors.provider,reference_image_mirrors.system_code,
               reference_image_mirrors.language,reference_image_mirrors.provider_id)
          and r.image_url=reference_image_mirrors.source_url
          and ((r.provider='TCGdex' and r.system_code='POKEMON_TCG'
                and (split_part(reference_image_mirrors.source_url,'/',3)='assets.tcgdex.net'
                  or reference_image_mirrors.source_url ~ '^https://cardtrader[.]com/uploads/blueprints/image/[0-9]+/[A-Za-z0-9_.()-]+[.](png|webp|jpg|jpeg)$'
                  or (r.language='Japanese' and reference_image_mirrors.source_url ~ '^https://www[.]pokemon-card[.]com/assets/images/card_images/large/[A-Za-z0-9_-]+/[0-9]{6,8}_[A-Za-z0-9_-]+[.](jpg|png)$')
                  or reference_image_mirrors.source_url ~ '^https://tcgplayer-cdn[.]tcgplayer[.]com/product/[1-9][0-9]{0,9}_(200w|400w|in_1000x1000)[.]jpg$'))
            or (r.provider='Naruto Card Game Archive'
                and ((r.system_code='NARUTO_BANDAI_LEGACY'
                      and reference_image_mirrors.source_url ~ '^https://narutocardgame[.]gg/images/classic/[A-Za-z0-9_.-]+[.](png|webp|jpg|jpeg)$')
                  or (r.system_code='NARUTO_KAYOU'
                      and reference_image_mirrors.source_url ~ '^https://narutocardgame[.]gg/images/kayou/[A-Za-z0-9_.-]+[.](png|webp|jpg|jpeg)$')))
            or (r.provider='Bandai Official'
                and r.system_code in ('DRAGON_BALL_SUPER_MASTERS','DRAGON_BALL_SUPER_FUSION_WORLD')
                and split_part(reference_image_mirrors.source_url,'/',3)='www.dbs-cardgame.com')
            or (r.provider in ('Punk Records','Bandai Official')
                and r.system_code='ONE_PIECE_CARD_GAME'
                and split_part(reference_image_mirrors.source_url,'/',3) in
                    ('en.onepiece-cardgame.com','www.onepiece-cardgame.com')))
    ));

alter policy reference_image_mirrors_update on tcg.reference_image_mirrors
    to tcg_api using (true)
    with check (exists (
        select 1 from tcg.reference_cards r
        where (r.provider,r.system_code,r.language,r.provider_id)=
              (reference_image_mirrors.provider,reference_image_mirrors.system_code,
               reference_image_mirrors.language,reference_image_mirrors.provider_id)
          and r.image_url=reference_image_mirrors.source_url
          and ((r.provider='TCGdex' and r.system_code='POKEMON_TCG'
                and (split_part(reference_image_mirrors.source_url,'/',3)='assets.tcgdex.net'
                  or reference_image_mirrors.source_url ~ '^https://cardtrader[.]com/uploads/blueprints/image/[0-9]+/[A-Za-z0-9_.()-]+[.](png|webp|jpg|jpeg)$'
                  or (r.language='Japanese' and reference_image_mirrors.source_url ~ '^https://www[.]pokemon-card[.]com/assets/images/card_images/large/[A-Za-z0-9_-]+/[0-9]{6,8}_[A-Za-z0-9_-]+[.](jpg|png)$')
                  or reference_image_mirrors.source_url ~ '^https://tcgplayer-cdn[.]tcgplayer[.]com/product/[1-9][0-9]{0,9}_(200w|400w|in_1000x1000)[.]jpg$'))
            or (r.provider='Naruto Card Game Archive'
                and ((r.system_code='NARUTO_BANDAI_LEGACY'
                      and reference_image_mirrors.source_url ~ '^https://narutocardgame[.]gg/images/classic/[A-Za-z0-9_.-]+[.](png|webp|jpg|jpeg)$')
                  or (r.system_code='NARUTO_KAYOU'
                      and reference_image_mirrors.source_url ~ '^https://narutocardgame[.]gg/images/kayou/[A-Za-z0-9_.-]+[.](png|webp|jpg|jpeg)$')))
            or (r.provider='Bandai Official'
                and r.system_code in ('DRAGON_BALL_SUPER_MASTERS','DRAGON_BALL_SUPER_FUSION_WORLD')
                and split_part(reference_image_mirrors.source_url,'/',3)='www.dbs-cardgame.com')
            or (r.provider in ('Punk Records','Bandai Official')
                and r.system_code='ONE_PIECE_CARD_GAME'
                and split_part(reference_image_mirrors.source_url,'/',3) in
                    ('en.onepiece-cardgame.com','www.onepiece-cardgame.com')))
    ));
