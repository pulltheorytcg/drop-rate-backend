-- Listing text in English (owner decision 15 Dec 2026: "Yes, English titles").
--
-- tcg.shopify_publication_context gives the publish / relist path its item. It now also carries
-- "library": the row's one verified library printing and what the English-name lookups need
-- (backend/app/listing_names.LIBRARY_SQL, kept equal by tests/test_listing_names.py). Python turns it
-- into the English card name, set name and printed number (listing_names.english_names); the
-- language is still stated from the copy's own language. Until this is applied the publish path
-- builds text exactly as before (no "library" key); afterwards a product changes only when it is next
-- published, relisted or deliberately re-synced. Everything else in the function is unchanged.

create or replace function tcg.shopify_publication_context(p_inventory_id uuid, p_owner_id uuid)
returns jsonb
language sql
stable
security definer
set search_path to 'pg_catalog'
as $function$
    select case
        when i.id is null then null
        else jsonb_build_object(
            'item',
            to_jsonb(i)
            || jsonb_build_object(
                'product_type', p.product_type,
                'game', p.game,
                'name', p.name,
                'set_name', p.set_name,
                'card_number', p.card_number,
                'variant', p.variant,
                'rarity', p.rarity,
                'catalogue_language', p.language,
                'registered_location_id', sl.id,
                'registered_location_active', sl.active,
                'owner_type', o.owner_type,
                'library', (select jsonb_build_object(
    'provider', rc.provider, 'system_code', rc.system_code, 'language', rc.language,
    'provider_id', rc.provider_id, 'name', rc.name, 'card_number', rc.card_number, 'set_id', rc.set_id,
    'set_name', rs.name,
    'english_same_id', case when rc.language <> 'English' and rc.system_code <> 'POKEMON_TCG' then (
        select jsonb_agg(distinct en.name)
          from (select distinct provider from tcg.reference_sets
                 where system_code = rc.system_code and language = 'English') pv
          join tcg.reference_cards en on en.provider = pv.provider and en.system_code = rc.system_code
           and en.language = 'English' and en.provider_id = rc.provider_id) end,
    'english_twins', case when rc.language <> 'English'
        and rc.system_code in ('ONE_PIECE_CARD_GAME','DRAGON_BALL_SUPER_FUSION_WORLD') then (
        select jsonb_agg(distinct jsonb_build_object('name', e.name, 'set_name', es.name))
          from tcg.reference_cards e
          join tcg.reference_sets es using (provider, system_code, language, set_id)
         where e.system_code = rc.system_code and e.language = 'English'
           and e.number_key = rc.number_key and e.card_number = rc.card_number) end)
  from tcg.provider_catalogue_mappings m
  join tcg.reference_cards rc on (rc.provider, rc.system_code, rc.language, rc.provider_id)
     = (m.source_provider, m.system_code, m.provider_language, m.provider_id)
  left join tcg.reference_sets rs on (rs.provider, rs.system_code, rs.language, rs.set_id)
     = (rc.provider, rc.system_code, rc.language, rc.set_id)
 where m.catalogue_id = p.id and m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
   and m.provider_variant_key = ''
   and (select count(*) from tcg.provider_catalogue_mappings m2
         where m2.catalogue_id = p.id and m2.provider_entity_type = 'CARD_PRINTING'
           and m2.match_status = 'VERIFIED' and m2.provider_variant_key = '') = 1)
            ),
            'existing_link', (
                select to_jsonb(l)
                from tcg.shopify_inventory_links l
                where l.inventory_id=i.id
                limit 1
            ),
            'pooled_membership', (
                select to_jsonb(lim)
                from tcg.listing_inventory_members lim
                where lim.inventory_id=i.id
                  and lim.state <> 'REMOVED'
                order by lim.created_at, lim.id
                limit 1
            ),
            'media_assets', coalesce((
                select jsonb_agg(to_jsonb(ma) order by ma.scope,ma.side,ma.created_at,ma.id)
                from tcg.media_assets ma
                where ma.approval_status='APPROVED'
                  and ma.rights_status='VERIFIED'
                  and ma.shopify_file_status='READY'
                  and (
                    (ma.scope='INVENTORY_ITEM' and ma.inventory_id=i.id)
                    or
                    (ma.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT') and ma.catalogue_id=i.catalogue_id)
                  )
            ), '[]'::jsonb),
            'shipping_profiles', coalesce((
                select jsonb_agg(to_jsonb(sp) order by sp.profile_key)
                from tcg.shopify_shipping_profiles sp
                where sp.owner_id=i.owner_id
                  and sp.active
            ), '[]'::jsonb)
        )
    end
    from tcg.inventory_items i
    join tcg.catalogue_products p on p.id=i.catalogue_id
    join tcg.owners o on o.id=i.owner_id and o.active
    left join tcg.storage_locations sl on sl.id=i.storage_location_id
    where i.id=p_inventory_id
      and i.owner_id=p_owner_id
    limit 1
$function$;

revoke all on function tcg.shopify_publication_context(uuid,uuid) from public;
revoke all on function tcg.shopify_publication_context(uuid,uuid) from anon, authenticated, service_role;
grant execute on function tcg.shopify_publication_context(uuid,uuid) to tcg_api;
