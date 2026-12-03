-- Put an archived copy back on the pooled (shared) Shopify listing it left.
--
-- A raw card whose link was moved under a pooled listing key
-- ('shopify-pool:<fingerprint>') and later ARCHIVED (Stop selling, refund,
-- return) could never go back on sale: single-copy publication refuses a link
-- that points at a shared product (fail closed) and the pool-join function
-- only accepts a fresh DRAFT link. Sell said "Drop Rate has to put it back on
-- that listing", and nothing did (3 Dec 2026, Monkey.D.Luffy OP05-119 and Uta
-- OP13-023).
--
-- FastAPI (app/shopify_pool_rejoin.py) does the Shopify side: it reads the
-- live members below, raises the shared variant's available stock by exactly
-- one with a compare-and-set write, reactivates a pool product only when it
-- was parked at zero stock with no live copies, and reads everything back.
-- These functions are the matching database side (the relink function also
-- serves an ARCHIVED single-copy link whose own product is gone):
--
--   tcg.shopify_pool_rejoin_context   who is live on the pooled variant now
--                                     (every owner, not just the caller's
--                                     RLS view), so the stock count is exact;
--   tcg.rejoin_shopify_raw_pool_member ARCHIVED -> PUBLISHED on the same
--                                     product/variant/inventory item, only if
--                                     the live members are exactly the ones the
--                                     caller counted and every price agrees;
--   tcg.relink_archived_shopify_link  when the product an ARCHIVED link points
--                                     at no longer exists at Shopify (a pooled
--                                     product, or the copy's own single-copy
--                                     product) and no copy is live on it:
--                                     repoint this copy's link to its own new
--                                     single-copy DRAFT product. A pooled link
--                                     becomes 'inventory:<id>' at priority 1; a
--                                     single-copy link keeps its key.
--
-- Other members' rows are locked and checked, never changed. Physical
-- inventory, owners, costs, orders and settlement are untouched. Every link
-- change is audited with the actor. Same actor rule as the other publication
-- functions (20261128235000): the signed-in user is a platform administrator
-- or an active member of the item's owner, or the exact inventory.approved
-- automation event. No table privilege, RLS policy or existing row changes.
--
-- Dry run (read-only): the copies this unblocks
--   select i.id,i.store_price_minor,l.listing_key,l.shopify_variant_gid
--   from tcg.inventory_items i join tcg.shopify_inventory_links l on l.inventory_id=i.id
--   where i.status='APPROVED' and i.sale_intent='FOR_SALE' and not l.test_mode
--     and l.sync_state='ARCHIVED' and l.listing_key like 'shopify-pool:%';
begin;

create or replace function tcg.shopify_pool_rejoin_actor(
    p_inventory_id uuid,
    p_owner_id uuid,
    p_expected_version integer,
    p_created_by_user_id uuid,
    p_automation_event_id uuid
)
returns text
language plpgsql
stable
security definer
set search_path to 'pg_catalog'
as $function$
begin
    if (p_created_by_user_id is null) = (p_automation_event_id is null) then
        raise exception 'Exactly one Shopify publication actor is required'
            using errcode='23514';
    end if;
    if p_automation_event_id is not null then
        if not exists (
            select 1
            from tcg.automation_events ae
            where ae.id=p_automation_event_id
              and ae.owner_id=p_owner_id
              and ae.event_type='inventory.approved'
              and ae.schema_version=1
              and ae.status='DISPATCHING'
              and ae.aggregate_type='INVENTORY_ITEM'
              and ae.aggregate_id=p_inventory_id::text
              and ae.idempotency_key=(
                  'inventory.approved:' || p_inventory_id::text
                  || ':v' || p_expected_version::text
              )
              and ae.payload->>'inventory_id'=p_inventory_id::text
              and ae.payload->>'status'='APPROVED'
              and ae.payload->>'version'=p_expected_version::text
        ) then
            raise exception 'Automation event does not authorize this inventory publication'
                using errcode='23514';
        end if;
        return 'automation:' || p_automation_event_id::text;
    end if;
    if not tcg.shopify_publication_user_allowed(p_owner_id, p_created_by_user_id) then
        raise exception 'Only the item owner or a platform administrator can publish it'
            using errcode='42501';
    end if;
    return p_created_by_user_id::text;
end;
$function$;

create or replace function tcg.shopify_pool_rejoin_context(
    p_inventory_id uuid,
    p_owner_id uuid,
    p_expected_version integer,
    p_created_by_user_id uuid,
    p_automation_event_id uuid
)
returns jsonb
language plpgsql
stable
security definer
set search_path to 'pg_catalog'
as $function$
declare
    v_link tcg.shopify_inventory_links%rowtype;
begin
    perform tcg.shopify_pool_rejoin_actor(
        p_inventory_id, p_owner_id, p_expected_version,
        p_created_by_user_id, p_automation_event_id);

    select * into v_link
    from tcg.shopify_inventory_links
    where inventory_id=p_inventory_id
      and owner_id=p_owner_id;
    if not found then
        return null;
    end if;

    -- Live members are every non-test PUBLISHED link on the same variant,
    -- whichever owner holds the copy. Only what the stock count and the
    -- shared price need is returned: no owner, cost or order data.
    return jsonb_build_object(
        'link', jsonb_build_object(
            'id', v_link.id,
            'version', v_link.version,
            'sync_state', v_link.sync_state,
            'listing_key', v_link.listing_key,
            'test_mode', v_link.test_mode,
            'shop_domain', v_link.shop_domain,
            'shopify_product_gid', v_link.shopify_product_gid,
            'shopify_variant_gid', v_link.shopify_variant_gid,
            'shopify_inventory_item_gid', v_link.shopify_inventory_item_gid,
            'shopify_location_gid', v_link.shopify_location_gid,
            'shopify_publication_gid', v_link.shopify_publication_gid,
            'sku', v_link.sku,
            'reserved', (v_link.reserved_order_reference is not null
                         or v_link.reserved_line_reference is not null)
        ),
        'members', coalesce((
            select jsonb_agg(jsonb_build_object(
                'link_id', l.id,
                'version', l.version,
                'shopify_product_gid', l.shopify_product_gid,
                'shopify_inventory_item_gid', l.shopify_inventory_item_gid,
                'shopify_location_gid', l.shopify_location_gid,
                'shopify_publication_gid', l.shopify_publication_gid,
                'store_price_minor', i.store_price_minor,
                'sellable', (i.status='APPROVED' and i.sale_intent='FOR_SALE'),
                'reserved', (l.reserved_order_reference is not null
                             or l.reserved_line_reference is not null)
            ) order by l.allocation_priority, l.id)
            from tcg.shopify_inventory_links l
            join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
            where l.shop_domain=v_link.shop_domain
              and l.shopify_variant_gid=v_link.shopify_variant_gid
              and l.sync_state='PUBLISHED'
              and not l.test_mode
              and l.id<>v_link.id
        ), '[]'::jsonb),
        'other_live_on_product', (
            select count(*)
            from tcg.shopify_inventory_links l
            where l.shop_domain=v_link.shop_domain
              and l.shopify_product_gid=v_link.shopify_product_gid
              and l.shopify_variant_gid<>v_link.shopify_variant_gid
              and l.sync_state='PUBLISHED'
              and not l.test_mode
        )
    );
end;
$function$;

create or replace function tcg.rejoin_shopify_raw_pool_member(
    p_inventory_id uuid,
    p_owner_id uuid,
    p_expected_version integer,
    p_created_by_user_id uuid,
    p_automation_event_id uuid,
    p_request_id text,
    p_link_id uuid,
    p_expected_link_version integer,
    p_synced_price_minor bigint,
    p_members jsonb
)
returns jsonb
language plpgsql
security definer
set search_path to 'pg_catalog'
as $function$
declare
    v_item tcg.inventory_items%rowtype;
    v_old tcg.shopify_inventory_links%rowtype;
    v_member tcg.shopify_inventory_links%rowtype;
    v_link tcg.shopify_inventory_links%rowtype;
    v_actor text;
    v_entry jsonb;
    v_expected_ids uuid[] := array[]::uuid[];
    v_live_ids uuid[];
begin
    if jsonb_typeof(p_members) <> 'array' then
        raise exception 'Pool members must be an array' using errcode='22023';
    end if;
    if p_synced_price_minor is null or p_synced_price_minor < 1 then
        raise exception 'Pool price is invalid' using errcode='22023';
    end if;

    select * into v_item
    from tcg.inventory_items
    where id=p_inventory_id
      and owner_id=p_owner_id
    for update;
    if not found then
        raise exception 'Inventory item not found for publication owner'
            using errcode='23503';
    end if;

    v_actor := tcg.shopify_pool_rejoin_actor(
        p_inventory_id, p_owner_id, p_expected_version,
        p_created_by_user_id, p_automation_event_id);

    select * into v_old
    from tcg.shopify_inventory_links
    where id=p_link_id
      and inventory_id=p_inventory_id
      and owner_id=p_owner_id
    for update;
    if not found then
        raise exception 'Shopify link is missing' using errcode='55000';
    end if;
    if v_old.sync_state='PUBLISHED' and v_old.listing_key ~ '^shopify-pool:[0-9a-f]{64}$' then
        -- Idempotent retry after a successful re-join.
        return to_jsonb(v_old);
    end if;

    if v_item.version <> p_expected_version
       or v_item.status <> 'APPROVED'
       or v_item.sale_intent <> 'FOR_SALE'
       or v_item.store_price_minor is distinct from p_synced_price_minor then
        raise exception 'Inventory changed or is no longer publishable'
            using errcode='55000';
    end if;
    if exists (
        select 1 from tcg.listing_inventory_members lim
        where lim.inventory_id=p_inventory_id and lim.state <> 'REMOVED'
    ) then
        raise exception 'Inventory belongs to the marketplace listing system'
            using errcode='55000';
    end if;
    if v_old.version <> p_expected_link_version
       or v_old.sync_state <> 'ARCHIVED'
       or v_old.test_mode
       or v_old.listing_key !~ '^shopify-pool:[0-9a-f]{64}$'
       or v_old.reserved_order_reference is not null
       or v_old.reserved_line_reference is not null then
        raise exception 'Only an archived pooled Shopify link can re-join its pool'
            using errcode='55000';
    end if;

    -- Lock and verify every live member the caller counted.
    for v_entry in select value from jsonb_array_elements(p_members)
    loop
        select * into v_member
        from tcg.shopify_inventory_links
        where id=(v_entry->>'link_id')::uuid
        for update;

        if not found
           or v_member.id = v_old.id
           or v_member.version <> (v_entry->>'version')::integer
           or v_member.sync_state <> 'PUBLISHED'
           or v_member.test_mode
           or v_member.shop_domain <> v_old.shop_domain
           or v_member.shopify_product_gid <> v_old.shopify_product_gid
           or v_member.shopify_variant_gid <> v_old.shopify_variant_gid
           or v_member.shopify_inventory_item_gid <> v_old.shopify_inventory_item_gid
           or v_member.shopify_location_gid <> v_old.shopify_location_gid
           or v_member.shopify_publication_gid <> v_old.shopify_publication_gid
           or v_member.reserved_order_reference is not null
           or v_member.reserved_line_reference is not null then
            raise exception 'Live pool member changed before re-join'
                using errcode='55000';
        end if;
        -- The pool has one price: every live copy must be at the price the
        -- shared variant is being left at.
        if not exists (
            select 1 from tcg.inventory_items i
            where i.id=v_member.inventory_id
              and i.owner_id=v_member.owner_id
              and i.status='APPROVED'
              and i.sale_intent='FOR_SALE'
              and i.store_price_minor=p_synced_price_minor
        ) then
            raise exception 'Live pool member price or state differs'
                using errcode='55000';
        end if;
        v_expected_ids := v_expected_ids || v_member.id;
    end loop;

    -- No live link on the shared variant may be missing from the caller's count.
    select array_agg(id order by id) into v_live_ids
    from tcg.shopify_inventory_links
    where shop_domain=v_old.shop_domain
      and shopify_variant_gid=v_old.shopify_variant_gid
      and sync_state='PUBLISHED'
      and not test_mode
      and id<>v_old.id;

    if v_live_ids is distinct from (
        select array_agg(x order by x) from unnest(v_expected_ids) as x
    ) then
        raise exception 'Live pool membership changed before re-join'
            using errcode='55000';
    end if;

    update tcg.shopify_inventory_links
    set sync_state='PUBLISHED',
        synced_price_minor=p_synced_price_minor,
        last_synced_at=clock_timestamp(),
        version=version+1
    where id=v_old.id
    returning * into v_link;

    insert into tcg.audit_events(
        actor,request_id,action,entity_type,entity_id,old_values,new_values
    ) values (
        v_actor,nullif(btrim(coalesce(p_request_id,'')),''),
        'SHOPIFY_RAW_POOL_MEMBER_REJOINED','SHOPIFY_INVENTORY_LINK',v_link.id,
        to_jsonb(v_old),
        to_jsonb(v_link) || jsonb_build_object('live_members_before', jsonb_array_length(p_members))
    );

    return to_jsonb(v_link);
end;
$function$;

create or replace function tcg.relink_archived_shopify_link(
    p_inventory_id uuid,
    p_owner_id uuid,
    p_expected_version integer,
    p_created_by_user_id uuid,
    p_automation_event_id uuid,
    p_request_id text,
    p_link_id uuid,
    p_expected_link_version integer,
    p_shop_domain text,
    p_shopify_product_gid text,
    p_shopify_variant_gid text,
    p_shopify_inventory_item_gid text,
    p_shopify_location_gid text,
    p_shopify_publication_gid text,
    p_sku text,
    p_synced_price_minor bigint
)
returns jsonb
language plpgsql
security definer
set search_path to 'pg_catalog'
as $function$
declare
    v_item tcg.inventory_items%rowtype;
    v_old tcg.shopify_inventory_links%rowtype;
    v_link tcg.shopify_inventory_links%rowtype;
    v_actor text;
begin
    select * into v_item
    from tcg.inventory_items
    where id=p_inventory_id
      and owner_id=p_owner_id
    for update;
    if not found then
        raise exception 'Inventory item not found for publication owner'
            using errcode='23503';
    end if;
    if v_item.version <> p_expected_version
       or v_item.status <> 'APPROVED'
       or v_item.sale_intent <> 'FOR_SALE' then
        raise exception 'Inventory changed or is no longer publishable'
            using errcode='55000';
    end if;

    v_actor := tcg.shopify_pool_rejoin_actor(
        p_inventory_id, p_owner_id, p_expected_version,
        p_created_by_user_id, p_automation_event_id);

    select * into v_old
    from tcg.shopify_inventory_links
    where id=p_link_id
      and inventory_id=p_inventory_id
      and owner_id=p_owner_id
    for update;
    if not found then
        raise exception 'Shopify link is missing' using errcode='55000';
    end if;
    if v_old.sync_state='DRAFT'
       and v_old.shopify_product_gid=p_shopify_product_gid
       and v_old.shopify_variant_gid=p_shopify_variant_gid
       and v_old.shopify_inventory_item_gid=p_shopify_inventory_item_gid then
        return to_jsonb(v_old);  -- idempotent retry
    end if;
    if v_old.version <> p_expected_link_version
       or v_old.sync_state <> 'ARCHIVED'
       or v_old.test_mode
       or v_old.reserved_order_reference is not null
       or v_old.reserved_line_reference is not null then
        raise exception 'Only an archived Shopify link can be relinked'
            using errcode='55000';
    end if;
    -- The product is gone; any copy still live on it needs a person.
    if exists (
        select 1 from tcg.shopify_inventory_links l
        where l.shop_domain=v_old.shop_domain
          and l.shopify_product_gid=v_old.shopify_product_gid
          and l.sync_state='PUBLISHED'
          and l.id<>v_old.id
    ) then
        raise exception 'Other copies are still live on the pooled product'
            using errcode='55000';
    end if;

    update tcg.shopify_inventory_links
    set listing_key=case when v_old.listing_key ~ '^shopify-pool:[0-9a-f]{64}$'
                         then 'inventory:' || p_inventory_id::text else v_old.listing_key end,
        allocation_priority=case when v_old.listing_key ~ '^shopify-pool:[0-9a-f]{64}$'
                                 then 1 else v_old.allocation_priority end,
        shop_domain=p_shop_domain,
        shopify_product_gid=p_shopify_product_gid,
        shopify_variant_gid=p_shopify_variant_gid,
        shopify_inventory_item_gid=p_shopify_inventory_item_gid,
        shopify_location_gid=p_shopify_location_gid,
        shopify_publication_gid=p_shopify_publication_gid,
        sku=p_sku,
        synced_price_minor=p_synced_price_minor,
        sync_state='DRAFT',
        last_synced_at=clock_timestamp(),
        version=version+1
    where id=v_old.id
    returning * into v_link;

    insert into tcg.audit_events(
        actor,request_id,action,entity_type,entity_id,old_values,new_values
    ) values (
        v_actor,nullif(btrim(coalesce(p_request_id,'')),''),
        case when v_old.listing_key ~ '^shopify-pool:[0-9a-f]{64}$'
             then 'SHOPIFY_RAW_POOL_LINK_DETACHED' else 'SHOPIFY_LINK_RELINKED' end,
        'SHOPIFY_INVENTORY_LINK',v_link.id,
        to_jsonb(v_old),
        to_jsonb(v_link) || jsonb_build_object('reason','REMOTE_PRODUCT_MISSING')
    );

    return to_jsonb(v_link);
end;
$function$;

revoke all on function tcg.shopify_pool_rejoin_actor(uuid,uuid,integer,uuid,uuid) from public;
revoke all on function tcg.shopify_pool_rejoin_actor(uuid,uuid,integer,uuid,uuid)
    from anon, authenticated, service_role;
grant execute on function tcg.shopify_pool_rejoin_actor(uuid,uuid,integer,uuid,uuid) to tcg_api;

revoke all on function tcg.shopify_pool_rejoin_context(uuid,uuid,integer,uuid,uuid) from public;
revoke all on function tcg.shopify_pool_rejoin_context(uuid,uuid,integer,uuid,uuid)
    from anon, authenticated, service_role;
grant execute on function tcg.shopify_pool_rejoin_context(uuid,uuid,integer,uuid,uuid) to tcg_api;

revoke all on function tcg.rejoin_shopify_raw_pool_member(
    uuid,uuid,integer,uuid,uuid,text,uuid,integer,bigint,jsonb) from public;
revoke all on function tcg.rejoin_shopify_raw_pool_member(
    uuid,uuid,integer,uuid,uuid,text,uuid,integer,bigint,jsonb) from anon, authenticated, service_role;
grant execute on function tcg.rejoin_shopify_raw_pool_member(
    uuid,uuid,integer,uuid,uuid,text,uuid,integer,bigint,jsonb) to tcg_api;

revoke all on function tcg.relink_archived_shopify_link(
    uuid,uuid,integer,uuid,uuid,text,uuid,integer,text,text,text,text,text,text,text,bigint) from public;
revoke all on function tcg.relink_archived_shopify_link(
    uuid,uuid,integer,uuid,uuid,text,uuid,integer,text,text,text,text,text,text,text,bigint)
    from anon, authenticated, service_role;
grant execute on function tcg.relink_archived_shopify_link(
    uuid,uuid,integer,uuid,uuid,text,uuid,integer,text,text,text,text,text,text,text,bigint) to tcg_api;

commit;
