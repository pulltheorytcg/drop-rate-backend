-- Sellers publish their own approved items.
--
-- Until now a signed-in publisher had to be a platform administrator
-- (20261010153600), so a seller pressing "List on Shopify" always failed and
-- the pool-join function (20261128200000) only accepted an administrator who
-- was a member of the item's own owner. One shared rule now applies to all
-- three publication functions: the claimed user must be the signed-in user
-- (tcg.current_user_id) AND either a platform administrator or an active
-- member of the exact owner of the item being published.
--
-- Unchanged: the item must still be APPROVED and FOR_SALE at the expected
-- version, the owner/item match is still exact, automation events are
-- unchanged, and every link change is still audited with the actor. No table
-- privileges, RLS policies or existing rows change.
begin;

create or replace function tcg.shopify_publication_user_allowed(
    p_owner_id uuid,
    p_user_id uuid
)
returns boolean
language sql
stable
security definer
set search_path to 'pg_catalog'
as $function$
    -- coalesce: a NULL (no signed-in user) must mean "not allowed", never
    -- "unknown", because callers test it with IF NOT.
    select coalesce(
       p_user_id is not null
       and p_owner_id is not null
       and tcg.current_user_id() is not null
       and p_user_id = tcg.current_user_id()
       and (
           tcg.is_platform_admin()
           or exists (
               select 1
               from tcg.owner_memberships om
               where om.user_id = p_user_id
                 and om.owner_id = p_owner_id
                 and om.active
                 and om.role in ('OWNER', 'PLATFORM_ADMIN')
           )
       ),
       false
    );
$function$;

revoke all on function tcg.shopify_publication_user_allowed(uuid, uuid) from public;
revoke all on function tcg.shopify_publication_user_allowed(uuid, uuid) from anon, authenticated, service_role;
grant execute on function tcg.shopify_publication_user_allowed(uuid, uuid) to tcg_api;

CREATE OR REPLACE FUNCTION tcg.save_shopify_inventory_draft(p_inventory_id uuid, p_owner_id uuid, p_expected_version integer, p_created_by_user_id uuid, p_automation_event_id uuid, p_request_id text, p_listing_key text, p_shop_domain text, p_shopify_product_gid text, p_shopify_variant_gid text, p_shopify_inventory_item_gid text, p_shopify_location_gid text, p_shopify_publication_gid text, p_sku text, p_synced_price_minor bigint, p_test_mode boolean)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
declare
    v_item tcg.inventory_items%rowtype;
    v_existing tcg.shopify_inventory_links%rowtype;
    v_link tcg.shopify_inventory_links%rowtype;
    v_actor text;
begin
    if (p_created_by_user_id is null) = (p_automation_event_id is null) then
        raise exception 'Exactly one Shopify publication actor is required'
            using errcode='23514';
    end if;

    select * into v_item
    from tcg.inventory_items
    where id=p_inventory_id
      and owner_id=p_owner_id;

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
        -- The signed-in user publishes: a platform administrator for any
        -- owner, or an active member of the exact owner of this item.
        if not tcg.shopify_publication_user_allowed(p_owner_id, p_created_by_user_id) then
            raise exception 'Only the item owner or a platform administrator can publish it'
                using errcode='42501';
        end if;
        v_actor := p_created_by_user_id::text;
    end if;

    select * into v_existing
    from tcg.shopify_inventory_links
    where inventory_id=p_inventory_id
    for update;

    if found then
        if v_existing.sync_state='SOLD' then
            raise exception 'Sold Shopify inventory cannot be relisted'
                using errcode='55000';
        end if;
        if v_existing.shopify_product_gid <> p_shopify_product_gid
           or v_existing.shopify_variant_gid <> p_shopify_variant_gid
           or v_existing.shopify_inventory_item_gid <> p_shopify_inventory_item_gid then
            raise exception 'Existing Shopify link remote identity changed'
                using errcode='55000';
        end if;
        if v_existing.sync_state='PUBLISHED' then
            return to_jsonb(v_existing);
        end if;
        if v_existing.sync_state not in ('DRAFT','ARCHIVED','ERROR') then
            raise exception 'Shopify inventory link is not relistable'
                using errcode='55000';
        end if;

        update tcg.shopify_inventory_links
        set sync_state='DRAFT',
            shop_domain=p_shop_domain,
            shopify_location_gid=p_shopify_location_gid,
            shopify_publication_gid=p_shopify_publication_gid,
            sku=p_sku,
            synced_price_minor=p_synced_price_minor,
            test_mode=p_test_mode,
            last_synced_at=clock_timestamp(),
            version=version+1
        where id=v_existing.id
        returning * into v_link;

        insert into tcg.audit_events(
            actor,request_id,action,entity_type,entity_id,old_values,new_values
        ) values (
            v_actor,nullif(btrim(coalesce(p_request_id,'')),''),
            'SHOPIFY_LINK_DRAFT_REFRESHED','SHOPIFY_INVENTORY_LINK',v_link.id,
            to_jsonb(v_existing),to_jsonb(v_link)
        );
        return to_jsonb(v_link);
    end if;

    insert into tcg.shopify_inventory_links(
        inventory_id,owner_id,created_by_user_id,created_by_automation_event_id,
        listing_key,allocation_priority,shop_domain,shopify_product_gid,
        shopify_variant_gid,shopify_inventory_item_gid,shopify_location_gid,
        shopify_publication_gid,sku,sync_state,test_mode,synced_price_minor
    ) values (
        p_inventory_id,p_owner_id,p_created_by_user_id,p_automation_event_id,
        p_listing_key,1,p_shop_domain,p_shopify_product_gid,
        p_shopify_variant_gid,p_shopify_inventory_item_gid,p_shopify_location_gid,
        p_shopify_publication_gid,p_sku,'DRAFT',p_test_mode,p_synced_price_minor
    )
    returning * into v_link;

    insert into tcg.audit_events(
        actor,request_id,action,entity_type,entity_id,old_values,new_values
    ) values (
        v_actor,nullif(btrim(coalesce(p_request_id,'')),''),
        'SHOPIFY_LINK_DRAFTED','SHOPIFY_INVENTORY_LINK',v_link.id,
        null,to_jsonb(v_link)
    );
    return to_jsonb(v_link);
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.mark_shopify_inventory_published(p_inventory_id uuid, p_owner_id uuid, p_expected_version integer, p_created_by_user_id uuid, p_automation_event_id uuid, p_request_id text, p_shopify_product_gid text, p_shopify_variant_gid text, p_shopify_inventory_item_gid text, p_synced_price_minor bigint, p_test_mode boolean)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
declare
    v_item tcg.inventory_items%rowtype;
    v_existing tcg.shopify_inventory_links%rowtype;
    v_link tcg.shopify_inventory_links%rowtype;
    v_actor text;
begin
    if (p_created_by_user_id is null) = (p_automation_event_id is null) then
        raise exception 'Exactly one Shopify publication actor is required'
            using errcode='23514';
    end if;

    select * into v_item
    from tcg.inventory_items
    where id=p_inventory_id
      and owner_id=p_owner_id;

    if not found then
        raise exception 'Inventory item not found for publication owner'
            using errcode='23503';
    end if;
    if v_item.version <> p_expected_version
       or v_item.status <> 'APPROVED'
       or v_item.sale_intent <> 'FOR_SALE' then
        raise exception 'Inventory changed while Shopify publication was in progress'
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
        -- The signed-in user publishes: a platform administrator for any
        -- owner, or an active member of the exact owner of this item.
        if not tcg.shopify_publication_user_allowed(p_owner_id, p_created_by_user_id) then
            raise exception 'Only the item owner or a platform administrator can publish it'
                using errcode='42501';
        end if;
        v_actor := p_created_by_user_id::text;
    end if;

    select * into v_existing
    from tcg.shopify_inventory_links
    where inventory_id=p_inventory_id
      and owner_id=p_owner_id
    for update;

    if not found then
        raise exception 'Shopify draft link is missing'
            using errcode='55000';
    end if;
    if v_existing.shopify_product_gid <> p_shopify_product_gid
       or v_existing.shopify_variant_gid <> p_shopify_variant_gid
       or v_existing.shopify_inventory_item_gid <> p_shopify_inventory_item_gid then
        raise exception 'Shopify remote identity changed before publication finalization'
            using errcode='55000';
    end if;
    if v_existing.sync_state='PUBLISHED' then
        return to_jsonb(v_existing);
    end if;
    if v_existing.sync_state <> 'DRAFT' then
        raise exception 'Only a verified Shopify draft can be published'
            using errcode='55000';
    end if;

    update tcg.shopify_inventory_links
    set sync_state='PUBLISHED',
        synced_price_minor=p_synced_price_minor,
        test_mode=p_test_mode,
        last_synced_at=clock_timestamp(),
        version=version+1
    where id=v_existing.id
    returning * into v_link;

    insert into tcg.audit_events(
        actor,request_id,action,entity_type,entity_id,old_values,new_values
    ) values (
        v_actor,nullif(btrim(coalesce(p_request_id,'')),''),
        'SHOPIFY_LINK_PUBLISHED','SHOPIFY_INVENTORY_LINK',v_link.id,
        to_jsonb(v_existing),to_jsonb(v_link)
    );
    return to_jsonb(v_link);
end;
$function$;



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
        -- The signed-in user publishes: a platform administrator for any
        -- owner, or an active member of the exact owner of this item.
        if not tcg.shopify_publication_user_allowed(p_owner_id, p_created_by_user_id) then
            raise exception 'Only the item owner or a platform administrator can publish it'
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

commit;
