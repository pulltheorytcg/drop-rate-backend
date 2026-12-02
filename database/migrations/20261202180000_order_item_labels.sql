-- Postage labels attached to a sold order line (owner decision 2 Dec 2026).
--
-- eBay orders: a founder buys the label in eBay Seller Hub and uploads the
-- file (PDF, PNG or JPEG; a Post Office QR code counts) with its tracking
-- number. The seller who posts the card prints it from the app. The file
-- lives in private object storage under <prefix>/order-labels/; this table
-- holds only its key, size, hash and the tracking details. The label itself
-- shows the buyer's name and address, so nothing from the file is copied here.
--
-- One current label per order line; replacing or removing keeps the old row
-- (replaced_at / removed_at) and never deletes it.
--
-- `source` leaves room for a later "bought through eBay's API" route that
-- writes the same record without an upload.
--
-- Additive only. Rollback (if never used): drop table tcg.order_item_labels;
-- drop function tcg.guard_order_item_label();
-- drop function tcg.audit_order_item_label_change();

begin;

create table tcg.order_item_labels (
    id uuid primary key default gen_random_uuid(),
    order_item_id uuid not null references tcg.order_items(id),
    owner_id uuid not null references tcg.owners(id),
    uploaded_by_user_id uuid not null references auth.users(id),
    object_key text not null
        check (object_key ~ '^[A-Za-z0-9_-]+/order-labels/[0-9a-f]{64}\.(pdf|png|jpg)$'),
    content_type text not null
        check (content_type in ('application/pdf','image/png','image/jpeg')),
    size_bytes integer not null check (size_bytes > 0 and size_bytes <= 5000000),
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    tracking_number text not null check (tracking_number ~ '^[A-Za-z0-9 -]{6,40}$'),
    carrier text not null check (btrim(carrier) <> '' and length(carrier) <= 60),
    service text not null check (service ~ '^[A-Z0-9_]{3,40}$'),
    source text not null
        check (source in ('EBAY_SELLER_HUB_UPLOAD','EBAY_API_PURCHASE')),
    created_at timestamptz not null default now(),
    replaced_at timestamptz,
    removed_at timestamptz,
    removed_by_user_id uuid references auth.users(id),
    check (position(sha256 in object_key) > 0),
    check (replaced_at is null or removed_at is null),
    check ((removed_at is null) = (removed_by_user_id is null))
);

-- At most one current label per order line.
create unique index order_item_labels_current_idx
    on tcg.order_item_labels(order_item_id)
    where replaced_at is null and removed_at is null;
create index order_item_labels_owner_idx
    on tcg.order_item_labels(owner_id, created_at desc);
create index order_item_labels_item_idx
    on tcg.order_item_labels(order_item_id, created_at desc);

alter table tcg.order_item_labels enable row level security;

create policy admin_access on tcg.order_item_labels
    for all to postgres using (true) with check (true);

-- The owning seller reads their own lines' labels (the founder reads all
-- through tcg.owners); only Drop Rate (platform admin) attaches, replaces or
-- removes a label.
create policy own_records_read on tcg.order_item_labels
    for select to tcg_api
    using (owner_id in (select id from tcg.owners));
create policy admin_records_insert on tcg.order_item_labels
    for insert to tcg_api
    with check (tcg.is_platform_admin());
create policy admin_records_update on tcg.order_item_labels
    for update to tcg_api
    using (tcg.is_platform_admin())
    with check (tcg.is_platform_admin());

revoke all on tcg.order_item_labels from anon, authenticated;
grant select, insert, update on tcg.order_item_labels to tcg_api;
revoke delete on tcg.order_item_labels from tcg_api;

-- The label's owner must be the sale's owner. After it is written, only the
-- replaced / removed markers may be set, once. SECURITY DEFINER so the owner
-- check reads order_items regardless of RLS.
create function tcg.guard_order_item_label()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if tg_op = 'INSERT' then
        if new.owner_id is distinct from (
            select oi.owner_id from tcg.order_items oi where oi.id = new.order_item_id) then
            raise exception 'A label belongs to the owner of the sale'
                using errcode = '42501';
        end if;
        if new.replaced_at is not null or new.removed_at is not null then
            raise exception 'A new label cannot start replaced or removed'
                using errcode = '55000';
        end if;
        return new;
    end if;
    if (pg_catalog.to_jsonb(new) - 'replaced_at' - 'removed_at' - 'removed_by_user_id')
       is distinct from
       (pg_catalog.to_jsonb(old) - 'replaced_at' - 'removed_at' - 'removed_by_user_id') then
        raise exception 'A stored label cannot be changed; attach a new one'
            using errcode = '55000';
    end if;
    if old.replaced_at is not null or old.removed_at is not null then
        raise exception 'This label is already replaced or removed'
            using errcode = '55000';
    end if;
    return new;
end;
$guard$;

create trigger order_item_label_guard
    before insert or update on tcg.order_item_labels
    for each row execute function tcg.guard_order_item_label();

-- Same audit trail as posting records. The row holds no buyer details.
create function tcg.audit_order_item_label_change()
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
        'order_item_labels',
        coalesce(new.id, old.id),
        case when tg_op = 'INSERT' then null else pg_catalog.to_jsonb(old) end,
        case when tg_op = 'DELETE' then null else pg_catalog.to_jsonb(new) end
    );
    return null;
end;
$audit$;

revoke all on function tcg.audit_order_item_label_change() from public, anon, authenticated, tcg_api;
revoke all on function tcg.guard_order_item_label() from public, anon, authenticated;

create trigger order_item_labels_audit
    after insert or update or delete on tcg.order_item_labels
    for each row execute function tcg.audit_order_item_label_change();

commit;
