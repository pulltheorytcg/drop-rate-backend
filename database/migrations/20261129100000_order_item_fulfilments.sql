-- Plan 16 WP-C1/C2: record when each sold card was posted (with tracking) and
-- when it was delivered. Delivery is what starts the 7-day wait before a
-- seller's money becomes available (owner decision 9, 28 Nov 2026).
--
-- Owner decision 29 Nov 2026 (option b): Drop Rate buys the postage label in
-- Shopify admin and sends it to the seller who posts the card. Buying the label
-- in Shopify fulfils the line and stores tracking there; the app records the
-- seller's "posted" confirmation and reads the tracking back. No buyer address
-- is stored here.
--
-- Rollback (if never used): drop table tcg.order_item_fulfilments cascade;
-- drop function tcg.guard_order_item_fulfilment(); drop function
-- tcg.audit_order_item_fulfilment_change();

begin;

create table tcg.order_item_fulfilments (
    order_item_id uuid primary key references tcg.order_items(id),
    owner_id uuid not null references tcg.owners(id),
    who_posted text not null check (who_posted in ('SELF','DROP_RATE')),
    carrier text check (carrier is null or btrim(carrier) <> ''),
    tracking_number text
        check (tracking_number is null or tracking_number ~ '^[A-Za-z0-9 -]{6,40}$'),
    tracking_url text check (tracking_url is null or tracking_url ~ '^https://'),
    tracking_source text check (tracking_source in ('SELLER','SHOPIFY','FOUNDER')),
    shopify_fulfillment_gid text
        check (shopify_fulfillment_gid is null
               or shopify_fulfillment_gid ~ '^gid://shopify/Fulfillment/[0-9]+$'),
    posted_at timestamptz not null,
    delivered_at timestamptz,
    delivered_source text check (delivered_source in ('CARRIER','FOUNDER','ASSUMED')),
    delivered_reason text not null default '',
    created_by_user_id uuid not null references auth.users(id),
    delivered_by_user_id uuid references auth.users(id),
    version integer not null default 1 check (version >= 1),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    check ((delivered_at is null and delivered_source is null)
           or (delivered_at is not null and delivered_source is not null)),
    check (delivered_at is null or delivered_at >= posted_at),
    check (delivered_source is distinct from 'FOUNDER' or btrim(delivered_reason) <> '')
);

create index order_item_fulfilments_owner_idx
    on tcg.order_item_fulfilments(owner_id, delivered_at);
create index order_item_fulfilments_awaiting_delivery_idx
    on tcg.order_item_fulfilments(posted_at) where delivered_at is null;

alter table tcg.order_item_fulfilments enable row level security;

create policy admin_access on tcg.order_item_fulfilments
    for all to postgres
    using (true)
    with check (true);

-- Same owner pattern as other owner tables: a seller sees and writes only
-- their own rows; the founder (platform admin) sees all through tcg.owners.
create policy own_records on tcg.order_item_fulfilments
    for all to tcg_api
    using (owner_id in (select id from tcg.owners))
    with check (owner_id in (select id from tcg.owners));

revoke all on tcg.order_item_fulfilments from anon, authenticated;
grant select, insert, update on tcg.order_item_fulfilments to tcg_api;
revoke delete on tcg.order_item_fulfilments from tcg_api;

-- The row's owner must be the sale's owner; only Drop Rate may set delivery
-- (it starts the money clock); owner, order item and who posted never change.
-- SECURITY DEFINER so the owner check reads order_items regardless of RLS.
create function tcg.guard_order_item_fulfilment()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if tg_op = 'INSERT' and new.owner_id is distinct from (
        select oi.owner_id from tcg.order_items oi where oi.id = new.order_item_id) then
        raise exception 'Posting records belong to the owner of the sale'
            using errcode = '42501';
    end if;
    if tg_op = 'UPDATE' then
        if new.order_item_id <> old.order_item_id
           or new.owner_id <> old.owner_id
           or new.who_posted <> old.who_posted
           or new.created_by_user_id <> old.created_by_user_id then
            raise exception 'Fulfilment owner, order item and poster cannot change'
                using errcode = '55000';
        end if;
        if old.delivered_at is not null
           and (new.delivered_at is distinct from old.delivered_at
                or new.delivered_source is distinct from old.delivered_source) then
            raise exception 'Delivery is already recorded'
                using errcode = '55000';
        end if;
    end if;
    if new.delivered_at is not null
       and (tg_op = 'INSERT' or old.delivered_at is null)
       and not tcg.is_platform_admin() then
        raise exception 'Only Drop Rate can record delivery'
            using errcode = '42501';
    end if;
    return new;
end;
$guard$;

create trigger order_item_fulfilment_guard
    before insert or update on tcg.order_item_fulfilments
    for each row execute function tcg.guard_order_item_fulfilment();

create function tcg.audit_order_item_fulfilment_change()
returns trigger
language plpgsql
security definer
set search_path = ''
as $audit$
begin
    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(
            nullif(pg_catalog.current_setting('tcg.user_id', true), ''),
            session_user::text
        ),
        nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
        tg_op,
        'order_item_fulfilments',
        coalesce(new.order_item_id, old.order_item_id),
        case when tg_op = 'INSERT' then null else pg_catalog.to_jsonb(old) end,
        case when tg_op = 'DELETE' then null else pg_catalog.to_jsonb(new) end
    );
    return null;
end;
$audit$;

revoke all on function tcg.audit_order_item_fulfilment_change() from public, anon, authenticated, tcg_api;
revoke all on function tcg.guard_order_item_fulfilment() from public, anon, authenticated;

create trigger order_item_fulfilments_audit
    after insert or update or delete on tcg.order_item_fulfilments
    for each row execute function tcg.audit_order_item_fulfilment_change();

commit;
