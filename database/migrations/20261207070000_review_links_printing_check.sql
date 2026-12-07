-- 14 held catalogue cards whose library link was left in REVIEW (7 Dec 2026).
--
-- Created on 27 Sep 2026 by the old picture-approval step (media_approval_status PENDING), which the
-- owner dropped on 29 Nov. A REVIEW link blocks every price for the card. Checked row by row on
-- 7 Dec (lead approved):
--
-- VERIFIED (4): Pokemon, Japanese; exact on name, set, number and rarity, the only printing with
--   that identity: SV4a-009 Forretress ex, SV3-020 Eiscue ex, SV4M-027 Iron Hands ex,
--   SV8a-054 Iron Hands ex.
-- REJECTED (9): One Piece, Japanese PRB reprints linked to the ORIGINAL booster printing (wrong
--   printing): OP06-035, OP06-107, OP06-119, OP07-026, OP07-029, OP08-118, OP09-048, OP09-072,
--   ST16-004.
-- New VERIFIED (6): of those 9, the ones with exactly one PRB-02 printing in Punk Records get it:
--   OP06-107_r1, OP07-026_r1, OP07-029_r1, OP08-118_r1, OP09-048_r1, OP09-072_r1.
-- Left for a person (4): Hody Jones OP06-035 (PRB-01: _p2 or _r1), Sanji OP06-119 (PRB-02: _p3 or
--   _r1), Shanks ST16-004 (PRB-02: _p2 or _r1), Tony Tony Chopper P-101 [McDonalds] (P-101 or
--   P-101_p1). They show on the founders' "needs a printing pick" list.
--
-- Refuses unless exactly 4, 9 and 6 rows change. The mappings audit trigger records every row;
-- one audit event records the decision. Nothing is deleted; items, owners and prices are unchanged.
-- Rollback: set the 13 rows back to REVIEW and delete the 6 rows whose
--   metadata->>'source'='MIGRATION_20261207_REVIEW_LINK_CHECK'.

begin;

do $migration$
declare
    verified integer;
    rejected integer;
    added integer;
begin
    update tcg.provider_catalogue_mappings m
       set match_status = 'VERIFIED', verification_basis = 'DETERMINISTIC_EXACT', verified_at = clock_timestamp(),
           version = m.version + 1, updated_at = now(),
           metadata = m.metadata || jsonb_build_object('review_check', 'MIGRATION_20261207_REVIEW_LINK_CHECK',
               'review_result', 'Exact name, set, number and rarity; the only printing with that identity')
     where m.match_status = 'REVIEW' and m.provider_entity_type = 'CARD_PRINTING'
       and m.source_provider = 'TCGdex' and m.provider_language = 'Japanese'
       and (m.catalogue_id, m.provider_id) in (
           ('e2c94a1c-33a0-420a-b0ad-cce197382c33'::uuid, 'SV4a-009'),
           ('6836397b-4d19-4af7-a6cf-d21e3913b9ce'::uuid, 'SV3-020'),
           ('ce276087-c5f7-41e4-803c-8d18b8d7db8a'::uuid, 'SV4M-027'),
           ('a0c86ec0-b498-48ef-9e91-d2fe7cdadda2'::uuid, 'SV8a-054'));
    get diagnostics verified = row_count;

    update tcg.provider_catalogue_mappings m
       set match_status = 'REJECTED', version = m.version + 1, updated_at = now(),
           metadata = m.metadata || jsonb_build_object('review_check', 'MIGRATION_20261207_REVIEW_LINK_CHECK',
               'review_result', 'Catalogue card is the PRB reprint; this is the original booster printing')
     where m.match_status = 'REVIEW' and m.provider_entity_type = 'CARD_PRINTING'
       and m.source_provider = 'Punk Records' and m.provider_language = 'Japanese'
       and (m.catalogue_id, m.provider_id) in (
           ('a9c4267d-cde9-4755-8401-59807b88eefd'::uuid, 'OP06-035'),
           ('ae615511-2295-4eaa-9c8b-a6b1a6dbc5e0'::uuid, 'OP06-107'),
           ('d224051e-a877-4372-862c-428d98e4e4cc'::uuid, 'OP06-119'),
           ('ec4caf49-646a-481e-8b90-3aa995536536'::uuid, 'OP07-026'),
           ('ee05ca1e-688b-4b23-b601-b25d15afb8ed'::uuid, 'OP07-029'),
           ('e5ad73d0-ebb7-413a-a73a-f40fa849ce6e'::uuid, 'OP08-118'),
           ('8d75990b-d844-4378-8560-39ea539fcabc'::uuid, 'OP09-048'),
           ('570795dc-f50e-4a51-acf9-7365cb818b47'::uuid, 'OP09-072'),
           ('fbe40a8e-bafe-4248-8092-02b929694328'::uuid, 'ST16-004'));
    get diagnostics rejected = row_count;

    insert into tcg.provider_catalogue_mappings(
        catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
        provider_language, source_reference, match_status, verification_basis, confidence, verified_by_user_id,
        verified_at, metadata)
    select x.catalogue_id, 'ONE_PIECE_CARD_GAME', 'Punk Records', 'CARD_PRINTING', x.provider_id, '', 'Japanese',
           null, 'VERIFIED', 'DETERMINISTIC_EXACT', 1, null, clock_timestamp(),
           jsonb_build_object('source', 'MIGRATION_20261207_REVIEW_LINK_CHECK',
                              'evidence', 'The only PRB-02 printing of this number in Punk Records')
    from (values
        ('ae615511-2295-4eaa-9c8b-a6b1a6dbc5e0'::uuid, 'OP06-107_r1'),
        ('ec4caf49-646a-481e-8b90-3aa995536536'::uuid, 'OP07-026_r1'),
        ('ee05ca1e-688b-4b23-b601-b25d15afb8ed'::uuid, 'OP07-029_r1'),
        ('e5ad73d0-ebb7-413a-a73a-f40fa849ce6e'::uuid, 'OP08-118_r1'),
        ('8d75990b-d844-4378-8560-39ea539fcabc'::uuid, 'OP09-048_r1'),
        ('570795dc-f50e-4a51-acf9-7365cb818b47'::uuid, 'OP09-072_r1')) as x(catalogue_id, provider_id)
    where exists (select 1 from tcg.reference_cards r
                   where r.provider = 'Punk Records' and r.system_code = 'ONE_PIECE_CARD_GAME'
                     and r.language = 'Japanese' and r.provider_id = x.provider_id)
    on conflict (source_provider, provider_entity_type, provider_id, provider_variant_key, provider_language) do nothing;
    get diagnostics added = row_count;

    if verified <> 4 or rejected <> 9 or added <> 6 then
        raise exception 'REVIEW link check: % verified, % rejected, % added (expected 4, 9, 6); nothing changed',
            verified, rejected, added;
    end if;

    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values ('migration:20261207070000', null, 'REVIEW_LINKS_CHECKED_BY_PRINTING', 'provider_catalogue_mappings',
            '00000000-0000-0000-0000-000000000000'::uuid,
            jsonb_build_object('review_links', 14),
            jsonb_build_object('verified', 4, 'rejected', 9, 'new_verified', 6, 'left_for_a_person', 4,
                               'approved_by', 'lead session 7 Dec 2026 (per-row check)'));
end
$migration$;

commit;
