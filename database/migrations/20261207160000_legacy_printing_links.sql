-- Standard printing links for 101 held legacy catalogue cards (7 Dec 2026).
--
-- A held card's price, picture and later scans go through its VERIFIED '' printing link. These
-- 101 held cards (made by older imports) had none. A read-only dry run on production (7 Dec)
-- matched each to exactly one card-library printing in its own language; the lead approved the
-- counts and samples:
--   * 50: the card's own VERIFIED legacy link (finish as key) names this printing, and
--     the number and name agree;
--   * 51: exactly one printing has the same number, name (Japanese cards: the library's
--     English twin of the same Bandai id) and rarity. Dragon Ball leaders link their front face.
--     Alternate art links only where exactly one parallel exists. Promo, pre-release, tournament,
--     winner, reprint, anniversary, pack, "Ver." and similar wording is never matched here.
-- Unclear cards (34) and cards with no printing (10) are not linked; they show on the founders'
-- "Needs a printing pick" list. Nothing else changes: no item, catalogue card, price, picture or
-- listing. Each row is checked again here (same language, printing in the library, number
-- agrees, neither the card nor the printing already holds a '' link). The migration refuses
-- unless exactly 101 links are inserted, and writes one audit event.
-- Rollback: delete the mappings whose metadata source is MIGRATION_20261207_LEGACY_PRINTING_LINKS.

begin;

create or replace function tcg.link_legacy_printings(p_expect integer)
returns integer
language plpgsql
security definer
set search_path to ''
as $links$
declare
    v_rows integer;
    v_links integer;
begin
    create temporary table legacy_links(catalogue_id uuid primary key, provider text, system_code text,
                                        language text, provider_id text) on commit drop;
    insert into legacy_links values
        ('b74b0773-da67-4b13-b720-27262d1d58ec'::uuid, 'Bandai Official', 'DRAGON_BALL_SUPER_MASTERS', 'English', '428013:BT13-002.png'),
        ('1b818ca0-c57f-4697-b503-a1b3be435fac'::uuid, 'Bandai Official', 'DRAGON_BALL_SUPER_MASTERS', 'English', '428013:BT13-031.png'),
        ('64a7ae90-c3a3-4917-a2d8-fa55aa0a02e7'::uuid, 'Bandai Official', 'DRAGON_BALL_SUPER_MASTERS', 'English', '428013:BT13-142.png'),
        ('0e3a6c31-4cc1-4581-a047-d3817fb1b609'::uuid, 'Bandai Official', 'DRAGON_BALL_SUPER_MASTERS', 'English', '428024:BT24-079.png'),
        ('daded29d-a521-471b-bce9-3abebaa72aa0'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'EB03-009'),
        ('dde41e60-b222-4655-8106-b970d4912109'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'EB03-020'),
        ('49044e2b-8289-4ddf-ba7f-17c09b6da803'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'EB03-028'),
        ('fb4f0633-f642-4942-928c-83095a9ecf35'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'EB03-030'),
        ('709367ac-32e7-4f7a-b75d-9cd9661b7624'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'EB03-047'),
        ('3e8b038c-72cc-48a0-8eb7-e50c14284c21'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'EB03-049'),
        ('b67b3be6-1455-4210-a7c2-b139840cfa90'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'OP08-118'),
        ('feb94e2a-35a0-45c5-9c28-3386b8be1fab'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'OP09-022_p1'),
        ('d500fa50-b9d8-4caf-a22e-d352489c584d'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'OP12-118'),
        ('40c6585f-0983-4c3a-8b63-e722ee84f446'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'OP13-118'),
        ('caa59038-afb8-48a9-ad38-6ca6bfdcb59a'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'English', 'OP16-041_p1'),
        ('9cf86150-9c50-4655-95ce-a6bf89105931'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'English', 'OP16-055_p1'),
        ('15a75b34-8c4c-4e8a-8ed2-dbb506471438'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'English', 'OP17-063_p1'),
        ('b7da4e7a-3b26-4497-a041-951edc56ac97'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'ST13-003'),
        ('1f0fb367-5003-44eb-a61d-ee78b5e50e29'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'ST14-016'),
        ('c6194d2d-ccb7-4df0-9487-66435c7eb56c'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'ST21-001'),
        ('cd7385a0-54a7-4ecc-a9a8-560dafbef484'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'ST29-014'),
        ('46237f0e-2adc-4007-8945-6ea47fc8a1c5'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-004'),
        ('b7b8a98f-6f8a-478a-83f5-5b69dc9347e6'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-005'),
        ('c7bae02d-407f-47a2-b7a0-ca597f3a7b27'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-009'),
        ('9d3ca129-b785-4824-b6c2-f64e45ebe39e'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-015'),
        ('a9f086f3-46e0-46f7-bb8e-cf99b42b9c61'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-017'),
        ('ae62e9f3-f4bf-449c-983d-47acf12bb090'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-020'),
        ('29fc67b3-c057-4172-acd2-8c5264ad3eca'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-021'),
        ('9158f4f7-3acd-4354-b723-6a60c3201f28'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-026'),
        ('745af892-31f0-444b-8def-d0eb057f74fb'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-029'),
        ('7f12e72a-390d-49a1-9c45-253d4cad96eb'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-030'),
        ('3fda510d-90bb-4e98-acff-2e50b7c60893'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-033'),
        ('fd79b70a-8411-43cf-b924-28fe3d698bfd'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-034'),
        ('9cf14c88-5f63-4bdc-beab-b21c5ccf96bf'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-035'),
        ('e334a0e4-adc7-4c81-b488-913e3723b6ac'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-036_p1'),
        ('7fd7dbe5-0920-4ecf-be3d-a82cb6f721ad'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-041'),
        ('5bc8bb48-4fc2-4055-b6fa-dfce7bb06812'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-046'),
        ('ac07a9e6-c2d4-4668-a362-75b00ce884ff'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-048'),
        ('9821af15-ae45-48ce-bfed-e0c5aa1d530d'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-049'),
        ('35ee8bd5-dbfe-4dd7-a308-6e247571b954'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-050'),
        ('2ae67bce-d092-4b85-880a-18cdfe6cfbf1'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-051'),
        ('2ebdb4cd-83fc-405c-bd29-76d632f38008'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-053'),
        ('5d6407e7-62f5-45da-894a-feeb15dfe663'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-055'),
        ('336ccd82-1836-4bdf-80ad-a8ac8262e83a'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-056'),
        ('c3a232d2-1a4e-49f9-8915-a1be0cd59804'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'EB04-057'),
        ('01bc1d9f-2ce7-4a8a-9ce3-b06e01c7b083'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP02-006'),
        ('150d0b78-b222-42ee-b13d-6eb58436c28f'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP05-007'),
        ('42c4760d-c544-4969-999d-792ff8b3d842'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP05-069'),
        ('a0dce72d-eefe-4a23-86cc-326685117f34'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP05-091'),
        ('a9c4267d-cde9-4755-8401-59807b88eefd'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP06-035'),
        ('d4629efa-982e-4be5-9c45-9941f4267897'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP06-043'),
        ('d49fe53b-06e2-4736-9040-6f0e2f688c73'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP06-107'),
        ('d224051e-a877-4372-862c-428d98e4e4cc'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP06-119'),
        ('7cac5702-3346-4037-9a80-8f9da2053f5a'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP13-027'),
        ('8ec7ada6-2a57-4f6e-b5a1-6a8e0d5182ba'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP13-031'),
        ('d7452e5d-51b5-496c-85f5-9a7e705626c0'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP13-082'),
        ('ad1b1361-992c-4ed8-bf32-1cd6eeeb44ef'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-004'),
        ('517fae08-d146-423f-9a89-af3ee5eaf7e1'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-012'),
        ('d2e76577-785d-48aa-8182-7c6466c0ff0d'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-024'),
        ('7de52869-6d36-4141-a392-13935b851d37'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-025'),
        ('dd424d36-c84b-4990-aeda-2f74acefd83d'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-041'),
        ('6e2ac2da-474b-4530-8836-08e361b2b736'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-052'),
        ('558f9bd5-f6f0-4200-b2fa-c8fcc9cc2963'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-064'),
        ('3432f269-3ddf-4dff-a3e2-1822b5c81452'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-065'),
        ('a2d9668a-6516-4ece-877b-b8cb7b137cc5'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-068'),
        ('38288cb7-d7ab-4485-bbd2-33a7eb7d9774'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-069'),
        ('a9e20e12-5b39-4a37-bd3f-972f9beca5f7'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-075'),
        ('5ae4ec29-0b53-4b7b-be12-5fbbf3a01f6a'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-083'),
        ('9335e2d5-eb37-4b4d-b484-1c0146702bcf'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-086'),
        ('9bd24c4d-f000-4082-8868-37d44f5756aa'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-096'),
        ('00aa09a9-1312-448e-be1e-8eb7f26f87b9'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-098'),
        ('9637f4b8-9cba-46c5-8c0a-0451e5d9acbc'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP14-115'),
        ('5f84aa81-ec55-485c-865c-b0532378393d'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP15-008'),
        ('8df3729e-bc97-44c0-a02b-2300a7ece42d'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-015'),
        ('cff29a28-dd34-4391-92db-775a9abe4e42'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-017'),
        ('0ca2ea1b-3821-4faa-bf29-3194062639be'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-018'),
        ('e11a7363-663c-41d7-9712-4cf312db825f'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-021'),
        ('3b4743df-80b8-4987-832b-423a93ae5f20'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-039'),
        ('37ce3496-ad95-43cc-9034-0ae1e5e9d2b9'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-044'),
        ('4201371d-c22a-4fe4-ae26-05b6935d4ecd'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-049'),
        ('8a828fcd-4423-4e93-92a1-1ddfbce847e8'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-053'),
        ('f600f4c8-1378-4892-adbb-3aa962d5b76d'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-060'),
        ('c16db244-7d28-475d-97db-ce3ae84a34a7'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-064'),
        ('e694f512-b2b7-486b-8f40-d35d9c09a84e'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-070'),
        ('29e6be41-c8a4-407d-a12a-6cfbbfb19ae1'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-071'),
        ('571a041b-1a48-49c4-a72a-b8ac54d2f9b9'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-074'),
        ('6d6cafb4-3fc6-4e5d-b78d-47b7d0296b29'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-076'),
        ('af7edbd6-a01d-49b1-ac05-f1cf7b9e83ac'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-081'),
        ('c6c9cab8-4e0d-44c7-a2fd-ad193b17d7c1'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-087'),
        ('3c1f4f42-44bf-435c-a75d-33107e43c268'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-088'),
        ('9148ae50-e43d-4a05-bfec-4fed82d29193'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-107'),
        ('2c6bd780-9030-47d6-95a1-f1e87cc163fd'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-110'),
        ('dc09f742-7187-4d86-b5eb-0a9c2fd86a68'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-112'),
        ('b041de0c-940e-4911-8e84-3acd76427845'::uuid, 'Bandai Official', 'ONE_PIECE_CARD_GAME', 'Japanese', 'OP16-115'),
        ('f84d322f-bb6c-4cf2-8e44-dbcdd10f2692'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'PRB02-008'),
        ('d3891527-bcb0-49d3-b43b-7a96d6b3b487'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'ST10-010'),
        ('fbe40a8e-bafe-4248-8092-02b929694328'::uuid, 'Punk Records', 'ONE_PIECE_CARD_GAME', 'Japanese', 'ST16-004'),
        ('6836397b-4d19-4af7-a6cf-d21e3913b9ce'::uuid, 'TCGdex', 'POKEMON_TCG', 'Japanese', 'SV3-020'),
        ('ce276087-c5f7-41e4-803c-8d18b8d7db8a'::uuid, 'TCGdex', 'POKEMON_TCG', 'Japanese', 'SV4M-027'),
        ('e2c94a1c-33a0-420a-b0ad-cce197382c33'::uuid, 'TCGdex', 'POKEMON_TCG', 'Japanese', 'SV4a-009'),
        ('a0c86ec0-b498-48ef-9e91-d2fe7cdadda2'::uuid, 'TCGdex', 'POKEMON_TCG', 'Japanese', 'SV8a-054');
    get diagnostics v_rows = row_count;

    if exists (
        select 1 from legacy_links l
        join tcg.catalogue_products p on p.id = l.catalogue_id
        left join tcg.reference_cards r
          on (r.provider, r.system_code, r.language, r.provider_id) = (l.provider, l.system_code, l.language, l.provider_id)
        where p.product_type <> 'CARD' or p.language is distinct from l.language or r.provider_id is null
           or not (r.card_number = p.card_number
                   or (l.system_code = 'POKEMON_TCG'
                       and ltrim(split_part(r.card_number, '/', 1), '0') = ltrim(split_part(p.card_number, '/', 1), '0')
                       and ltrim(split_part(r.card_number, '/', 2), '0') = ltrim(split_part(p.card_number, '/', 2), '0'))))
       or (select count(*) from legacy_links l join tcg.catalogue_products p on p.id = l.catalogue_id) <> v_rows then
        raise exception 'A legacy link no longer matches its card (language, printing or number); nothing changed'
            using errcode = '23514';
    end if;
    if exists (select 1 from legacy_links l join tcg.provider_catalogue_mappings m on m.catalogue_id = l.catalogue_id
                where m.provider_entity_type = 'CARD_PRINTING' and m.provider_variant_key = ''
                  and m.match_status in ('VERIFIED', 'REVIEW'))
       or exists (select 1 from legacy_links l join tcg.provider_catalogue_mappings m
                    on (m.source_provider, m.provider_id, m.provider_language) = (l.provider, l.provider_id, l.language)
                   where m.provider_entity_type = 'CARD_PRINTING' and m.provider_variant_key = '') then
        raise exception 'A card or printing already holds a standard link; nothing changed' using errcode = '23514';
    end if;

    insert into tcg.provider_catalogue_mappings(
        catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
        provider_language, source_reference, match_status, verification_basis, confidence, verified_by_user_id,
        verified_at, metadata)
    select l.catalogue_id, l.system_code, l.provider, 'CARD_PRINTING', l.provider_id, '', l.language, null,
           'VERIFIED', 'DETERMINISTIC_EXACT', 1, null, clock_timestamp(),
           jsonb_build_object('source', 'MIGRATION_20261207_LEGACY_PRINTING_LINKS')
      from legacy_links l
    on conflict (source_provider, provider_entity_type, provider_id, provider_variant_key, provider_language) do nothing;
    get diagnostics v_links = row_count;

    if v_links <> p_expect or v_rows <> p_expect then
        raise exception 'Legacy printing links: % inserted from % rows (expected %); nothing changed',
            v_links, v_rows, p_expect using errcode = '23514';
    end if;

    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values ('migration:20261207160000', null, 'LEGACY_PRINTING_LINKS', 'provider_catalogue_mappings',
            '00000000-0000-0000-0000-000000000000'::uuid, '{}'::jsonb,
            jsonb_build_object('links', v_links,
                               'cards', (select jsonb_agg(jsonb_build_object('catalogue_id', catalogue_id,
                                                 'printing', provider || ':' || provider_id) order by catalogue_id)
                                         from legacy_links)));
    return v_links;
end
$links$;

revoke all on function tcg.link_legacy_printings(integer) from public, anon, authenticated, service_role;

select tcg.link_legacy_printings(101);

drop function tcg.link_legacy_printings(integer);

commit;
