-- Remove the 28 stale Trawl sold values on Sunny's stock (12 Dec 2026).
--
-- Owner's delegation (12 Dec, "Can you not automate all of these with whats best?"), lead's choice: remove them now,
-- audited and reversible, instead of letting them lapse 19 Dec - 30 Jan. They are stored per-copy values
-- (inventory_items.market_value_minor and recommended_retail_minor) from the retired Trawl eBay sold feed
-- (pricing snapshot method LIVE_EBAY_MARKET_V1); the main screens already ignore them (TRAWL-28-VALUES-CHECK-2026-12-11),
-- only the "owned value" style sums still read them. Selling prices, listings and payouts are NOT touched.
--
-- Only these 28 copies (all Sunny's, all APPROVED on 12 Dec), and only while each still holds a Trawl value. The
-- pricing snapshots stay as dated history. A fresh database (no such copies) changes nothing.
-- Each copy's before values go to tcg.audit_events (action TRAWL_VALUE_REMOVED, request remove-stale-trawl-values).
--
-- Reverse:
--   update tcg.inventory_items i set market_value_minor=(a.old_values->>'market_value_minor')::bigint,
--          recommended_retail_minor=(a.old_values->>'recommended_retail_minor')::bigint,
--          pricing_updated_at=(a.old_values->>'pricing_updated_at')::timestamptz, version=i.version+1, updated_at=now()
--     from tcg.audit_events a
--    where a.request_id='remove-stale-trawl-values' and a.action='TRAWL_VALUE_REMOVED' and a.entity_id=i.id;
do $$
declare
    v_ids uuid[] := array[
        'ffd574aa-db5d-4777-89d7-5c4a819e3e13','352afee4-c5dc-44d8-91d6-644facf3f8fd','7e40e7c4-ee3e-4fef-9750-0a3a9d95417a',
        'cd3c0581-f875-46d1-9f80-cf0b48b1ff52','e5e7dd22-0c4b-4f64-9a0c-25944d0d3974','3a95e2cd-1878-4121-8435-aa32ba1f8844',
        'e54006dc-3cae-4c5c-991e-2de419a0a3a9','8e7be9dd-e497-49e3-ac2c-0086b25239b4','91eec284-8cae-4772-a810-2d7c13473a2a',
        '1e15d063-4572-426f-a307-2c49d82dea5b','89fbcfc5-b3a0-4239-aedf-629b3988d229','db6b4172-cc14-42de-9f5a-1449e4476536',
        'b9671f4c-cb83-4bfc-a54c-37d6f940e78b','20a184f7-9774-4504-967f-8d7fe5346975','bb1c21da-6ad6-479a-b2f4-9a3e2dac2067',
        '87e77289-76d6-451f-8493-629d21d8ddf7','fe56f38a-df4b-4780-9729-6575195aa01e','f70293d8-755e-4e94-924d-af07987113c7',
        '38d26973-9236-4e82-967e-7453b28f9e08','e9fedf5d-a372-4048-88e1-778f650c2d57','7fb6bdc5-0c44-4161-be8c-beab26b5a54d',
        'a5b25ace-4140-40d4-895e-05b49565b0ec','0094df73-bb12-4baa-84ca-690dd9c04583','88b5e9c8-99ac-4038-b581-082ecaff56d1',
        'de506632-e51d-4175-a4dc-dafed017ce17','1659b44f-1435-4a30-80b9-aa55d698558b','c5a92e5d-da30-42d3-9716-3c89aa20677f',
        '3a6d4a6a-e64d-4aad-9ed7-ac66dda9270f']::uuid[];
    v_targets uuid[];
begin
    select coalesce(array_agg(i.id), '{}') into v_targets
      from tcg.inventory_items i
      join tcg.pricing_snapshots s on s.id = i.latest_pricing_snapshot_id
     where i.id = any(v_ids) and i.market_value_minor is not null
       and s.evidence->>'method' = 'LIVE_EBAY_MARKET_V1';
    if cardinality(v_targets) = 0 then
        return;                                   -- fresh database, or already removed
    end if;
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    select 'migration:20261209200000', 'remove-stale-trawl-values', 'TRAWL_VALUE_REMOVED', 'inventory_item', i.id,
           jsonb_build_object('market_value_minor', i.market_value_minor,
                              'recommended_retail_minor', i.recommended_retail_minor,
                              'pricing_updated_at', i.pricing_updated_at, 'version', i.version),
           jsonb_build_object('market_value_minor', null, 'recommended_retail_minor', null,
                              'reason', 'Retired Trawl eBay sold value removed on the owner''s delegation (12 Dec 2026)')
      from tcg.inventory_items i where i.id = any(v_targets);
    update tcg.inventory_items i
       set market_value_minor = null, recommended_retail_minor = null, pricing_updated_at = null,
           version = i.version + 1, updated_at = clock_timestamp()
     where i.id = any(v_targets);
end
$$;
