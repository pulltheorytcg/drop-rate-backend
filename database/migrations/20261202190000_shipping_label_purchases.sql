-- In-app postage labels through Shopify Shipping (owner decision 2 Dec 2026).
--
-- Three additive tables, nothing existing is changed:
--
-- * tcg.owner_posting_addresses  - the address a seller posts from (personal
--   data: owner-only, never copied into audit rows).
-- * tcg.shipping_label_purchases - the purchase journal. One row per attempt
--   to buy a label. A row is RESERVED here before Shopify is asked, and at
--   most one live row can exist per Shopify fulfilment order and per
--   order + owner + who posts, so a second tap, a retry or a second server
--   can never buy a second label.
-- * tcg.shipping_label_cost_entries - Drop Rate's own label cost, append-only:
--   one cost per label, one reversal when the label is voided. Postage is
--   never deducted from a seller (owner decision), so nothing is written to
--   tcg.financial_ledger_entries, which is the sellers' ledger.
--
-- No buyer name or address is stored in any of these tables.
--
-- Rollback (if never used):
--   drop table tcg.shipping_label_cost_entries, tcg.shipping_label_purchases,
--     tcg.owner_posting_addresses cascade;
--   drop function tcg.shipping_label_daily_usage(timestamptz),
--     tcg.guard_shipping_label_purchase(), tcg.audit_shipping_label_purchase_change(),
--     tcg.guard_shipping_label_cost_entry(), tcg.guard_owner_posting_address(),
--     tcg.audit_owner_posting_address_change();

begin;

-- ---------------------------------------------------------------------------
-- 1. Where a seller posts from
-- ---------------------------------------------------------------------------
create table tcg.owner_posting_addresses (
    owner_id uuid primary key references tcg.owners(id),
    first_name text not null check (btrim(first_name) <> '' and char_length(first_name) <= 60),
    last_name text not null check (btrim(last_name) <> '' and char_length(last_name) <= 60),
    address1 text not null check (btrim(address1) <> '' and char_length(address1) <= 120),
    address2 text not null default '' check (char_length(address2) <= 120),
    city text not null check (btrim(city) <> '' and char_length(city) <= 80),
    postcode text not null
        check (postcode ~ '^[A-Z]{1,2}[0-9][0-9A-Z]? [0-9][A-Z]{2}$'),
    country_code text not null default 'GB' check (country_code = 'GB'),
    updated_by_user_id uuid not null references auth.users(id),
    version integer not null default 1 check (version >= 1),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

alter table tcg.owner_posting_addresses enable row level security;

create policy admin_access on tcg.owner_posting_addresses
    for all to postgres using (true) with check (true);

-- A seller reads and writes only their own address; the founder (platform
-- admin) can read it through tcg.owners to buy a label on the seller's behalf.
create policy own_records on tcg.owner_posting_addresses
    for all to tcg_api
    using (owner_id in (select id from tcg.owners))
    with check (owner_id in (select id from tcg.owners));

revoke all on tcg.owner_posting_addresses from anon, authenticated;
grant select, insert, update on tcg.owner_posting_addresses to tcg_api;
revoke delete on tcg.owner_posting_addresses from tcg_api;

create function tcg.guard_owner_posting_address()
returns trigger
language plpgsql
set search_path = ''
as $guard$
begin
    if new.updated_by_user_id is distinct from tcg.current_user_id() then
        raise exception 'A posting address is saved by the signed-in user'
            using errcode = '42501';
    end if;
    if tg_op = 'UPDATE' and new.owner_id <> old.owner_id then
        raise exception 'A posting address cannot move to another owner'
            using errcode = '55000';
    end if;
    return new;
end;
$guard$;

create trigger owner_posting_address_guard
    before insert or update on tcg.owner_posting_addresses
    for each row execute function tcg.guard_owner_posting_address();

-- Personal data: the audit row says who changed the address and when, never
-- what the address is.
create function tcg.audit_owner_posting_address_change()
returns trigger
language plpgsql
security definer
set search_path = ''
as $audit$
begin
    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(nullif(pg_catalog.current_setting('tcg.user_id', true), ''), session_user::text),
        nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
        tg_op,
        'owner_posting_addresses',
        coalesce(new.owner_id, old.owner_id),
        null,
        pg_catalog.jsonb_build_object('version', coalesce(new.version, old.version))
    );
    return null;
end;
$audit$;

revoke all on function tcg.guard_owner_posting_address() from public, anon, authenticated;
revoke all on function tcg.audit_owner_posting_address_change() from public, anon, authenticated, tcg_api;

create trigger owner_posting_addresses_audit
    after insert or update or delete on tcg.owner_posting_addresses
    for each row execute function tcg.audit_owner_posting_address_change();

-- ---------------------------------------------------------------------------
-- 2. The purchase journal
-- ---------------------------------------------------------------------------
create table tcg.shipping_label_purchases (
    id uuid primary key default gen_random_uuid(),
    order_id uuid not null references tcg.orders(id),
    owner_id uuid not null references tcg.owners(id),
    who_posts text not null check (who_posts in ('SELF','DROP_RATE')),
    order_item_ids uuid[] not null check (cardinality(order_item_ids) between 1 and 20),
    attempt_no integer not null check (attempt_no >= 1),
    shopify_order_id text not null check (shopify_order_id ~ '^[0-9]{1,24}$'),
    shopify_fulfillment_order_gid text not null
        check (shopify_fulfillment_order_gid ~ '^gid://shopify/FulfillmentOrder/[0-9]{1,24}$'),
    status text not null default 'RESERVED'
        check (status in ('RESERVED','SUBMITTED','PURCHASED','FAILED','UNKNOWN','VOIDED')),
    required_service text not null
        check (required_service in ('ROYAL_MAIL_TRACKED','ROYAL_MAIL_SPECIAL_DELIVERY')),
    carrier_code text not null check (carrier_code ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    service_code text not null check (service_code ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    -- The configured ESTIMATE for this service (Shopify gives no price before
    -- purchase, so it is not a limit): counted against the daily spend cap
    -- until the real charge is recorded; a recorded charge above it alerts.
    price_ceiling_minor bigint not null check (price_ceiling_minor > 0),
    shopify_result_gid text
        check (shopify_result_gid is null
               or shopify_result_gid ~ '^gid://shopify/ShippingLabelPurchaseResult/[0-9]{1,24}$'),
    shopify_label_gid text
        check (shopify_label_gid is null
               or shopify_label_gid ~ '^gid://shopify/ShippingLabel/[0-9]{1,24}$'),
    carrier text check (carrier is null or (btrim(carrier) <> '' and char_length(carrier) <= 60)),
    tracking_number text
        check (tracking_number is null or tracking_number ~ '^[A-Za-z0-9 -]{6,40}$'),
    tracking_url text check (tracking_url is null or tracking_url ~ '^https://'),
    charged_minor bigint check (charged_minor is null or charged_minor >= 0),
    charged_currency text check (charged_currency is null or charged_currency = 'GBP'),
    cost_source text check (cost_source in ('SHOPIFY_API','FOUNDER_FROM_SHOPIFY_BILL')),
    cost_recorded_by_user_id uuid references auth.users(id),
    cost_recorded_at timestamptz,
    failure_code text check (failure_code is null or failure_code ~ '^[A-Z0-9_]{2,60}$'),
    requested_by_user_id uuid not null references auth.users(id),
    reserved_at timestamptz not null default clock_timestamp(),
    submitted_at timestamptz,
    purchased_at timestamptz,
    failed_at timestamptz,
    unknown_at timestamptz,
    voided_at timestamptz,
    voided_by_user_id uuid references auth.users(id),
    void_reason text not null default '' check (char_length(void_reason) <= 500),
    print_count integer not null default 0 check (print_count >= 0),
    last_printed_at timestamptz,
    version integer not null default 1 check (version >= 1),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (order_id, owner_id, who_posts, attempt_no),
    check ((charged_minor is null and charged_currency is null and cost_source is null
            and cost_recorded_by_user_id is null and cost_recorded_at is null)
           or (charged_minor is not null and charged_currency is not null and cost_source is not null
               and cost_recorded_at is not null)),
    check (status <> 'PURCHASED' or purchased_at is not null),
    check (status <> 'VOIDED'
           or (voided_at is not null and voided_by_user_id is not null and btrim(void_reason) <> '')),
    check (status = 'VOIDED' or (voided_at is null and voided_by_user_id is null))
);

-- The two rules that make a double purchase impossible: while an attempt is
-- reserved, submitted, purchased or unresolved, no other attempt can exist
-- for the same Shopify fulfilment order, nor for the same seller's parcel.
create unique index shipping_label_purchases_live_fulfilment_order_key
    on tcg.shipping_label_purchases(shopify_fulfillment_order_gid)
    where status in ('RESERVED','SUBMITTED','PURCHASED','UNKNOWN');
create unique index shipping_label_purchases_live_parcel_key
    on tcg.shipping_label_purchases(order_id, owner_id, who_posts)
    where status in ('RESERVED','SUBMITTED','PURCHASED','UNKNOWN');
create index shipping_label_purchases_owner_idx
    on tcg.shipping_label_purchases(owner_id, reserved_at desc);
create index shipping_label_purchases_reserved_idx
    on tcg.shipping_label_purchases(reserved_at desc);
create index shipping_label_purchases_open_idx
    on tcg.shipping_label_purchases(reserved_at)
    where status in ('RESERVED','SUBMITTED','UNKNOWN');
create index shipping_label_purchases_order_items_idx
    on tcg.shipping_label_purchases using gin (order_item_ids);

alter table tcg.shipping_label_purchases enable row level security;

create policy admin_access on tcg.shipping_label_purchases
    for all to postgres using (true) with check (true);

create policy own_records on tcg.shipping_label_purchases
    for all to tcg_api
    using (owner_id in (select id from tcg.owners))
    with check (owner_id in (select id from tcg.owners));

revoke all on tcg.shipping_label_purchases from anon, authenticated;
grant select, insert, update on tcg.shipping_label_purchases to tcg_api;
revoke delete on tcg.shipping_label_purchases from tcg_api;

-- SECURITY DEFINER so the checks read order_items regardless of RLS.
create function tcg.guard_shipping_label_purchase()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
declare
    v_matching integer;
begin
    if tg_op = 'INSERT' then
        if new.status <> 'RESERVED' then
            raise exception 'A label purchase starts as RESERVED' using errcode = '23514';
        end if;
        if new.requested_by_user_id is distinct from tcg.current_user_id() then
            raise exception 'A label is requested by the signed-in user' using errcode = '42501';
        end if;
        if new.who_posts = 'DROP_RATE' and not tcg.is_platform_admin() then
            raise exception 'Only Drop Rate buys labels for cards Drop Rate posts'
                using errcode = '42501';
        end if;
        select count(*) into v_matching
        from tcg.order_items oi
        join tcg.orders o on o.id = oi.order_id
        where oi.id = any(new.order_item_ids)
          and oi.order_id = new.order_id
          and oi.owner_id = new.owner_id
          and o.source = 'SHOPIFY'
          and o.source_reference = new.shopify_order_id;
        if v_matching <> cardinality(new.order_item_ids)
           or cardinality(new.order_item_ids)
              <> (select count(distinct x) from unnest(new.order_item_ids) x) then
            raise exception 'A label covers only the owner''s own sold lines of one Shopify order'
                using errcode = '42501';
        end if;
        if new.shopify_result_gid is not null or new.shopify_label_gid is not null
           or new.tracking_number is not null or new.charged_minor is not null
           or new.submitted_at is not null or new.purchased_at is not null
           or new.failed_at is not null or new.unknown_at is not null
           or new.voided_at is not null or new.print_count <> 0 then
            raise exception 'A reserved label purchase has no result yet' using errcode = '23514';
        end if;
        return new;
    end if;

    if new.id <> old.id
       or new.order_id <> old.order_id
       or new.owner_id <> old.owner_id
       or new.who_posts <> old.who_posts
       or new.order_item_ids <> old.order_item_ids
       or new.attempt_no <> old.attempt_no
       or new.shopify_order_id <> old.shopify_order_id
       or new.shopify_fulfillment_order_gid <> old.shopify_fulfillment_order_gid
       or new.required_service <> old.required_service
       or new.carrier_code <> old.carrier_code
       or new.service_code <> old.service_code
       or new.price_ceiling_minor <> old.price_ceiling_minor
       or new.requested_by_user_id <> old.requested_by_user_id
       or new.reserved_at <> old.reserved_at
       or new.created_at <> old.created_at then
        raise exception 'What a label purchase is for cannot change' using errcode = '55000';
    end if;

    if new.status <> old.status then
        if not (
            (old.status = 'RESERVED' and new.status in ('SUBMITTED','FAILED','UNKNOWN'))
            or (old.status = 'SUBMITTED' and new.status in ('PURCHASED','FAILED','UNKNOWN'))
            or (old.status = 'UNKNOWN' and new.status in ('PURCHASED','FAILED'))
            or (old.status = 'PURCHASED' and new.status = 'VOIDED')
        ) then
            raise exception 'Label purchase cannot go from % to %', old.status, new.status
                using errcode = '55000';
        end if;
        -- An unresolved purchase with no Shopify purchase id can only be
        -- declared "nothing was bought" by Drop Rate, after checking Shopify.
        if old.status = 'UNKNOWN' and new.status = 'FAILED'
           and old.shopify_result_gid is null and not tcg.is_platform_admin() then
            raise exception 'Only Drop Rate can close an unresolved label purchase'
                using errcode = '42501';
        end if;
        if new.status = 'VOIDED' and not tcg.is_platform_admin() then
            raise exception 'Only Drop Rate can void a label' using errcode = '42501';
        end if;
    end if;

    -- Shopify's ids and the tracking number are written once.
    if (old.shopify_result_gid is not null and new.shopify_result_gid is distinct from old.shopify_result_gid)
       or (old.shopify_label_gid is not null and new.shopify_label_gid is distinct from old.shopify_label_gid)
       or (old.tracking_number is not null and new.tracking_number is distinct from old.tracking_number) then
        raise exception 'A label''s Shopify ids and tracking number cannot change'
            using errcode = '55000';
    end if;

    -- The charge is money: only Drop Rate records it, once.
    if new.charged_minor is distinct from old.charged_minor
       or new.charged_currency is distinct from old.charged_currency
       or new.cost_source is distinct from old.cost_source
       or new.cost_recorded_by_user_id is distinct from old.cost_recorded_by_user_id
       or new.cost_recorded_at is distinct from old.cost_recorded_at then
        if not tcg.is_platform_admin() then
            raise exception 'Only Drop Rate records what a label cost' using errcode = '42501';
        end if;
        if old.charged_minor is not null then
            raise exception 'This label''s cost is already recorded' using errcode = '55000';
        end if;
        if new.status not in ('PURCHASED','VOIDED') then
            raise exception 'Only a bought label has a cost' using errcode = '55000';
        end if;
    end if;
    return new;
end;
$guard$;

create trigger shipping_label_purchase_guard
    before insert or update on tcg.shipping_label_purchases
    for each row execute function tcg.guard_shipping_label_purchase();

create function tcg.audit_shipping_label_purchase_change()
returns trigger
language plpgsql
security definer
set search_path = ''
as $audit$
begin
    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(nullif(pg_catalog.current_setting('tcg.user_id', true), ''), session_user::text),
        nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
        tg_op,
        'shipping_label_purchases',
        coalesce(new.id, old.id),
        case when tg_op = 'INSERT' then null else pg_catalog.to_jsonb(old) end,
        case when tg_op = 'DELETE' then null else pg_catalog.to_jsonb(new) end
    );
    return null;
end;
$audit$;

revoke all on function tcg.guard_shipping_label_purchase() from public, anon, authenticated;
revoke all on function tcg.audit_shipping_label_purchase_change() from public, anon, authenticated, tcg_api;

create trigger shipping_label_purchases_audit
    after insert or update or delete on tcg.shipping_label_purchases
    for each row execute function tcg.audit_shipping_label_purchase_change();

-- Labels reserved since a moment, across every owner, for the daily caps.
-- Returns two totals only; a seller learns nothing about other sellers' rows.
-- An attempt Shopify refused bought nothing and is not counted; a voided
-- label was bought and is.
create function tcg.shipping_label_daily_usage(p_since timestamptz)
returns table (labels integer, spend_minor bigint)
language sql
stable
security definer
set search_path = ''
as $usage$
    select count(*)::integer,
           coalesce(sum(coalesce(p.charged_minor, p.price_ceiling_minor)), 0)::bigint
    from tcg.shipping_label_purchases p
    where p.reserved_at >= p_since
      and p.status <> 'FAILED'
      and tcg.current_user_id() is not null
$usage$;

revoke all on function tcg.shipping_label_daily_usage(timestamptz) from public, anon, authenticated;
grant execute on function tcg.shipping_label_daily_usage(timestamptz) to tcg_api;

-- ---------------------------------------------------------------------------
-- 3. Drop Rate's label costs (company record; sellers never see or pay these)
-- ---------------------------------------------------------------------------
create table tcg.shipping_label_cost_entries (
    id uuid primary key default gen_random_uuid(),
    label_purchase_id uuid not null references tcg.shipping_label_purchases(id) on delete restrict,
    entry_kind text not null check (entry_kind in ('LABEL_COST','VOID_REVERSAL')),
    -- Same sign convention as SHIPPING_COST in the sellers' ledger: a cost is
    -- negative, its reversal positive.
    amount_minor bigint not null check (amount_minor <> 0),
    currency text not null default 'GBP' check (currency = 'GBP'),
    source_key text not null unique check (btrim(source_key) <> ''),
    recorded_by_user_id uuid not null references auth.users(id),
    notes text not null default '' check (char_length(notes) <= 500),
    occurred_at timestamptz not null default now(),
    created_at timestamptz not null default now(),
    unique (label_purchase_id, entry_kind),
    check ((entry_kind = 'LABEL_COST' and amount_minor < 0)
           or (entry_kind = 'VOID_REVERSAL' and amount_minor > 0))
);

alter table tcg.shipping_label_cost_entries enable row level security;

create policy admin_pg on tcg.shipping_label_cost_entries
    for all to postgres using (true) with check (true);
create policy platform_read on tcg.shipping_label_cost_entries
    for select to tcg_api using (tcg.is_platform_admin());
create policy platform_insert on tcg.shipping_label_cost_entries
    for insert to tcg_api with check (tcg.is_platform_admin());

revoke all on tcg.shipping_label_cost_entries from public, anon, authenticated;
grant select, insert on tcg.shipping_label_cost_entries to tcg_api;

create function tcg.guard_shipping_label_cost_entry()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
declare
    v_label record;
    v_cost bigint;
begin
    if not tcg.is_platform_admin()
       or new.recorded_by_user_id is distinct from tcg.current_user_id() then
        raise exception 'Only Drop Rate records label costs, as the signed-in user'
            using errcode = '42501';
    end if;
    select status, charged_minor into v_label
    from tcg.shipping_label_purchases where id = new.label_purchase_id for update;
    if new.entry_kind = 'LABEL_COST' then
        if v_label.status not in ('PURCHASED','VOIDED')
           or v_label.charged_minor is distinct from -new.amount_minor then
            raise exception 'A label cost must equal the charge recorded on its bought label'
                using errcode = '23514';
        end if;
    else
        select amount_minor into v_cost
        from tcg.shipping_label_cost_entries
        where label_purchase_id = new.label_purchase_id and entry_kind = 'LABEL_COST';
        if v_label.status <> 'VOIDED' or v_cost is null or v_cost <> -new.amount_minor then
            raise exception 'A reversal must undo exactly the cost of a voided label'
                using errcode = '23514';
        end if;
    end if;
    return new;
end;
$guard$;

revoke all on function tcg.guard_shipping_label_cost_entry() from public, anon, authenticated;

create trigger shipping_label_cost_entry_guard
    before insert on tcg.shipping_label_cost_entries
    for each row execute function tcg.guard_shipping_label_cost_entry();
create trigger shipping_label_cost_entries_audit
    after insert on tcg.shipping_label_cost_entries
    for each row execute function tcg.audit_finance_change();
create trigger shipping_label_cost_entries_immutable
    before update or delete on tcg.shipping_label_cost_entries
    for each row execute function tcg.prevent_finance_mutation();

commit;
