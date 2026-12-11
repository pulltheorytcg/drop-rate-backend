-- Plan 27 (11 Dec 2026): "Sell for £X" on the phone scanner. The tile's trail, one row per step, so every
-- listing made this way can be traced to its scan and the founders can see how often Sell is offered,
-- tapped, undone or stopped, and the seconds from scan to live. No prices, listings or money are stored or
-- changed here; price_minor is the price shown on the button, for the report only.
begin;

create table tcg.scan_sell_events (
    id uuid primary key default gen_random_uuid(),
    owner_id uuid not null references tcg.owners(id),
    run_id uuid not null,
    inventory_id uuid references tcg.inventory_items(id),
    event text not null check (event in ('OFFERED','TAPPED','UNDONE','LIVE','STOPPED','FAILED')),
    offer text check (offer is null or offer in ('SELL','VERSIONS','ADD_ONLY')),
    seconds integer check (seconds is null or seconds between 0 and 3600),
    price_minor integer check (price_minor is null or price_minor between 0 and 100000000),
    created_by_user_id uuid not null,
    created_at timestamptz not null default now()
);

create index scan_sell_events_owner_created_idx on tcg.scan_sell_events(owner_id, created_at desc);
create index scan_sell_events_run_idx on tcg.scan_sell_events(run_id);
create index scan_sell_events_created_idx on tcg.scan_sell_events(created_at desc);
create index scan_sell_events_inventory_idx on tcg.scan_sell_events(inventory_id);

alter table tcg.scan_sell_events enable row level security;
alter table tcg.scan_sell_events force row level security;
revoke all on table tcg.scan_sell_events from anon, authenticated;

create policy admin_access on tcg.scan_sell_events for all to postgres using (true) with check (true);

-- A member writes and reads its own account's rows, as itself.
create policy own_scan_sell_events_inserts on tcg.scan_sell_events for insert to tcg_api
with check (
    created_by_user_id=(select tcg.current_user_id())
    and owner_id in (select om.owner_id from tcg.owner_memberships om
                     where om.user_id=(select tcg.current_user_id()) and om.active)
);
create policy own_scan_sell_events_reads on tcg.scan_sell_events for select to tcg_api
using (
    owner_id in (select om.owner_id from tcg.owner_memberships om
                 where om.user_id=(select tcg.current_user_id()) and om.active)
);
-- Founders read every account's rows for the report.
create policy platform_admin_scan_sell_events_reads on tcg.scan_sell_events for select to tcg_api
using ((select tcg.is_platform_admin()));

grant select, insert on tcg.scan_sell_events to tcg_api;

commit;
