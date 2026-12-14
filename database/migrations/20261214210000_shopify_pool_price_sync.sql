-- 14 Dec 2026: the shared price of a pooled Shopify listing follows its copies' Store Price.
--
-- A pooled listing (listing_key 'shopify-pool:...') is one Shopify product and variant
-- shared by several physical copies. Shopify holds one price for it; every per-copy price
-- path skips pooled listings on purpose. These two functions are the listing-level path
-- (rule in docs/PRICING_RULES.md, "Pooled listings: one shared price"):
--
-- * tcg.shopify_pool_price_plan(listing_keys): read only. One row per pooled listing that
--   is live, with its copies in sale order and a status. A listing may change price only
--   when every live copy is approved for sale, has a Store Price, and all Store Prices are
--   the same (that is also the price of the copy that sells next). Copies that disagree are
--   HELD, never averaged, never split here.
-- * tcg.record_shopify_pool_price(...): after Shopify read back a written price, every live
--   copy of the listing records what Shopify now holds. SYNCED when the copies are exactly
--   the ones planned (same link and inventory versions) and all carry that Store Price;
--   otherwise RECORDED (Shopify's price is still recorded truthfully; the next pass re-plans).
--
-- Neither function computes a price: the only price ever written is an owner-set Store Price.
-- No table or column changes; no row is changed by applying this file.
-- Rollback: drop both functions (pooled listings then keep their price, as before).

begin;

create or replace function tcg.shopify_pool_price_plan(
  p_listing_keys text[] default null
)
returns jsonb
language sql
stable
security definer
set search_path=pg_catalog
as $function$
  with live as (
    select
      sil.listing_key,
      sil.id as link_id,
      sil.version as link_version,
      sil.shopify_product_gid,
      sil.shopify_variant_gid,
      sil.synced_price_minor,
      sil.allocation_priority,
      sil.linked_at,
      (sil.reserved_order_reference is not null
        or sil.reserved_line_reference is not null) as reserved,
      i.id as inventory_id,
      i.version as inventory_version,
      i.inventory_code,
      i.status as inventory_status,
      i.sale_intent,
      i.store_price_minor,
      o.id as owner_id,
      o.owner_type,
      o.display_name as owner_name
    from tcg.shopify_inventory_links sil
    join tcg.inventory_items i on i.id=sil.inventory_id
    join tcg.owners o on o.id=sil.owner_id
    where sil.listing_key like 'shopify-pool:%'
      and sil.sync_state='PUBLISHED'
      and coalesce(sil.test_mode,false)=false
      and sil.sold_at is null
      and (p_listing_keys is null or sil.listing_key=any(p_listing_keys))
  ),
  pools as (
    select
      listing_key,
      count(*) as copies,
      count(distinct owner_id) as owners,
      count(distinct shopify_variant_gid) as variants,
      count(distinct shopify_product_gid) as products,
      min(shopify_variant_gid) as variant_gid,
      min(shopify_product_gid) as product_gid,
      count(*) filter (where store_price_minor is null) as missing_price,
      count(distinct store_price_minor) as store_prices,
      min(store_price_minor) as min_store,
      count(distinct synced_price_minor) as synced_prices,
      min(synced_price_minor) as synced_min,
      bool_or(reserved) as reserved,
      bool_and(inventory_status='APPROVED' and sale_intent='FOR_SALE') as all_for_sale,
      -- First listed sells first (owner rule of 4 Dec 2026): the same order the order
      -- allocation uses (allocation_priority, linked_at, inventory id).
      (array_agg(store_price_minor
         order by allocation_priority,linked_at,inventory_id))[1] as next_price,
      jsonb_agg(jsonb_build_object(
        'link_id',link_id,
        'link_version',link_version,
        'inventory_id',inventory_id,
        'inventory_version',inventory_version,
        'inventory_code',inventory_code,
        'owner_id',owner_id,
        'owner_type',owner_type,
        'owner_name',owner_name,
        'store_price_minor',store_price_minor,
        'synced_price_minor',synced_price_minor,
        'allocation_priority',allocation_priority,
        'reserved',reserved
      ) order by allocation_priority,linked_at,inventory_id) as members
    from live
    group by listing_key
  ),
  judged as (
    select
      p.*,
      case
        when p.variants<>1 or p.products<>1 then 'HELD_SEVERAL_VARIANTS'
        when p.missing_price>0 then 'HELD_NO_STORE_PRICE'
        when not p.all_for_sale then 'HELD_NOT_FOR_SALE'
        when p.store_prices>1 then 'HELD_PRICES_DISAGREE'
        when p.min_store<100 then 'HELD_BELOW_FLOOR'
        when p.synced_prices=1 and p.synced_min=p.min_store then 'IN_STEP'
        when p.reserved then 'WAIT_RESERVED'
        else 'READY'
      end as status
    from pools p
  )
  select coalesce(jsonb_agg(jsonb_build_object(
      'listing_key',listing_key,
      'shopify_product_gid',product_gid,
      'shopify_variant_gid',variant_gid,
      'copies',copies,
      'owners',owners,
      'recorded_price_minor',case when synced_prices=1 then synced_min end,
      'target_price_minor',case when status in ('READY','WAIT_RESERVED','IN_STEP')
                                then next_price end,
      'status',status,
      'members',members
    ) order by listing_key),'[]'::jsonb)
  from judged;
$function$;

revoke all on function tcg.shopify_pool_price_plan(text[]) from public;
revoke all on function tcg.shopify_pool_price_plan(text[])
  from anon,authenticated,service_role,tcg_auditor;
grant execute on function tcg.shopify_pool_price_plan(text[]) to tcg_api;


create or replace function tcg.record_shopify_pool_price(
  p_listing_key text,
  p_variant_gid text,
  p_planned_members jsonb,
  p_written_price_minor bigint,
  p_request_id text default null
)
returns jsonb
language plpgsql
security definer
set search_path=pg_catalog
as $function$
declare
  v_live jsonb;
  v_planned jsonb;
  v_variants integer;
  v_all_priced boolean;
  v_status text;
  v_changed integer;
  v_first uuid;
begin
  if p_written_price_minor is null or p_written_price_minor < 100 then
    raise exception 'Shopify written price must be at least 100 minor units'
      using errcode='22023';
  end if;
  if p_listing_key is null or p_listing_key not like 'shopify-pool:%' then
    raise exception 'A pooled listing key is required' using errcode='22023';
  end if;

  -- Lock every live copy of this listing (links and items) so no price, sale or
  -- membership change interleaves with the record.
  perform 1
    from tcg.shopify_inventory_links sil
    join tcg.inventory_items i on i.id=sil.inventory_id
   where sil.listing_key=p_listing_key
     and sil.sync_state='PUBLISHED'
     and coalesce(sil.test_mode,false)=false
     and sil.sold_at is null
   order by sil.id
   for update of sil,i;

  select
    coalesce(jsonb_agg(jsonb_build_object(
      'link_id',sil.id,'link_version',sil.version,
      'inventory_id',i.id,'inventory_version',i.version
    ) order by sil.id),'[]'::jsonb),
    count(distinct sil.shopify_variant_gid),
    coalesce(bool_and(i.store_price_minor is not distinct from p_written_price_minor),false),
    min(sil.id::text)::uuid
  into v_live,v_variants,v_all_priced,v_first
  from tcg.shopify_inventory_links sil
  join tcg.inventory_items i on i.id=sil.inventory_id
  where sil.listing_key=p_listing_key
    and sil.sync_state='PUBLISHED'
    and coalesce(sil.test_mode,false)=false
    and sil.sold_at is null;

  if v_live='[]'::jsonb or v_variants<>1 or not exists(
    select 1 from tcg.shopify_inventory_links sil
     where sil.listing_key=p_listing_key and sil.sync_state='PUBLISHED'
       and coalesce(sil.test_mode,false)=false and sil.sold_at is null
       and sil.shopify_variant_gid=p_variant_gid
  ) then
    return jsonb_build_object('status','IGNORED');
  end if;

  select coalesce(jsonb_agg(jsonb_build_object(
      'link_id',(m->>'link_id')::uuid,'link_version',(m->>'link_version')::integer,
      'inventory_id',(m->>'inventory_id')::uuid,'inventory_version',(m->>'inventory_version')::integer
    ) order by (m->>'link_id')::uuid),'[]'::jsonb)
  into v_planned
  from jsonb_array_elements(coalesce(p_planned_members,'[]'::jsonb)) m;

  v_status := case when v_live=v_planned and v_all_priced then 'SYNCED' else 'RECORDED' end;

  -- Shopify now holds p_written_price_minor for the whole listing: every live copy
  -- records that, whatever happened meanwhile, so the next pass compares truthfully.
  with changed as (
    update tcg.shopify_inventory_links sil
       set synced_price_minor=p_written_price_minor,
           last_synced_at=clock_timestamp(),
           version=sil.version+1
     where sil.listing_key=p_listing_key
       and sil.sync_state='PUBLISHED'
       and coalesce(sil.test_mode,false)=false
       and sil.sold_at is null
       and sil.synced_price_minor is distinct from p_written_price_minor
    returning 1
  )
  select count(*) into v_changed from changed;

  if v_changed>0 then
    insert into tcg.audit_events(
      actor,request_id,action,entity_type,entity_id,old_values,new_values
    ) values(
      'automation:shopify-pool-price-sync',
      nullif(btrim(coalesce(p_request_id,'')),''),
      case when v_status='SYNCED' then 'SHOPIFY_POOL_PRICE_SYNCED'
           else 'SHOPIFY_POOL_PRICE_WRITE_RECORDED' end,
      'SHOPIFY_INVENTORY_LINK',
      v_first,
      jsonb_build_object('listing_key',p_listing_key,'copies',v_live),
      jsonb_build_object('listing_key',p_listing_key,'variant_gid',p_variant_gid,
                         'synced_price_minor',p_written_price_minor,
                         'copies_changed',v_changed)
    );
  end if;

  return jsonb_build_object(
    'status',v_status,
    'synced_price_minor',p_written_price_minor,
    'copies_changed',v_changed
  );
end;
$function$;

revoke all on function tcg.record_shopify_pool_price(text,text,jsonb,bigint,text) from public;
revoke all on function tcg.record_shopify_pool_price(text,text,jsonb,bigint,text)
  from anon,authenticated,service_role,tcg_auditor;
grant execute on function tcg.record_shopify_pool_price(text,text,jsonb,bigint,text) to tcg_api;

commit;
