-- A newly approved raw-card copy joins the one live Shopify offer for the
-- same card, language and condition instead of becoming a duplicate product.
--
-- The FastAPI publication path has already (a) left the new copy's own
-- Shopify product unpublished and archived at quantity 0 and (b) raised the
-- shared offer's quantity by one with a compare-and-set write. This function
-- performs the matching database change in one transaction:
--   * the existing live members move under the deterministic pool listing key
--     and pooled SKU (a no-op when the offer is already pooled), and
--   * the new copy's DRAFT link is repointed to the shared variant and becomes
--     PUBLISHED with the next free allocation priority.
-- Physical inventory rows, owners, costs and order history are never touched.
-- Every link change is audited. The actor is either a platform administrator
-- or the exact inventory.approved automation event, as for single-copy
-- publication (save_shopify_inventory_draft / mark_shopify_inventory_published).

create or replace function tcg.join_shopify_raw_pool_member(
    p_inventory_id uuid,
    p_owner_id uuid,
    p_expected_version integer,
    p_created_by_user_id uuid,
    p_automation_event_id uuid,
    p_request_id text,
    p_listing_key text,
    p_sku text,
    p_synced_price_minor bigint,
    p_shop_domain text,
    p_anchor_product_gid text,
    p_anchor_variant_gid text,
    p_anchor_inventory_item_gid text,
    p_shopify_location_gid text,
    p_shopify_publication_gid text,
    p_members jsonb
)
returns jsonb
language plpgsql
security definer
set search_path to 'pg_catalog'
as $function$
declare
    v_item tcg.inventory_items%rowtype;
    v_new tcg.shopify_inventory_links%rowtype;
    v_member tcg.shopify_inventory_links%rowtype;
    v_link tcg.shopify_inventory_links%rowtype;
    v_actor text;
    v_entry jsonb;
    v_priority integer;
    v_expected_ids uuid[] := array[]::uuid[];
    v_live_ids uuid[];
begin
    if (p_created_by_user_id is null) = (p_automation_event_id is null) then
        raise exception 'Exactly one Shopify publication actor is required'
            using errcode='23514';
    end if;
    if p_listing_key is null or p_listing_key !~ '^shopify-pool:[0-9a-f]{64}$' then
        raise exception 'Raw pool listing key is invalid' using errcode='22023';
    end if;
    if p_sku is null or p_sku !~ '^DRP-[0-9A-F]{20}$' then
        raise exception 'Raw pool SKU is invalid' using errcode='22023';
    end if;
    if jsonb_typeof(p_members) <> 'array' or jsonb_array_length(p_members) < 1 then
        raise exception 'At least one live pool member is required' using errcode='22023';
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
    if v_item.version <> p_expected_version
       or v_item.status <> 'APPROVED'
       or v_item.sale_intent <> 'FOR_SALE' then
        raise exception 'Inventory changed or is no longer publishable'
            using errcode='55000';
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
        v_actor := 'automation:' || p_automation_event_id::text;
    else
        if not exists (
            select 1
            from tcg.owner_memberships om
            where om.user_id=p_created_by_user_id
              and om.owner_id=p_owner_id
              and om.active
              and om.role='PLATFORM_ADMIN'
        ) then
            raise exception 'Platform administrator membership required for manual publication'
                using errcode='42501';
        end if;
        v_actor := p_created_by_user_id::text;
    end if;

    select * into v_new
    from tcg.shopify_inventory_links
    where inventory_id=p_inventory_id
      and owner_id=p_owner_id
    for update;

    if not found then
        raise exception 'Shopify draft link is missing' using errcode='55000';
    end if;
    if v_new.sync_state='PUBLISHED'
       and v_new.listing_key=p_listing_key
       and v_new.shopify_variant_gid=p_anchor_variant_gid then
        -- Idempotent retry after a successful join.
        return to_jsonb(v_new);
    end if;
    if v_new.sync_state <> 'DRAFT' or v_new.test_mode then
        raise exception 'Only a verified non-test Shopify draft can join a pool'
            using errcode='55000';
    end if;
    if v_new.shop_domain <> p_shop_domain then
        raise exception 'Shopify shop changed before pool join' using errcode='55000';
    end if;

    -- Lock and verify every live member the caller saw, in its priority order.
    for v_entry in select value from jsonb_array_elements(p_members)
    loop
        select * into v_member
        from tcg.shopify_inventory_links
        where id=(v_entry->>'link_id')::uuid
        for update;

        if not found
           or v_member.version <> (v_entry->>'version')::integer
           or v_member.sync_state <> 'PUBLISHED'
           or v_member.test_mode
           or v_member.shop_domain <> p_shop_domain
           or v_member.shopify_product_gid <> p_anchor_product_gid
           or v_member.shopify_variant_gid <> p_anchor_variant_gid
           or v_member.shopify_inventory_item_gid <> p_anchor_inventory_item_gid
           or v_member.shopify_location_gid <> p_shopify_location_gid
           or v_member.shopify_publication_gid <> p_shopify_publication_gid
           or v_member.reserved_order_reference is not null
           or v_member.reserved_line_reference is not null then
            raise exception 'Live pool member changed before pool join'
                using errcode='55000';
        end if;
        v_expected_ids := v_expected_ids || v_member.id;
    end loop;

    -- No live link on the shared variant may be missing from the caller's view.
    select array_agg(id order by id) into v_live_ids
    from tcg.shopify_inventory_links
    where shop_domain=p_shop_domain
      and shopify_variant_gid=p_anchor_variant_gid
      and sync_state='PUBLISHED';

    if v_live_ids is distinct from (
        select array_agg(x order by x) from unnest(v_expected_ids) as x
    ) then
        raise exception 'Live pool membership changed before pool join'
            using errcode='55000';
    end if;

    select coalesce(max(allocation_priority),0)::integer into v_priority
    from tcg.shopify_inventory_links
    where shop_domain=p_shop_domain
      and listing_key=p_listing_key;

    -- Existing members adopt the pool identity; current pool members keep
    -- their historical priority.
    for v_entry in select value from jsonb_array_elements(p_members)
    loop
        select * into v_member
        from tcg.shopify_inventory_links
        where id=(v_entry->>'link_id')::uuid;

        if v_member.listing_key=p_listing_key and v_member.sku=p_sku then
            continue;
        end if;

        if v_member.listing_key <> p_listing_key then
            v_priority := v_priority + 1;
        end if;

        update tcg.shopify_inventory_links
        set listing_key=p_listing_key,
            allocation_priority=case
                when listing_key=p_listing_key then allocation_priority
                else v_priority
            end,
            sku=p_sku,
            synced_price_minor=p_synced_price_minor,
            last_synced_at=clock_timestamp(),
            version=version+1
        where id=v_member.id
        returning * into v_link;

        insert into tcg.audit_events(
            actor,request_id,action,entity_type,entity_id,old_values,new_values
        ) values (
            v_actor,nullif(btrim(coalesce(p_request_id,'')),''),
            'SHOPIFY_RAW_POOL_LINK_CONSOLIDATED','SHOPIFY_INVENTORY_LINK',v_link.id,
            to_jsonb(v_member),
            to_jsonb(v_link) || jsonb_build_object('migration','PUBLISH_JOIN_EXISTING_POOL')
        );
    end loop;

    v_priority := v_priority + 1;

    update tcg.shopify_inventory_links
    set listing_key=p_listing_key,
        allocation_priority=v_priority,
        shopify_product_gid=p_anchor_product_gid,
        shopify_variant_gid=p_anchor_variant_gid,
        shopify_inventory_item_gid=p_anchor_inventory_item_gid,
        shopify_location_gid=p_shopify_location_gid,
        shopify_publication_gid=p_shopify_publication_gid,
        sku=p_sku,
        synced_price_minor=p_synced_price_minor,
        sync_state='PUBLISHED',
        last_synced_at=clock_timestamp(),
        version=version+1
    where id=v_new.id
    returning * into v_link;

    insert into tcg.audit_events(
        actor,request_id,action,entity_type,entity_id,old_values,new_values
    ) values (
        v_actor,nullif(btrim(coalesce(p_request_id,'')),''),
        'SHOPIFY_RAW_POOL_MEMBER_JOINED','SHOPIFY_INVENTORY_LINK',v_link.id,
        to_jsonb(v_new),to_jsonb(v_link)
    );

    return to_jsonb(v_link);
end;
$function$;

revoke all on function tcg.join_shopify_raw_pool_member(
    uuid,uuid,integer,uuid,uuid,text,text,text,bigint,text,text,text,text,text,text,jsonb
) from public;
revoke all on function tcg.join_shopify_raw_pool_member(
    uuid,uuid,integer,uuid,uuid,text,text,text,bigint,text,text,text,text,text,text,jsonb
) from anon, authenticated, service_role;
grant execute on function tcg.join_shopify_raw_pool_member(
    uuid,uuid,integer,uuid,uuid,text,text,text,bigint,text,text,text,text,text,text,jsonb
) to tcg_api;
