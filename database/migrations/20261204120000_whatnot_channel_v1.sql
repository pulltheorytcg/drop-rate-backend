-- Whatnot sales channel v1 (docs/WHATNOT_CHANNEL.md). Additive: three new
-- tables and four backend-only functions, modelled on the eBay channel
-- (20260926144848, 20261002031000, 20261030233511, 20261129210000).
--
-- Two existing objects are widened, nothing is narrowed:
--   * tcg.orders.source also accepts 'WHATNOT';
--   * tcg.record_ebay_channel_result also accepts the withdrawal reason
--     'WHATNOT_SOLD' (the card is SOLD), so a Whatnot sale ends the eBay
--     listing through the same function a Shopify sale uses.
-- No existing row is changed. RLS stays forced; anon/authenticated get nothing.
--
-- Rollback: drop the four whatnot functions and three whatnot tables (they are
-- only written while TCG_WHATNOT_* switches are on), re-run
-- record_ebay_channel_result from 20261129210000_ebay_owner_ended_withdrawal.sql,
-- and restore orders_source_check to ('MANUAL','SHOPIFY','EBAY') once no
-- WHATNOT order exists.

begin;

set local lock_timeout = '5s';

-- One physical item <-> one Whatnot product with one variant and quantity 1.
create table tcg.whatnot_inventory_links (
    id uuid primary key default gen_random_uuid(),
    inventory_id uuid not null unique references tcg.inventory_items(id),
    owner_id uuid not null references tcg.owners(id),
    created_by_user_id uuid not null references auth.users(id),
    -- The Drop Rate inventory code: the same SKU Shopify and eBay carry.
    sku text not null unique check (btrim(sku) <> '' and length(sku) <= 50),
    whatnot_product_id text unique check (whatnot_product_id ~ '^[1-9][0-9]{0,18}$'),
    whatnot_variant_id text unique check (whatnot_variant_id ~ '^[1-9][0-9]{0,18}$'),
    state text not null default 'DRAFT'
        check (state in ('DRAFT','PUBLISHING','LIVE','WITHDRAWN','SOLD','ERROR')),
    listed_price_minor bigint not null check (listed_price_minor >= 100),
    currency text not null default 'GBP' check (currency='GBP'),
    markup_bps integer not null default 0 check (markup_bps between 0 and 10000),
    inventory_version_snapshot integer not null check (inventory_version_snapshot >= 1),
    -- The quantity Drop Rate last set on Whatnot and read back (0 or 1).
    last_synced_quantity integer check (last_synced_quantity between 0 and 1),
    withdrawal_reason text,
    last_error_code text,
    published_at timestamptz,
    withdrawn_at timestamptz,
    sold_at timestamptz,
    last_verified_at timestamptz,
    version integer not null default 1 check (version >= 1),
    created_at timestamptz not null default clock_timestamp(),
    updated_at timestamptz not null default clock_timestamp(),
    check (state <> 'LIVE' or (whatnot_product_id is not null and whatnot_variant_id is not null))
);

create index whatnot_inventory_links_owner_state_idx
    on tcg.whatnot_inventory_links(owner_id,state,updated_at desc);
create index whatnot_inventory_links_created_by_idx
    on tcg.whatnot_inventory_links(created_by_user_id);

alter table tcg.whatnot_inventory_links enable row level security;
alter table tcg.whatnot_inventory_links force row level security;

create policy whatnot_inventory_links_postgres
    on tcg.whatnot_inventory_links for all to postgres
    using (true) with check (true);
create policy whatnot_inventory_links_api_read
    on tcg.whatnot_inventory_links for select to tcg_api
    using (true);
create policy whatnot_inventory_links_api_insert
    on tcg.whatnot_inventory_links for insert to tcg_api
    with check (owner_id in (select id from tcg.owners));
create policy whatnot_inventory_links_api_update
    on tcg.whatnot_inventory_links for update to tcg_api
    using (owner_id in (select id from tcg.owners))
    with check (owner_id in (select id from tcg.owners));

revoke all on table tcg.whatnot_inventory_links from public, anon, authenticated;
grant select,insert,update on table tcg.whatnot_inventory_links to tcg_api;
revoke delete on table tcg.whatnot_inventory_links from tcg_api;

create function tcg.guard_whatnot_inventory_link_identity()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    if old.inventory_id is distinct from new.inventory_id
       or old.owner_id is distinct from new.owner_id
       or old.sku is distinct from new.sku
       or (old.whatnot_product_id is not null
           and old.whatnot_product_id is distinct from new.whatnot_product_id)
       or (old.whatnot_variant_id is not null
           and old.whatnot_variant_id is distinct from new.whatnot_variant_id) then
        raise exception 'Whatnot inventory link identity is immutable once set'
            using errcode='23514';
    end if;
    return new;
end;
$$;
revoke all on function tcg.guard_whatnot_inventory_link_identity() from public, anon, authenticated;

create trigger whatnot_inventory_link_identity_guard
    before update of inventory_id,owner_id,sku,whatnot_product_id,whatnot_variant_id
    on tcg.whatnot_inventory_links
    for each row execute function tcg.guard_whatnot_inventory_link_identity();

create function tcg.audit_whatnot_inventory_link_change()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    insert into tcg.audit_events(
        actor,request_id,action,entity_type,entity_id,old_values,new_values
    ) values(
        coalesce(nullif(pg_catalog.current_setting('tcg.user_id',true),''),session_user::text),
        nullif(pg_catalog.current_setting('tcg.request_id',true),''),
        tg_op,
        tg_table_name,
        case when tg_op='DELETE' then old.id else new.id end,
        case when tg_op='INSERT' then null else pg_catalog.to_jsonb(old) end,
        case when tg_op='DELETE' then null else pg_catalog.to_jsonb(new) end
    );
    return null;
end;
$$;
revoke all on function tcg.audit_whatnot_inventory_link_change() from public, anon, authenticated;

create trigger whatnot_inventory_links_audit
    after insert or update or delete on tcg.whatnot_inventory_links
    for each row execute function tcg.audit_whatnot_inventory_link_change();

-- Order -> Order item -> Inventory id -> Owner for a Whatnot sale. Written only
-- by tcg.record_whatnot_order below, from immutable links.
create table tcg.whatnot_order_item_links (
    id uuid primary key default gen_random_uuid(),
    order_id uuid not null references tcg.orders(id),
    order_item_id uuid not null unique references tcg.order_items(id),
    inventory_id uuid not null references tcg.inventory_items(id),
    owner_id uuid not null references tcg.owners(id),
    created_by_user_id uuid not null references auth.users(id),
    whatnot_order_id text not null check (whatnot_order_id ~ '^[1-9][0-9]{0,18}$'),
    whatnot_order_item_id text not null check (whatnot_order_item_id ~ '^[1-9][0-9]{0,18}$'),
    whatnot_product_id text not null check (whatnot_product_id ~ '^[1-9][0-9]{0,18}$'),
    created_at timestamptz not null default clock_timestamp(),
    unique(whatnot_order_id,whatnot_order_item_id)
);

create index whatnot_order_item_links_owner_idx
    on tcg.whatnot_order_item_links(owner_id,created_at desc);
create index whatnot_order_item_links_order_idx
    on tcg.whatnot_order_item_links(order_id);
create index whatnot_order_item_links_inventory_idx
    on tcg.whatnot_order_item_links(inventory_id);
create index whatnot_order_item_links_created_by_idx
    on tcg.whatnot_order_item_links(created_by_user_id);

alter table tcg.whatnot_order_item_links enable row level security;
alter table tcg.whatnot_order_item_links force row level security;

create policy whatnot_order_item_links_postgres
    on tcg.whatnot_order_item_links for all to postgres
    using (true) with check (true);
create policy whatnot_order_item_links_api_read
    on tcg.whatnot_order_item_links for select to tcg_api
    using (true);
create policy whatnot_order_item_links_api_insert
    on tcg.whatnot_order_item_links for insert to tcg_api
    with check (owner_id in (select id from tcg.owners));

revoke all on table tcg.whatnot_order_item_links from public, anon, authenticated;
grant select,insert on table tcg.whatnot_order_item_links to tcg_api;
revoke update,delete on table tcg.whatnot_order_item_links from tcg_api;

-- One row per signature-verified Whatnot webhook delivery, keyed by Whatnot's
-- own event id (the ``webhook-id`` header; retries send the same id). Only
-- verified deliveries are ever stored; no payload or buyer data is kept.
create table tcg.whatnot_webhook_events (
    webhook_id text primary key check (btrim(webhook_id) <> '' and length(webhook_id) <= 200),
    topic text not null check (btrim(topic) <> '' and length(topic) <= 100),
    whatnot_order_id text check (whatnot_order_id ~ '^[1-9][0-9]{0,18}$'),
    seller_id text not null check (btrim(seller_id) <> '' and length(seller_id) <= 40),
    payload_sha256 text not null check (payload_sha256 ~ '^[0-9a-f]{64}$'),
    signature_verified boolean not null check (signature_verified),
    status text not null default 'RECEIVED'
        check (status in ('RECEIVED','PROCESSED','FAILED','IGNORED')),
    attempts integer not null default 0 check (attempts >= 0),
    last_error_code text,
    event_at timestamptz,
    received_at timestamptz not null default clock_timestamp(),
    processed_at timestamptz
);

create index whatnot_webhook_events_order_idx
    on tcg.whatnot_webhook_events(whatnot_order_id,received_at desc);
create index whatnot_webhook_events_status_idx
    on tcg.whatnot_webhook_events(status,received_at desc);

alter table tcg.whatnot_webhook_events enable row level security;
alter table tcg.whatnot_webhook_events force row level security;

create policy whatnot_webhook_events_postgres
    on tcg.whatnot_webhook_events for all to postgres
    using (true) with check (true);
create policy whatnot_webhook_events_api_read
    on tcg.whatnot_webhook_events for select to tcg_api
    using (true);
create policy whatnot_webhook_events_api_insert
    on tcg.whatnot_webhook_events for insert to tcg_api
    with check (true);
create policy whatnot_webhook_events_api_update
    on tcg.whatnot_webhook_events for update to tcg_api
    using (true) with check (true);

revoke all on table tcg.whatnot_webhook_events from public, anon, authenticated;
grant select,insert,update on table tcg.whatnot_webhook_events to tcg_api;
revoke delete on table tcg.whatnot_webhook_events from tcg_api;

alter table tcg.orders
    drop constraint orders_source_check,
    add constraint orders_source_check
        check (source in ('MANUAL','SHOPIFY','EBAY','WHATNOT'));

-- Backend-only recording of an order read back from Whatnot's API after a
-- signature-verified webhook (or the reconciliation poll). Ownership comes
-- from the immutable link for the exact Whatnot product, never from a title or
-- from anything the caller supplies. All lines commit together or not at all.
create function tcg.record_whatnot_order(
  p_order_reference text, p_placed_at timestamptz, p_lines jsonb
) returns jsonb language plpgsql security definer set search_path=pg_catalog
as $function$
declare
  v_order_id uuid;
  v_item_id uuid;
  v_link record;
  v_line record;
  v_count integer;
  v_ids jsonb;
begin
  if p_order_reference is null or p_order_reference !~ '^[1-9][0-9]{0,18}$'
     or p_placed_at is null or jsonb_typeof(p_lines) is distinct from 'array'
     or jsonb_array_length(p_lines) not between 1 and 200 then
    raise exception 'Invalid Whatnot order envelope' using errcode='23514';
  end if;
  select count(*) into v_count from jsonb_to_recordset(p_lines)
    as x(product_id text,order_item_id text,sale_price_minor bigint)
    where product_id is null or product_id !~ '^[1-9][0-9]{0,18}$'
      or order_item_id is null or order_item_id !~ '^[1-9][0-9]{0,18}$'
      or sale_price_minor is null or sale_price_minor<1;
  if v_count>0 or
     (select count(distinct x->>'product_id') from jsonb_array_elements(p_lines) x) <> jsonb_array_length(p_lines) or
     (select count(distinct x->>'order_item_id') from jsonb_array_elements(p_lines) x) <> jsonb_array_length(p_lines) then
    raise exception 'Invalid or duplicate Whatnot lines' using errcode='23514';
  end if;
  perform pg_advisory_xact_lock(hashtextextended('whatnot-order:'||p_order_reference,0));
  select id into v_order_id from tcg.orders where source='WHATNOT' and source_reference=p_order_reference;
  if found then
    select coalesce(jsonb_agg(inventory_id order by id),'[]'::jsonb) into v_ids
      from tcg.order_items where order_id=v_order_id;
    return jsonb_build_object('action','ORDER_ALREADY_RECORDED','order_id',v_order_id,'inventory_ids',v_ids);
  end if;
  -- Lock every physical unit in a consistent order before touching money or stock.
  v_count := 0;
  for v_link in
    select l.id,l.inventory_id,i.status,i.sale_intent,l.state
    from tcg.whatnot_inventory_links l
    join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
    join tcg.owners o on o.id=l.owner_id and o.active
    where l.whatnot_product_id in (select x->>'product_id' from jsonb_array_elements(p_lines) x)
    order by i.id for update of l,i
  loop
    v_count := v_count+1;
    if v_link.status<>'APPROVED' or v_link.sale_intent<>'FOR_SALE' or v_link.state not in ('LIVE','PUBLISHING') then
      return jsonb_build_object('action','CHANNEL_CONFLICT','link_id',v_link.id,
        'state',case when v_link.sale_intent<>'FOR_SALE' then 'PERSONAL_COLLECTION'
                     when v_link.status<>'APPROVED' then v_link.status else 'NOT_LISTED' end);
    end if;
  end loop;
  if v_count<>jsonb_array_length(p_lines) then
    raise exception 'Whatnot order contains a product Drop Rate does not manage' using errcode='23514';
  end if;

  perform set_config('tcg.request_id','whatnot:'||p_order_reference,true);
  insert into tcg.orders(source,source_reference,order_number,currency,status,placed_at)
    values('WHATNOT',p_order_reference,p_order_reference,'GBP','PAID',p_placed_at) returning id into v_order_id;
  v_ids := '[]'::jsonb;
  for v_line in select * from jsonb_to_recordset(p_lines)
      as x(product_id text,order_item_id text,sale_price_minor bigint)
  loop
    select l.*,i.acquisition_cost_minor into strict v_link
      from tcg.whatnot_inventory_links l join tcg.inventory_items i on i.id=l.inventory_id
      where l.whatnot_product_id=v_line.product_id;
    update tcg.inventory_items set status='SOLD',version=version+1,updated_at=clock_timestamp()
      where id=v_link.inventory_id;
    insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,discount_minor,cost_basis_minor,sold_at)
      values(v_order_id,v_link.inventory_id,v_link.owner_id,v_line.sale_price_minor,0,v_link.acquisition_cost_minor,p_placed_at)
      returning id into v_item_id;
    insert into tcg.whatnot_order_item_links(order_id,order_item_id,inventory_id,owner_id,created_by_user_id,
        whatnot_order_id,whatnot_order_item_id,whatnot_product_id)
      values(v_order_id,v_item_id,v_link.inventory_id,v_link.owner_id,v_link.created_by_user_id,
        p_order_reference,v_line.order_item_id,v_line.product_id);
    -- Existing database triggers snapshot each owner's commission and append it.
    -- No SHIPPING_REVENUE: the buyer's postage is paid to Whatnot for its label.
    insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,currency,funds_status,source_key)
      values(v_link.owner_id,v_order_id,v_item_id,'SALE_REVENUE',v_line.sale_price_minor,'GBP','PENDING',
        'whatnot:'||p_order_reference||':'||v_line.order_item_id||':sale');
    update tcg.whatnot_inventory_links set state='SOLD',sold_at=clock_timestamp(),last_verified_at=clock_timestamp(),
      last_synced_quantity=0,last_error_code=null,version=version+1,updated_at=clock_timestamp() where id=v_link.id;
    update tcg.shopify_inventory_links set sync_state='SOLD',sold_at=coalesce(sold_at,clock_timestamp()),
      version=version+1,last_synced_at=clock_timestamp()
      where inventory_id=v_link.inventory_id and sync_state in ('DRAFT','PUBLISHED','ERROR');
    v_ids := v_ids || jsonb_build_array(v_link.inventory_id);
  end loop;
  insert into tcg.audit_events(actor,request_id,action,entity_type,entity_id,new_values)
    values('system:whatnot','whatnot:'||p_order_reference,'WHATNOT_ORDER_RECORDED','ORDER',v_order_id,
      jsonb_build_object('inventory_ids',v_ids,'source_reference',p_order_reference));
  return jsonb_build_object('action','WHATNOT_ORDER_RECORDED','order_id',v_order_id,'inventory_ids',v_ids);
end
$function$;

-- The price Drop Rate would list this card at on Whatnot today.
create function tcg.whatnot_listing_price(p_store_price_minor bigint, p_markup_bps integer) returns bigint
language sql immutable set search_path=pg_catalog as $function$
  select greatest(100,(p_store_price_minor*(10000+p_markup_bps)+5000)/10000);
$function$;

-- Record what was done (and read back) on Whatnot for one link, only if the
-- link has not moved on and the physical item's state justifies it.
create function tcg.record_whatnot_channel_result(
 p_link uuid,p_version integer,p_state text,p_reason text,p_error text
) returns boolean language plpgsql security definer set search_path=pg_catalog,tcg as $function$
declare
 link tcg.whatnot_inventory_links%rowtype;
 item tcg.inventory_items%rowtype;
begin
 select * into link from tcg.whatnot_inventory_links where id=p_link for update;
 if not found or link.version<>p_version or link.state='SOLD' then return false; end if;
 select * into strict item from tcg.inventory_items where id=link.inventory_id and owner_id=link.owner_id;
 if p_state='WITHDRAWN' then
   if (link.state in ('LIVE','ERROR','PUBLISHING') and
     ((p_reason='PERSONAL_COLLECTION' and item.sale_intent='PERSONAL_COLLECTION')
      or (p_reason='SHOPIFY_RESERVED' and item.status='RESERVED')
      or (p_reason in ('SHOPIFY_SOLD','EBAY_SOLD') and item.status='SOLD')
      or (p_reason='NOT_FOR_SALE' and (item.status<>'APPROVED' or item.sale_intent<>'FOR_SALE'))
      or p_reason='OWNER_ENDED')) is not true then return false; end if;
 elsif p_state='LIVE' then
   -- Only a listing held for an unpaid Shopify order comes back by itself,
   -- and only if the card is for sale again at the price it was listed at.
   if (link.state='WITHDRAWN' and link.withdrawal_reason='SHOPIFY_RESERVED'
       and link.whatnot_product_id is not null and link.whatnot_variant_id is not null
       and item.status='APPROVED' and item.sale_intent='FOR_SALE' and item.identity_confirmed
       and item.store_price_minor>=100
       and link.listed_price_minor=tcg.whatnot_listing_price(item.store_price_minor,link.markup_bps)
       and exists(select 1 from tcg.owners o where o.id=item.owner_id and o.active)) is not true
     then return false; end if;
 elsif p_state='ERROR' then
   if link.state not in ('PUBLISHING','LIVE','WITHDRAWN','ERROR') or nullif(btrim(p_error),'') is null
     then return false; end if;
 else
   raise exception 'Unsupported Whatnot channel transition' using errcode='23514';
 end if;
 update tcg.whatnot_inventory_links set state=p_state,
   withdrawal_reason=case when p_state='WITHDRAWN' then p_reason when p_state='LIVE' then null else withdrawal_reason end,
   withdrawn_at=case when p_state='WITHDRAWN' then clock_timestamp() when p_state='LIVE' then null else withdrawn_at end,
   last_synced_quantity=case when p_state='WITHDRAWN' then 0 when p_state='LIVE' then 1 else last_synced_quantity end,
   last_verified_at=case when p_state in ('WITHDRAWN','LIVE') then clock_timestamp() else last_verified_at end,
   last_error_code=case when p_state='ERROR' then left(p_error,120) else null end,
   version=version+1,updated_at=clock_timestamp()
 where id=p_link and version=p_version;
 return found;
end;
$function$;

-- The Shopify stock a pooled or single listing should show after one of its
-- cards sold on Whatnot. Same rule as tcg.shopify_stock_after_ebay_sale.
create function tcg.shopify_stock_after_whatnot_sale(p_link uuid) returns jsonb
language plpgsql security definer set search_path=pg_catalog,tcg as $function$
declare
 target tcg.shopify_inventory_links%rowtype;
 quantity integer;
 stocked boolean;
begin
 select l.* into target from tcg.shopify_inventory_links l
 join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
 join tcg.whatnot_inventory_links w on w.inventory_id=i.id and w.owner_id=i.owner_id
 where l.id=p_link and not l.test_mode and i.status='SOLD' and w.state='SOLD';
 if not found then raise exception 'Recorded Whatnot sale required' using errcode='23514'; end if;
 select count(*) filter(where l.shopify_variant_gid=target.shopify_variant_gid
   and l.shopify_location_gid=target.shopify_location_gid)::integer,count(*)>0 into quantity,stocked
 from tcg.shopify_inventory_links l
 join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
 where l.shop_domain=target.shop_domain and l.shopify_product_gid=target.shopify_product_gid
   and l.id<>target.id and not l.test_mode and l.sync_state='PUBLISHED'
   and l.reserved_order_reference is null and l.reserved_line_reference is null
   and i.status='APPROVED' and i.sale_intent='FOR_SALE';
 return jsonb_build_object('quantity',quantity,'status',case when stocked then 'ACTIVE' else 'DRAFT' end);
end;
$function$;

-- Safety net for shared stock: Whatnot listings Drop Rate still counts as on
-- sale (or in doubt) whose physical card is no longer for sale, with the reason
-- to record. The reconciliation pass takes each one down; whatever missed it
-- the first time (a failed call, a path with no Whatnot hook) is caught here.
create function tcg.whatnot_links_needing_withdrawal(p_limit integer)
returns table(inventory_id uuid, sku text, reason text)
language sql stable security definer set search_path=pg_catalog,tcg as $function$
  select l.inventory_id, l.sku,
         case when i.sale_intent='PERSONAL_COLLECTION' then 'PERSONAL_COLLECTION'
              when i.status='RESERVED' then 'SHOPIFY_RESERVED'
              else 'NOT_FOR_SALE' end
  from tcg.whatnot_inventory_links l
  join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
  where l.state in ('LIVE','ERROR','PUBLISHING')
    and l.whatnot_product_id is not null and l.whatnot_variant_id is not null
    -- a publish in progress checks the card itself before it finishes
    and (l.state<>'PUBLISHING' or l.updated_at < clock_timestamp() - interval '15 minutes')
    and (i.status<>'APPROVED' or i.sale_intent<>'FOR_SALE')
  order by l.updated_at
  limit greatest(1,least(coalesce(p_limit,25),200));
$function$;

-- Unchanged from 20261129210000 except for the WHATNOT_SOLD reason.
create or replace function tcg.record_ebay_channel_result(
 p_link uuid,p_version integer,p_state text,p_offer text,p_listing text,p_reason text,p_error text
) returns boolean language plpgsql security definer set search_path=pg_catalog,tcg as $function$
declare
 link tcg.ebay_inventory_links%rowtype;
 item tcg.inventory_items%rowtype;
begin
 select * into link from tcg.ebay_inventory_links where id=p_link for update;
 if not found or link.version<>p_version or link.state='SOLD' then return false; end if;
 select * into strict item from tcg.inventory_items where id=link.inventory_id and owner_id=link.owner_id;
 if p_state='WITHDRAWN' then
   if (link.state in ('LIVE','ERROR') and
     ((p_reason='PERSONAL_COLLECTION' and item.sale_intent='PERSONAL_COLLECTION')
      or (p_reason='SHOPIFY_RESERVED' and item.status='RESERVED')
      or (p_reason='SHOPIFY_SOLD' and item.status='SOLD')
      or (p_reason='WHATNOT_SOLD' and item.status='SOLD')
      or p_reason='OWNER_ENDED')) is not true then return false; end if;
 elsif p_state='LIVE' then
   if nullif(btrim(p_listing),'') is null or not tcg.ebay_restore_ready(p_link) then return false; end if;
 elsif p_state='ERROR' then
   if link.state not in ('PUBLISHING','LIVE','WITHDRAWN','ERROR') or nullif(btrim(p_error),'') is null
     then return false; end if;
 else
   raise exception 'Unsupported eBay channel transition' using errcode='23514';
 end if;
 update tcg.ebay_inventory_links set state=p_state,
   offer_id=coalesce(nullif(btrim(p_offer),''),offer_id),
   listing_id=case when p_state='LIVE' then p_listing else listing_id end,
   withdrawal_reason=case when p_state='WITHDRAWN' then p_reason when p_state='LIVE' then null else withdrawal_reason end,
   withdrawn_at=case when p_state='WITHDRAWN' then clock_timestamp() when p_state='LIVE' then null else withdrawn_at end,
   last_verified_at=case when p_state in ('WITHDRAWN','LIVE') then clock_timestamp() else last_verified_at end,
   last_error_code=case when p_state='ERROR' then left(p_error,120) else null end,
   version=version+1,updated_at=clock_timestamp()
 where id=p_link and version=p_version;
 return found;
end;
$function$;

revoke all on function tcg.record_whatnot_order(text,timestamptz,jsonb) from public,anon,authenticated;
revoke all on function tcg.whatnot_listing_price(bigint,integer) from public,anon,authenticated;
revoke all on function tcg.record_whatnot_channel_result(uuid,integer,text,text,text) from public,anon,authenticated;
revoke all on function tcg.shopify_stock_after_whatnot_sale(uuid) from public,anon,authenticated;
revoke all on function tcg.whatnot_links_needing_withdrawal(integer) from public,anon,authenticated;
revoke all on function tcg.record_ebay_channel_result(uuid,integer,text,text,text,text,text) from public,anon,authenticated;
grant execute on function tcg.record_whatnot_order(text,timestamptz,jsonb) to tcg_api;
grant execute on function tcg.whatnot_listing_price(bigint,integer) to tcg_api;
grant execute on function tcg.record_whatnot_channel_result(uuid,integer,text,text,text) to tcg_api;
grant execute on function tcg.shopify_stock_after_whatnot_sale(uuid) to tcg_api;
grant execute on function tcg.whatnot_links_needing_withdrawal(integer) to tcg_api;
grant execute on function tcg.record_ebay_channel_result(uuid,integer,text,text,text,text,text) to tcg_api;

commit;
