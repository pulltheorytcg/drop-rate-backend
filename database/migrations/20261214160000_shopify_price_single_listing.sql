-- 14 Dec 2026: a seller's price change is sent to Shopify in the request that saves it.
--
-- tcg.shopify_price_sync_candidates(limit) returns the oldest waiting listings, so with a
-- long queue the listing that was just changed is not in the batch. These two functions
-- work on one listing:
--
-- * tcg.shopify_price_sync_candidate(inventory_id): the same conditions as the batch
--   function for one inventory item, plus why it is not eligible. Read only. Also used
--   immediately before every Shopify price write to check nothing changed meanwhile.
-- * tcg.record_shopify_price_written(...): when Shopify was given a price that is no
--   longer the saved price (a slower writer finished after a newer one), the link records
--   the price Shopify actually holds, so the next pass sends the current price again.
--
-- No table or column changes; no row is changed by applying this file.
-- Rollback: drop both functions (the application then behaves as before them).

begin;

create or replace function tcg.shopify_price_sync_candidate(
  p_inventory_id uuid
)
returns jsonb
language sql
stable
security definer
set search_path=pg_catalog
as $function$
  select to_jsonb(q)
    from (
      select
        sil.id as link_id,
        sil.version as link_version,
        sil.owner_id,
        sil.shopify_product_gid,
        sil.shopify_variant_gid,
        sil.synced_price_minor,
        sil.last_synced_at,
        sil.sync_state,
        (sil.listing_key like 'shopify-pool:%') as pooled,
        (sil.reserved_order_reference is not null
          or sil.reserved_line_reference is not null) as reserved,
        i.id as inventory_id,
        i.version as inventory_version,
        i.catalogue_id,
        i.inventory_code,
        i.store_price_minor,
        (sil.sync_state='PUBLISHED'
          and sil.listing_key not like 'shopify-pool:%'
          and sil.reserved_order_reference is null
          and sil.reserved_line_reference is null
          and i.status='APPROVED'
          and i.sale_intent='FOR_SALE'
          and i.store_price_minor is not null
          and i.store_price_minor <> sil.synced_price_minor) as eligible
      from tcg.shopify_inventory_links sil
      join tcg.inventory_items i on i.id=sil.inventory_id
      where sil.inventory_id=p_inventory_id
        and coalesce(sil.test_mode,false)=false
      order by (sil.sync_state='PUBLISHED') desc,sil.last_synced_at desc nulls last,sil.id
      limit 1
    ) q;
$function$;

revoke all on function tcg.shopify_price_sync_candidate(uuid) from public;
revoke all on function tcg.shopify_price_sync_candidate(uuid)
  from anon,authenticated,service_role,tcg_auditor;
grant execute on function tcg.shopify_price_sync_candidate(uuid) to tcg_api;


create or replace function tcg.record_shopify_price_written(
  p_link_id uuid,
  p_owner_id uuid,
  p_inventory_id uuid,
  p_variant_gid text,
  p_written_price_minor bigint,
  p_request_id text default null
)
returns jsonb
language plpgsql
security definer
set search_path=pg_catalog
as $function$
declare
  v_current record;
  v_updated tcg.shopify_inventory_links%rowtype;
begin
  if p_written_price_minor is null or p_written_price_minor < 100 then
    raise exception 'Shopify written price must be at least 100 minor units'
      using errcode='22023';
  end if;

  select
    sil.version as link_version,
    sil.sync_state,
    sil.test_mode,
    sil.listing_key,
    sil.shopify_variant_gid,
    sil.synced_price_minor,
    i.store_price_minor
  into v_current
  from tcg.shopify_inventory_links sil
  join tcg.inventory_items i on i.id=sil.inventory_id
  where sil.id=p_link_id
    and sil.owner_id=p_owner_id
    and i.id=p_inventory_id
  for update of sil,i;

  if not found
     or v_current.sync_state <> 'PUBLISHED'
     or coalesce(v_current.test_mode,false)
     or v_current.listing_key like 'shopify-pool:%'
     or v_current.shopify_variant_gid is distinct from p_variant_gid then
    return jsonb_build_object('status','IGNORED');
  end if;

  -- Shopify holds the saved price: nothing is out of step because of this write.
  if v_current.store_price_minor is not distinct from p_written_price_minor
     or v_current.synced_price_minor is not distinct from p_written_price_minor then
    return jsonb_build_object('status','CURRENT');
  end if;

  update tcg.shopify_inventory_links
     set synced_price_minor=p_written_price_minor,
         version=version+1
   where id=p_link_id
     and owner_id=p_owner_id
  returning * into v_updated;

  insert into tcg.audit_events(
    actor,request_id,action,entity_type,entity_id,old_values,new_values
  ) values(
    'automation:shopify-product-updates',
    nullif(btrim(coalesce(p_request_id,'')),''),
    'SHOPIFY_PRICE_WRITE_RECORDED',
    'SHOPIFY_INVENTORY_LINK',
    v_updated.id,
    jsonb_build_object(
      'synced_price_minor',v_current.synced_price_minor,
      'version',v_current.link_version
    ),
    jsonb_build_object(
      'synced_price_minor',v_updated.synced_price_minor,
      'version',v_updated.version
    )
  );

  return jsonb_build_object(
    'status','RECORDED',
    'synced_price_minor',v_updated.synced_price_minor,
    'link_version',v_updated.version
  );
end;
$function$;

revoke all on function tcg.record_shopify_price_written(
  uuid,uuid,uuid,text,bigint,text
) from public;
revoke all on function tcg.record_shopify_price_written(
  uuid,uuid,uuid,text,bigint,text
) from anon,authenticated,service_role,tcg_auditor;
grant execute on function tcg.record_shopify_price_written(
  uuid,uuid,uuid,text,bigint,text
) to tcg_api;

commit;
