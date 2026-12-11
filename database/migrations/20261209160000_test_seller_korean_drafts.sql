-- Four test-seller draft copies of Korean Ninja Spinner cards: language Korean (owner's yes, 11 Dec 2026).
--
-- The owner confirmed these Ninja Spinner (/083) cards are Korean; the bench offered only Japanese printings.
-- This corrects ONLY the four DRAFT copies held by the test seller account, whose language is "Unknown":
--   c0fecf59-69a2-42d0-aad6-2df99f7e0d5a  Kakuna 002/083
--   4f9b239d-5505-46f7-9d83-9f1340641965  Baltoy 046/083
--   01cb3d2e-2722-49b3-b6ca-26fdaf792d73  Goomy 064/083
--   8bc146f9-e63e-43bc-9afc-47a97c42bc67  Tauros 067/083
-- Their catalogue rows are NOT changed here (other copies of those rows are on sale today; a Korean catalogue
-- row would put them in a state the Korean guard forbids). Owner, status and sale intent are not changed; the
-- Korean guard (20261207140000) keeps the copies unsellable and unpriced (their prices are already empty).
--
-- Before values: one tcg.audit_events row per copy (action LANGUAGE_CORRECTION, old_values.language), and the
-- inventory_audit trigger records each row before and after.
-- Reverse (only these four, only while they are still Korean):
--   update tcg.inventory_items set language='Unknown', version=version+1, updated_at=clock_timestamp()
--    where id in ('c0fecf59-69a2-42d0-aad6-2df99f7e0d5a','4f9b239d-5505-46f7-9d83-9f1340641965',
--                 '01cb3d2e-2722-49b3-b6ca-26fdaf792d73','8bc146f9-e63e-43bc-9afc-47a97c42bc67')
--      and language='Korean';
begin;

-- A database without these rows (a fresh test database) changes nothing; production must have all four in the
-- expected state, or nothing changes and the migration stops.
do $$
begin
    if not exists (select 1 from tcg.inventory_items
                    where id in ('c0fecf59-69a2-42d0-aad6-2df99f7e0d5a','4f9b239d-5505-46f7-9d83-9f1340641965',
                                 '01cb3d2e-2722-49b3-b6ca-26fdaf792d73','8bc146f9-e63e-43bc-9afc-47a97c42bc67')) then
        return;
    end if;
    if (select count(*) from tcg.inventory_items
         where id in ('c0fecf59-69a2-42d0-aad6-2df99f7e0d5a','4f9b239d-5505-46f7-9d83-9f1340641965',
                      '01cb3d2e-2722-49b3-b6ca-26fdaf792d73','8bc146f9-e63e-43bc-9afc-47a97c42bc67')
           and owner_id = 'e6e1c6d9-4ebf-4491-abff-d17f95a8110e'
           and status = 'DRAFT' and sale_intent <> 'FOR_SALE'
           and coalesce(nullif(btrim(language), ''), 'Unknown') = 'Unknown') <> 4 then
        raise exception 'The four test-seller drafts are not in the expected state: nothing changed';
    end if;
end;
$$;

insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
select 'migration:20261209160000', 'korean-test-seller-drafts', 'LANGUAGE_CORRECTION', 'inventory_item', i.id,
       jsonb_build_object('language', i.language, 'version', i.version),
       jsonb_build_object('language', 'Korean', 'reason', 'Owner confirmed Korean Ninja Spinner cards, 11 Dec 2026')
  from tcg.inventory_items i
 where i.id in ('c0fecf59-69a2-42d0-aad6-2df99f7e0d5a','4f9b239d-5505-46f7-9d83-9f1340641965',
                '01cb3d2e-2722-49b3-b6ca-26fdaf792d73','8bc146f9-e63e-43bc-9afc-47a97c42bc67');

update tcg.inventory_items
   set language = 'Korean', version = version + 1, updated_at = clock_timestamp()
 where id in ('c0fecf59-69a2-42d0-aad6-2df99f7e0d5a','4f9b239d-5505-46f7-9d83-9f1340641965',
              '01cb3d2e-2722-49b3-b6ca-26fdaf792d73','8bc146f9-e63e-43bc-9afc-47a97c42bc67')
   and owner_id = 'e6e1c6d9-4ebf-4491-abff-d17f95a8110e';

commit;
