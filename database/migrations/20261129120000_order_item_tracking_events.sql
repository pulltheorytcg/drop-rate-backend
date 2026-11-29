-- Plan 16 automation (owner decision 29 Nov 2026): the delivery status of a
-- posted card updates automatically until it is delivered. Stores each
-- carrier status Shopify reports (status + time only: the event's street,
-- town and postcode are NOT stored) and the latest status on the posting row.
--
-- Rollback (if never used): drop table tcg.order_item_tracking_events;
-- drop trigger order_item_carrier_status_guard on tcg.order_item_fulfilments;
-- drop function tcg.guard_order_item_carrier_status();
-- alter table tcg.order_item_fulfilments drop column carrier_status,
--   drop column carrier_status_at, drop column estimated_delivery_at;

begin;

alter table tcg.order_item_fulfilments
    add column if not exists carrier_status text
        check (carrier_status is null or carrier_status ~ '^[A-Z_]{2,40}$'),
    add column if not exists carrier_status_at timestamptz,
    add column if not exists estimated_delivery_at timestamptz;

create table tcg.order_item_tracking_events (
    id uuid primary key default gen_random_uuid(),
    order_item_id uuid not null references tcg.order_item_fulfilments(order_item_id),
    owner_id uuid not null references tcg.owners(id),
    shopify_event_gid text not null unique
        check (shopify_event_gid ~ '^gid://shopify/FulfillmentEvent/[0-9]+$'),
    status text not null check (status ~ '^[A-Z_]{2,40}$'),
    happened_at timestamptz not null,
    recorded_at timestamptz not null default now()
);

create index order_item_tracking_events_item_idx
    on tcg.order_item_tracking_events(order_item_id, happened_at);

alter table tcg.order_item_tracking_events enable row level security;

create policy admin_access on tcg.order_item_tracking_events
    for all to postgres using (true) with check (true);

-- Sellers read their own cards' timeline; only Drop Rate's system records it.
create policy own_records_read on tcg.order_item_tracking_events
    for select to tcg_api
    using (owner_id in (select id from tcg.owners));
create policy admin_records_insert on tcg.order_item_tracking_events
    for insert to tcg_api
    with check (tcg.is_platform_admin());

revoke all on tcg.order_item_tracking_events from anon, authenticated;
grant select, insert on tcg.order_item_tracking_events to tcg_api;

-- Only Drop Rate records carrier status on the posting row.
create function tcg.guard_order_item_carrier_status()
returns trigger
language plpgsql
set search_path = ''
as $guard$
begin
    if (new.carrier_status is distinct from old.carrier_status
        or new.carrier_status_at is distinct from old.carrier_status_at
        or new.estimated_delivery_at is distinct from old.estimated_delivery_at)
       and not tcg.is_platform_admin() then
        raise exception 'Only Drop Rate records carrier status'
            using errcode = '42501';
    end if;
    return new;
end;
$guard$;

revoke all on function tcg.guard_order_item_carrier_status() from public, anon, authenticated;

create trigger order_item_carrier_status_guard
    before update on tcg.order_item_fulfilments
    for each row execute function tcg.guard_order_item_carrier_status();

commit;
