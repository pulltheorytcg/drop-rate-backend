-- Whatnot sales through Whatnot's own Shopify sales-channel app (owner decision 4 Dec 2026).
--
-- A Whatnot sale arrives as an ordinary Shopify order, so it keeps
-- orders.source='SHOPIFY': that is the integration it came through, and the
-- Shopify refund, cancel, fulfilment and label paths find it by that source.
-- orders.sales_channel records where the buyer actually bought (null = the
-- same as source). It is set only from tcg.sales_channel_identifiers, a table
-- of exact Shopify order identifiers a founder adds (never guessed from a
-- title or a tag). origin_source_name / origin_app_id keep what Shopify sent
-- on every order, so the first real Whatnot order can be read off and added.
--
-- Rollback: drop table tcg.sales_channel_identifiers; drop function
-- tcg.audit_sales_channel_identifier(); alter table tcg.orders drop constraint
-- orders_sales_channel_check, drop constraint orders_origin_check, drop column
-- sales_channel, drop column origin_source_name, drop column origin_app_id;
-- (only once no order has sales_channel='WHATNOT').

alter table tcg.orders
  add column if not exists sales_channel text,
  add column if not exists origin_source_name text,
  add column if not exists origin_app_id text;

alter table tcg.orders
  drop constraint if exists orders_sales_channel_check,
  add constraint orders_sales_channel_check
    check (sales_channel is null or (sales_channel = 'WHATNOT' and source = 'SHOPIFY')),
  drop constraint if exists orders_origin_check,
  add constraint orders_origin_check
    check ((origin_source_name is null or char_length(origin_source_name) between 1 and 200)
           and (origin_app_id is null or origin_app_id ~ '^[1-9][0-9]{0,19}$'));

create table if not exists tcg.sales_channel_identifiers (
  id uuid not null default gen_random_uuid() unique,
  field text not null check (field in ('source_name', 'app_id')),
  value text not null check (char_length(value) between 1 and 200 and value = btrim(value)),
  channel text not null check (channel = 'WHATNOT'),
  note text not null check (char_length(btrim(note)) between 1 and 300),
  created_by uuid not null default tcg.current_user_id(),
  created_at timestamptz not null default now(),
  primary key (field, value),
  constraint sales_channel_identifiers_app_id_check check (field <> 'app_id' or value ~ '^[1-9][0-9]{0,19}$')
);

create unique index if not exists sales_channel_identifiers_source_name_ci
  on tcg.sales_channel_identifiers (lower(value)) where field = 'source_name';

alter table tcg.sales_channel_identifiers enable row level security;

drop policy if exists sales_channel_identifiers_read on tcg.sales_channel_identifiers;
create policy sales_channel_identifiers_read on tcg.sales_channel_identifiers
  for select using (tcg.is_platform_admin());

drop policy if exists sales_channel_identifiers_insert on tcg.sales_channel_identifiers;
create policy sales_channel_identifiers_insert on tcg.sales_channel_identifiers
  for insert with check (tcg.is_platform_admin() and created_by = tcg.current_user_id());

revoke all on tcg.sales_channel_identifiers from public;
grant select, insert on tcg.sales_channel_identifiers to tcg_api;

-- Every identifier added is audited (the app role cannot write audit_events itself).
create or replace function tcg.audit_sales_channel_identifier()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
  values (coalesce(nullif(pg_catalog.current_setting('tcg.user_id', true), ''), session_user::text),
          nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
          'SALES_CHANNEL_IDENTIFIER_ADDED', 'sales_channel_identifiers', new.id, null,
          pg_catalog.to_jsonb(new));
  return new;
end;
$$;

revoke all on function tcg.audit_sales_channel_identifier() from public;

drop trigger if exists sales_channel_identifiers_audit on tcg.sales_channel_identifiers;
create trigger sales_channel_identifiers_audit
  after insert on tcg.sales_channel_identifiers
  for each row execute function tcg.audit_sales_channel_identifier();

create index if not exists orders_whatnot_sales_channel
  on tcg.orders (placed_at) where sales_channel is not null;
