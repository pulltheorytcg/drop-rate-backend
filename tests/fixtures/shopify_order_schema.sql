-- Shopify order path: the tables, money triggers and stock guards exactly as
-- they are in production (read from pg_catalog of pull-theory-dev on
-- 29 Nov 2026, schema only, no data). Used by
-- tests/shopify_order_journey_postgres.py.
--
-- Why a snapshot and not a migration replay: the first migrations alter
-- tcg.inventory_items, tcg.owners and others that were created before the
-- migrations folder existed, so database/migrations cannot build the schema
-- from an empty database. Foreign keys, RLS policies and grants are left out
-- (the test connects as the owner); every CHECK, UNIQUE, generated column and
-- money/stock trigger on the order path is copied verbatim. If a migration
-- changes one of these objects, refresh this file from production.

create schema tcg;
create schema auth;
create table auth.users(id uuid primary key, email text, email_confirmed_at timestamptz);

create function tcg.current_user_id()
 returns uuid language sql stable set search_path to 'pg_catalog'
as $function$
    SELECT nullif(current_setting('tcg.user_id', true), '')::uuid
$function$;

create table tcg.audit_events (
  id bigint generated always as identity not null,
  occurred_at timestamp with time zone default clock_timestamp() not null,
  actor text not null,
  request_id text,
  action text not null,
  entity_type text not null,
  entity_id uuid not null,
  old_values jsonb,
  new_values jsonb,
  constraint audit_events_pkey PRIMARY KEY (id)
);

create table tcg.owners (
  id uuid default gen_random_uuid() not null,
  display_name text not null,
  owner_type text not null,
  founder_slot smallint,
  active boolean default true not null,
  created_at timestamp with time zone default now() not null,
  commission_bps integer not null,
  username text,
  constraint owners_founder_slot_key UNIQUE (founder_slot),
  constraint owners_pkey PRIMARY KEY (id),
  constraint owners_check CHECK ((((owner_type = 'FOUNDER'::text) AND (founder_slot IS NOT NULL) AND ((founder_slot >= 1) AND (founder_slot <= 3))) OR ((owner_type = 'CONSIGNOR'::text) AND (founder_slot IS NULL)))),
  constraint owners_commission_bps_check CHECK ((((commission_bps >= 0) AND (commission_bps <= 10000)) AND ((owner_type <> 'FOUNDER'::text) OR (commission_bps = 0)))),
  constraint owners_display_name_check CHECK (((length(TRIM(BOTH FROM display_name)) >= 1) AND (length(TRIM(BOTH FROM display_name)) <= 120))),
  constraint owners_owner_type_check CHECK ((owner_type = ANY (ARRAY['FOUNDER'::text, 'CONSIGNOR'::text]))),
  constraint owners_username_format_check CHECK (((username IS NULL) OR (username ~ '^[a-z0-9][a-z0-9_]{2,29}$'::text)))
);

create table tcg.owner_memberships (
  id uuid default gen_random_uuid() not null,
  user_id uuid not null,
  owner_id uuid not null,
  role text default 'OWNER'::text not null,
  active boolean default true not null,
  created_at timestamp with time zone default now() not null,
  constraint owner_memberships_owner_id_key UNIQUE (owner_id),
  constraint owner_memberships_user_id_key UNIQUE (user_id),
  constraint owner_memberships_pkey PRIMARY KEY (id),
  constraint owner_memberships_role_check CHECK ((role = ANY (ARRAY['PLATFORM_ADMIN'::text, 'OWNER'::text])))
);

create table tcg.founder_app_accounts (
  user_id uuid not null,
  owner_id uuid not null,
  founder_slot smallint not null,
  active boolean default true not null,
  created_at timestamp with time zone default now() not null,
  constraint founder_app_accounts_founder_slot_key UNIQUE (founder_slot),
  constraint founder_app_accounts_owner_id_key UNIQUE (owner_id),
  constraint founder_app_accounts_pkey PRIMARY KEY (user_id),
  constraint founder_app_accounts_founder_slot_check CHECK (((founder_slot >= 1) AND (founder_slot <= 3)))
);

create table tcg.catalogue_products (
  id uuid default gen_random_uuid() not null,
  identity_key text not null,
  product_type text not null,
  game text not null,
  name text not null,
  set_name text not null,
  card_number text,
  variant text default ''::text not null,
  rarity text default ''::text not null,
  language text,
  created_at timestamp with time zone default now() not null,
  constraint catalogue_products_identity_key_key UNIQUE (identity_key),
  constraint catalogue_products_pkey PRIMARY KEY (id),
  constraint catalogue_products_name_check CHECK (((length(TRIM(BOTH FROM name)) >= 1) AND (length(TRIM(BOTH FROM name)) <= 300))),
  constraint catalogue_products_product_type_check CHECK ((product_type = ANY (ARRAY['CARD'::text, 'SEALED'::text, 'COLLECTION'::text, 'COMIC'::text, 'ACCESSORY'::text, 'FIGURE'::text])))
);

create table tcg.inventory_items (
  id uuid default gen_random_uuid() not null,
  inventory_code text not null,
  catalogue_id uuid not null,
  owner_id uuid not null,
  acquisition_cost_minor bigint,
  acquisition_date date,
  currency text default 'GBP'::text not null,
  condition text,
  grading_company text,
  grade text,
  certificate_number text,
  language text,
  location text,
  store_price_minor bigint,
  imported_valuation_minor bigint,
  imported_valuation_date date,
  imported_price_override_minor bigint,
  identity_confirmed boolean default false not null,
  status text default 'DRAFT'::text not null,
  notes text default ''::text not null,
  import_batch_id uuid,
  source_row integer,
  source_copy integer,
  source_record jsonb,
  version integer default 1 not null,
  created_at timestamp with time zone default now() not null,
  updated_at timestamp with time zone default now() not null,
  purchase_lot_id uuid,
  seal_status text,
  storage_location_id uuid,
  intake_request_key uuid,
  market_value_minor bigint,
  recommended_retail_minor bigint,
  pricing_updated_at timestamp with time zone,
  latest_pricing_snapshot_id uuid,
  condition_review_status text default 'NOT_REVIEWED'::text not null,
  condition_verified_at timestamp with time zone,
  condition_verified_by_user_id uuid,
  sale_intent text default 'FOR_SALE'::text not null,
  constraint inventory_items_import_batch_id_source_row_source_copy_key UNIQUE (import_batch_id, source_row, source_copy),
  constraint inventory_items_intake_request_key_key UNIQUE (intake_request_key),
  constraint inventory_items_inventory_code_key UNIQUE (inventory_code),
  constraint inventory_items_pkey PRIMARY KEY (id),
  constraint inventory_condition_review_verification_check CHECK ((((condition_review_status = ANY (ARRAY['VERIFIED_NEAR_MINT'::text, 'VERIFIED_GRADED'::text])) AND (condition_verified_at IS NOT NULL) AND (condition_verified_by_user_id IS NOT NULL)) OR ((condition_review_status <> ALL (ARRAY['VERIFIED_NEAR_MINT'::text, 'VERIFIED_GRADED'::text])) AND (condition_verified_at IS NULL) AND (condition_verified_by_user_id IS NULL)))),
  constraint inventory_items_acquisition_cost_minor_check CHECK ((acquisition_cost_minor >= 0)),
  constraint inventory_items_check CHECK ((((grading_company IS NULL) AND (grade IS NULL) AND (certificate_number IS NULL)) OR ((grading_company IS NOT NULL) AND (grade IS NOT NULL)))),
  constraint inventory_items_check1 CHECK ((((import_batch_id IS NULL) AND (source_row IS NULL) AND (source_copy IS NULL)) OR ((import_batch_id IS NOT NULL) AND (source_row > 0) AND (source_copy > 0)))),
  constraint inventory_items_condition_review_status_check CHECK ((condition_review_status = ANY (ARRAY['NOT_REVIEWED'::text, 'NEEDS_REVIEW'::text, 'NEEDS_RESHOOT'::text, 'VERIFIED_NEAR_MINT'::text, 'VERIFIED_GRADED'::text, 'REJECTED_BELOW_NEAR_MINT'::text]))),
  constraint inventory_items_currency_check CHECK ((currency = 'GBP'::text)),
  constraint inventory_items_imported_price_override_minor_check CHECK ((imported_price_override_minor >= 0)),
  constraint inventory_items_imported_valuation_minor_check CHECK ((imported_valuation_minor >= 0)),
  constraint inventory_items_market_value_minor_check CHECK (((market_value_minor IS NULL) OR (market_value_minor >= 0))),
  constraint inventory_items_personal_collection_not_sellable_check CHECK (((sale_intent = 'FOR_SALE'::text) OR (status <> ALL (ARRAY['RESERVED'::text, 'SOLD'::text])))),
  constraint inventory_items_physical_state_separation_check CHECK ((((NULLIF(btrim(condition), ''::text) IS NULL) OR ((grading_company IS NULL) AND (grade IS NULL) AND (certificate_number IS NULL) AND (seal_status IS NULL))) AND ((seal_status IS NULL) OR ((NULLIF(btrim(condition), ''::text) IS NULL) AND (grading_company IS NULL) AND (grade IS NULL) AND (certificate_number IS NULL))))),
  constraint inventory_items_recommended_retail_minor_check CHECK (((recommended_retail_minor IS NULL) OR (recommended_retail_minor >= 0))),
  constraint inventory_items_sale_intent_check CHECK ((sale_intent = ANY (ARRAY['FOR_SALE'::text, 'PERSONAL_COLLECTION'::text]))),
  constraint inventory_items_seal_status_check CHECK ((seal_status = ANY (ARRAY['SEALED'::text, 'UNSEALED'::text]))),
  constraint inventory_items_status_check CHECK ((status = ANY (ARRAY['DRAFT'::text, 'INSPECTION'::text, 'APPROVED'::text, 'RESERVED'::text, 'SOLD'::text, 'WITHDRAWN'::text]))),
  constraint inventory_items_store_price_floor_check CHECK (((store_price_minor IS NULL) OR (store_price_minor >= 100))),
  constraint inventory_items_store_price_minor_check CHECK ((store_price_minor >= 0)),
  constraint inventory_items_version_check CHECK ((version > 0))
);

create table tcg.shopify_inventory_links (
  id uuid default gen_random_uuid() not null,
  inventory_id uuid not null,
  owner_id uuid not null,
  created_by_user_id uuid,
  listing_key text not null,
  allocation_priority integer not null,
  shop_domain text not null,
  shopify_product_gid text not null,
  shopify_variant_gid text not null,
  shopify_inventory_item_gid text not null,
  shopify_location_gid text not null,
  shopify_publication_gid text,
  sku text not null,
  sync_state text default 'DRAFT'::text not null,
  test_mode boolean default true not null,
  synced_price_minor bigint not null,
  linked_at timestamp with time zone default clock_timestamp() not null,
  last_synced_at timestamp with time zone default clock_timestamp() not null,
  sold_at timestamp with time zone,
  version integer default 1 not null,
  reserved_order_reference text,
  reserved_line_reference text,
  reserved_at timestamp with time zone,
  created_by_automation_event_id uuid,
  constraint shopify_inventory_links_inventory_id_key UNIQUE (inventory_id),
  constraint shopify_inventory_links_listing_key_allocation_priority_key UNIQUE (listing_key, allocation_priority),
  constraint shopify_inventory_links_pkey PRIMARY KEY (id),
  constraint shopify_inventory_links_allocation_priority_check CHECK ((allocation_priority > 0)),
  constraint shopify_inventory_links_creator_check CHECK ((((created_by_user_id IS NOT NULL) AND (created_by_automation_event_id IS NULL)) OR ((created_by_user_id IS NULL) AND (created_by_automation_event_id IS NOT NULL)))),
  constraint shopify_inventory_links_reservation_tuple_check CHECK ((((reserved_order_reference IS NULL) AND (reserved_line_reference IS NULL) AND (reserved_at IS NULL)) OR ((NULLIF(btrim(reserved_order_reference), ''::text) IS NOT NULL) AND (NULLIF(btrim(reserved_line_reference), ''::text) IS NOT NULL) AND (reserved_at IS NOT NULL)))),
  constraint shopify_inventory_links_sync_state_check CHECK ((sync_state = ANY (ARRAY['DRAFT'::text, 'PUBLISHED'::text, 'SOLD'::text, 'ARCHIVED'::text, 'ERROR'::text]))),
  constraint shopify_inventory_links_synced_price_minor_check CHECK ((synced_price_minor >= 0)),
  constraint shopify_inventory_links_version_check CHECK ((version > 0))
);

create table tcg.shopify_variant_pool_aliases (
  legacy_variant_gid text not null,
  legacy_product_gid text not null,
  legacy_sku text not null,
  inventory_id uuid not null,
  owner_id uuid not null,
  created_by_user_id uuid not null,
  shop_domain text not null,
  pooled_variant_gid text not null,
  pooled_product_gid text not null,
  listing_key text not null,
  retired_at timestamp with time zone default clock_timestamp() not null,
  created_at timestamp with time zone default clock_timestamp() not null,
  constraint pool_alias_unique_inventory UNIQUE (inventory_id, legacy_variant_gid),
  constraint shopify_variant_pool_aliases_pkey PRIMARY KEY (legacy_variant_gid),
  constraint pool_alias_legacy_variant_format CHECK ((legacy_variant_gid ~ '^gid://shopify/ProductVariant/[0-9]+$'::text)),
  constraint pool_alias_nonempty_sku CHECK ((btrim(legacy_sku) <> ''::text)),
  constraint pool_alias_pool_key CHECK ((listing_key ~~ 'shopify-pool:%'::text)),
  constraint pool_alias_pooled_variant_format CHECK ((pooled_variant_gid ~ '^gid://shopify/ProductVariant/[0-9]+$'::text)),
  constraint pool_alias_product_format CHECK (((legacy_product_gid ~ '^gid://shopify/Product/[0-9]+$'::text) AND (pooled_product_gid ~ '^gid://shopify/Product/[0-9]+$'::text)))
);

create table tcg.shopify_webhook_events (
  id uuid default gen_random_uuid() not null,
  webhook_id text not null,
  event_id text,
  topic text not null,
  shop_domain text not null,
  api_version text,
  triggered_at timestamp with time zone,
  resource_id text,
  payload_sha256 text not null,
  status text default 'RECEIVED'::text not null,
  received_at timestamp with time zone default clock_timestamp() not null,
  processed_at timestamp with time zone,
  error_code text,
  constraint shopify_webhook_events_webhook_id_key UNIQUE (webhook_id),
  constraint shopify_webhook_events_pkey PRIMARY KEY (id),
  constraint shopify_webhook_events_payload_sha256_check CHECK ((char_length(payload_sha256) = 64)),
  constraint shopify_webhook_events_status_check CHECK ((status = ANY (ARRAY['RECEIVED'::text, 'PROCESSED'::text, 'IGNORED'::text, 'FAILED'::text])))
);

create table tcg.orders (
  id uuid default gen_random_uuid() not null,
  source text not null,
  source_reference text not null,
  order_number text,
  currency text default 'GBP'::text not null,
  status text default 'PAID'::text not null,
  placed_at timestamp with time zone default now() not null,
  created_at timestamp with time zone default now() not null,
  updated_at timestamp with time zone default now() not null,
  constraint orders_source_source_reference_key UNIQUE (source, source_reference),
  constraint orders_pkey PRIMARY KEY (id),
  constraint orders_currency_check CHECK ((currency = 'GBP'::text)),
  constraint orders_source_check CHECK ((source = ANY (ARRAY['MANUAL'::text, 'SHOPIFY'::text, 'EBAY'::text]))),
  constraint orders_status_check CHECK ((status = ANY (ARRAY['PAID'::text, 'PARTIALLY_REFUNDED'::text, 'REFUNDED'::text, 'CANCELLED'::text])))
);

create table tcg.order_items (
  id uuid default gen_random_uuid() not null,
  order_id uuid not null,
  inventory_id uuid not null,
  owner_id uuid not null,
  sale_price_minor bigint not null,
  discount_minor bigint default 0 not null,
  net_sale_minor bigint generated always as ((sale_price_minor - discount_minor)) stored,
  cost_basis_minor bigint,
  sold_at timestamp with time zone not null,
  created_at timestamp with time zone default now() not null,
  commission_bps_snapshot integer default 0 not null,
  commission_minor bigint default 0 not null,
  constraint order_items_order_id_inventory_id_key UNIQUE (order_id, inventory_id),
  constraint order_items_pkey PRIMARY KEY (id),
  constraint order_items_check CHECK ((discount_minor <= sale_price_minor)),
  constraint order_items_commission_bps_snapshot_check CHECK (((commission_bps_snapshot >= 0) AND (commission_bps_snapshot <= 10000))),
  constraint order_items_commission_minor_check CHECK (((commission_minor >= 0) AND (commission_minor <= (sale_price_minor - discount_minor)))),
  constraint order_items_cost_basis_minor_check CHECK ((cost_basis_minor >= 0)),
  constraint order_items_discount_minor_check CHECK ((discount_minor >= 0)),
  constraint order_items_sale_price_minor_check CHECK ((sale_price_minor >= 0))
);

create table tcg.financial_ledger_entries (
  id uuid default gen_random_uuid() not null,
  owner_id uuid not null,
  order_id uuid,
  order_item_id uuid,
  payout_request_id uuid,
  entry_type text not null,
  amount_minor bigint not null,
  currency text default 'GBP'::text not null,
  funds_status text default 'AVAILABLE'::text not null,
  source_key text not null,
  occurred_at timestamp with time zone default now() not null,
  available_at timestamp with time zone,
  notes text default ''::text not null,
  created_at timestamp with time zone default now() not null,
  constraint financial_ledger_entries_source_key_key UNIQUE (source_key),
  constraint financial_ledger_entries_pkey PRIMARY KEY (id),
  constraint financial_ledger_entries_amount_minor_check CHECK ((amount_minor <> 0)),
  constraint financial_ledger_entries_currency_check CHECK ((currency = 'GBP'::text)),
  constraint financial_ledger_entries_entry_type_check CHECK ((entry_type = ANY (ARRAY['SALE_REVENUE'::text, 'SHIPPING_REVENUE'::text, 'PLATFORM_FEE'::text, 'PAYMENT_FEE'::text, 'SHIPPING_COST'::text, 'FULFILMENT_MATERIAL_COST'::text, 'COMMISSION'::text, 'COMMISSION_REVERSAL'::text, 'REFUND'::text, 'SHIPPING_REFUND'::text, 'ADJUSTMENT'::text, 'PAYOUT'::text]))),
  constraint financial_ledger_entries_funds_status_check CHECK ((funds_status = ANY (ARRAY['PENDING'::text, 'AVAILABLE'::text])))
);

create table tcg.shopify_delivery_accounts (
  id uuid default gen_random_uuid() not null,
  order_id uuid not null,
  shopify_order_reference text not null,
  customer_shipping_paid_minor bigint not null,
  qualifying_merchandise_minor bigint not null,
  delivery_service text not null,
  destination_country text not null,
  evidence_status text not null,
  charge_policy text not null,
  source_webhook_id text not null,
  created_at timestamp with time zone default now() not null,
  constraint shopify_delivery_accounts_order_id_key UNIQUE (order_id),
  constraint shopify_delivery_accounts_shopify_order_reference_key UNIQUE (shopify_order_reference),
  constraint shopify_delivery_accounts_source_webhook_id_key UNIQUE (source_webhook_id),
  constraint shopify_delivery_accounts_pkey PRIMARY KEY (id),
  constraint shopify_delivery_accounts_charge_policy_check CHECK ((charge_policy = ANY (ARRAY['COMPANY_FUNDED_CUSTOMER_PAID'::text, 'AUTOMATIC_FREE_UK_TRACKED_48'::text, 'COMPANY_FUNDED_REVIEW'::text]))),
  constraint shopify_delivery_accounts_check CHECK (((charge_policy <> 'AUTOMATIC_FREE_UK_TRACKED_48'::text) OR ((evidence_status = 'VERIFIED_SHIPPING_LINES'::text) AND (customer_shipping_paid_minor = 0) AND (qualifying_merchandise_minor >= 5000) AND (destination_country = 'GB'::text) AND (delivery_service = 'Royal Mail Tracked 48'::text)))),
  constraint shopify_delivery_accounts_check1 CHECK (((charge_policy <> 'COMPANY_FUNDED_CUSTOMER_PAID'::text) OR (customer_shipping_paid_minor > 0))),
  constraint shopify_delivery_accounts_customer_shipping_paid_minor_check CHECK ((customer_shipping_paid_minor >= 0)),
  constraint shopify_delivery_accounts_delivery_service_check CHECK ((length(btrim(delivery_service)) > 0)),
  constraint shopify_delivery_accounts_destination_country_check CHECK ((destination_country ~ '^[A-Z]{2}$'::text)),
  constraint shopify_delivery_accounts_evidence_status_check CHECK ((evidence_status = ANY (ARRAY['VERIFIED_SHIPPING_LINES'::text, 'NEEDS_REVIEW'::text]))),
  constraint shopify_delivery_accounts_qualifying_merchandise_minor_check CHECK ((qualifying_merchandise_minor >= 0))
);

create table tcg.shopify_delivery_refunds (
  id uuid default gen_random_uuid() not null,
  order_id uuid not null,
  shopify_refund_id text not null,
  amount_minor bigint not null,
  created_at timestamp with time zone default now() not null,
  constraint shopify_delivery_refunds_shopify_refund_id_key UNIQUE (shopify_refund_id),
  constraint shopify_delivery_refunds_pkey PRIMARY KEY (id),
  constraint shopify_delivery_refunds_amount_minor_check CHECK ((amount_minor > 0)),
  constraint shopify_delivery_refunds_shopify_refund_id_check CHECK ((btrim(shopify_refund_id) <> ''::text))
);

create table tcg.shopify_order_item_links (
  id uuid default gen_random_uuid() not null,
  order_item_id uuid not null,
  owner_id uuid not null,
  created_by_user_id uuid not null,
  shopify_order_id text not null,
  shopify_line_item_id text not null,
  shopify_variant_gid text not null,
  allocation_index integer not null,
  created_at timestamp with time zone default clock_timestamp() not null,
  constraint shopify_order_item_links_order_item_id_key UNIQUE (order_item_id),
  constraint shopify_order_item_links_shopify_order_id_shopify_line_item_key UNIQUE (shopify_order_id, shopify_line_item_id, allocation_index),
  constraint shopify_order_item_links_pkey PRIMARY KEY (id),
  constraint shopify_order_item_links_allocation_index_check CHECK ((allocation_index > 0))
);

create table tcg.refund_events (
  id uuid default gen_random_uuid() not null,
  owner_id uuid not null,
  order_id uuid not null,
  order_item_id uuid not null,
  inventory_id uuid not null,
  source_reference text not null,
  amount_minor bigint not null,
  currency text default 'GBP'::text not null,
  return_to_stock boolean default false not null,
  reason text default ''::text not null,
  occurred_at timestamp with time zone default now() not null,
  created_at timestamp with time zone default now() not null,
  constraint refund_events_order_item_id_source_reference_key UNIQUE (order_item_id, source_reference),
  constraint refund_events_pkey PRIMARY KEY (id),
  constraint refund_events_amount_minor_check CHECK ((amount_minor > 0)),
  constraint refund_events_currency_check CHECK ((currency = 'GBP'::text))
);

create table tcg.order_item_reconciliations (
  order_item_id uuid not null,
  order_id uuid not null,
  owner_id uuid not null,
  fees_reconciled_at timestamp with time zone,
  fees_source text,
  shipping_cost_reconciled_at timestamp with time zone,
  shipping_cost_source text,
  created_at timestamp with time zone default now() not null,
  updated_at timestamp with time zone default now() not null,
  version integer default 1 not null,
  constraint order_item_reconciliations_pkey PRIMARY KEY (order_item_id),
  constraint order_item_reconciliations_check CHECK ((((fees_reconciled_at IS NULL) AND (fees_source IS NULL)) OR ((fees_reconciled_at IS NOT NULL) AND (NULLIF(btrim(fees_source), ''::text) IS NOT NULL)))),
  constraint order_item_reconciliations_check1 CHECK ((((shipping_cost_reconciled_at IS NULL) AND (shipping_cost_source IS NULL)) OR ((shipping_cost_reconciled_at IS NOT NULL) AND (NULLIF(btrim(shipping_cost_source), ''::text) IS NOT NULL)))),
  constraint order_item_reconciliations_version_check CHECK ((version >= 1))
);

create table tcg.action_required_items (
  id uuid default gen_random_uuid() not null,
  owner_id uuid not null,
  category text not null,
  code text not null,
  severity text default 'MEDIUM'::text not null,
  entity_type text not null,
  entity_id uuid not null,
  dedupe_key text not null,
  title text not null,
  detail text default ''::text not null,
  recommended_action text default ''::text not null,
  status text default 'OPEN'::text not null,
  metadata jsonb default '{}'::jsonb not null,
  first_seen_at timestamp with time zone default now() not null,
  last_seen_at timestamp with time zone default now() not null,
  resolved_at timestamp with time zone,
  resolved_by_user_id uuid,
  created_at timestamp with time zone default now() not null,
  updated_at timestamp with time zone default now() not null,
  version integer default 1 not null,
  constraint action_required_items_category_check CHECK ((category = ANY (ARRAY['IDENTITY'::text, 'MEDIA'::text, 'PRICING'::text, 'IMPORT'::text, 'SHOPIFY'::text, 'CHANNEL'::text, 'SETTLEMENT'::text, 'OWNERSHIP'::text, 'DUPLICATE'::text, 'CUSTOMER_DISPUTE'::text, 'AUTOMATION'::text]))),
  constraint action_required_items_check CHECK ((((status = 'OPEN'::text) AND (resolved_at IS NULL) AND (resolved_by_user_id IS NULL)) OR ((status = ANY (ARRAY['RESOLVED'::text, 'DISMISSED'::text])) AND (resolved_at IS NOT NULL)))),
  constraint action_required_items_code_check CHECK ((NULLIF(btrim(code), ''::text) IS NOT NULL)),
  constraint action_required_items_dedupe_key_check CHECK ((NULLIF(btrim(dedupe_key), ''::text) IS NOT NULL)),
  constraint action_required_items_entity_type_check CHECK ((entity_type = ANY (ARRAY['IMPORT_BATCH'::text, 'INVENTORY_ITEM'::text, 'CATALOGUE_CARD'::text, 'ORDER'::text, 'SETTLEMENT'::text, 'OWNER'::text]))),
  constraint action_required_items_metadata_check CHECK ((jsonb_typeof(metadata) = 'object'::text)),
  constraint action_required_items_owner_id_dedupe_key_key UNIQUE (owner_id, dedupe_key),
  constraint action_required_items_pkey PRIMARY KEY (id),
  constraint action_required_items_severity_check CHECK ((severity = ANY (ARRAY['LOW'::text, 'MEDIUM'::text, 'HIGH'::text, 'CRITICAL'::text]))),
  constraint action_required_items_status_check CHECK ((status = ANY (ARRAY['OPEN'::text, 'RESOLVED'::text, 'DISMISSED'::text]))),
  constraint action_required_items_title_check CHECK ((NULLIF(btrim(title), ''::text) IS NOT NULL)),
  constraint action_required_items_version_check CHECK ((version >= 1))
);

create table tcg.payout_requests (
  id uuid default gen_random_uuid() not null primary key,
  owner_id uuid not null,
  payout_code text not null,
  amount_minor bigint not null,
  currency text default 'GBP'::text not null,
  status text default 'REQUESTED'::text not null,
  requested_at timestamp with time zone default now() not null,
  resolved_at timestamp with time zone,
  notes text default ''::text not null,
  version integer default 1 not null,
  created_at timestamp with time zone default now() not null,
  updated_at timestamp with time zone default now() not null,
  approved_at timestamp with time zone,
  approved_by_user_id uuid,
  rejected_reason text,
  request_origin text default 'MANUAL'::text not null,
  schedule_cycle_key text,
  scheduled_for timestamp with time zone,
  CHECK ((amount_minor > 0)),
  CHECK ((currency = 'GBP'::text)),
  CHECK ((request_origin = ANY (ARRAY['MANUAL'::text, 'SCHEDULED'::text]))),
  UNIQUE (owner_id, payout_code),
  CHECK ((((request_origin = 'MANUAL'::text) AND (schedule_cycle_key IS NULL) AND (scheduled_for IS NULL)) OR ((request_origin = 'SCHEDULED'::text) AND (schedule_cycle_key IS NOT NULL) AND ((char_length(schedule_cycle_key) >= 16) AND (char_length(schedule_cycle_key) <= 128)) AND (scheduled_for IS NOT NULL)))),
  CHECK ((status = ANY (ARRAY['REQUESTED'::text, 'APPROVED'::text, 'PAID'::text, 'REJECTED'::text, 'CANCELLED'::text]))),
  CHECK ((version >= 1))
);

CREATE OR REPLACE FUNCTION tcg.is_platform_admin()
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
  select exists (
    select 1 from tcg.founder_app_accounts f
    join tcg.owner_memberships m on m.user_id=f.user_id and m.owner_id=f.owner_id
    join tcg.owners o on o.id=f.owner_id and o.founder_slot=f.founder_slot
    where f.user_id=tcg.current_user_id() and f.active and m.active
      and m.role='PLATFORM_ADMIN' and o.active and o.owner_type='FOUNDER'
      and (select count(*) from tcg.owner_memberships other
           where other.user_id=f.user_id and other.active)=1
  )
$function$;

CREATE OR REPLACE FUNCTION tcg.calculate_commission_minor(net_sale_minor bigint, commission_bps integer)
 RETURNS bigint
 LANGUAGE plpgsql
 IMMUTABLE STRICT
 SET search_path TO 'pg_catalog'
AS $function$
begin
  if net_sale_minor < 0 then
    raise exception 'Net sale cannot be negative'
      using errcode='23514';
  end if;
  if commission_bps < 0 or commission_bps > 10000 then
    raise exception 'Commission basis points must be between 0 and 10000'
      using errcode='23514';
  end if;
  return round((net_sale_minor::numeric * commission_bps::numeric) / 10000)::bigint;
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.apply_owner_commission_default()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
AS $function$
begin
  if new.commission_bps is null then
    new.commission_bps := case
      when new.owner_type = 'CONSIGNOR' then 1000
      else 0
    end;
  end if;
  if new.owner_type = 'FOUNDER' and new.commission_bps <> 0 then
    raise exception 'Founder-owned inventory cannot carry marketplace commission'
      using errcode='23514';
  end if;
  if new.commission_bps < 0 or new.commission_bps > 10000 then
    raise exception 'Commission basis points must be between 0 and 10000'
      using errcode='23514';
  end if;
  return new;
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.snapshot_order_item_commission()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
AS $function$
declare
  rate_bps integer;
begin
  select commission_bps
  into rate_bps
  from tcg.owners
  where id = new.owner_id;

  if rate_bps is null then
    raise exception 'Order item owner has no commission configuration'
      using errcode='23503';
  end if;

  new.commission_bps_snapshot := rate_bps;
  new.commission_minor := tcg.calculate_commission_minor(
    new.sale_price_minor - new.discount_minor,
    rate_bps
  );
  return new;
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.apply_commission_ledger()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
AS $function$
declare
  original_commission bigint;
  rate_bps integer;
  net_sale bigint;
  cumulative_refund bigint;
  target_retained_commission bigint;
  target_reversal bigint;
  current_reversal bigint;
  reversal_delta bigint;
begin
  if new.order_item_id is null then
    return new;
  end if;

  if new.entry_type = 'SALE_REVENUE' then
    select commission_minor
    into original_commission
    from tcg.order_items
    where id = new.order_item_id;

    if original_commission is null then
      raise exception 'Sale revenue references an unknown order item'
        using errcode='23503';
    end if;

    if original_commission > 0 then
      insert into tcg.financial_ledger_entries(
        owner_id,order_id,order_item_id,entry_type,amount_minor,
        currency,funds_status,source_key,occurred_at,available_at,notes
      ) values(
        new.owner_id,new.order_id,new.order_item_id,'COMMISSION',
        -original_commission,new.currency,new.funds_status,
        'commission:' || new.order_item_id::text,
        new.occurred_at,new.available_at,
        'Drop Rate marketplace commission snapshotted at sale.'
      )
      on conflict(source_key) do nothing;
    end if;
    return new;
  end if;

  if new.entry_type <> 'REFUND' then
    return new;
  end if;

  perform pg_advisory_xact_lock(hashtext(new.order_item_id::text));

  select net_sale_minor,commission_bps_snapshot,commission_minor
  into net_sale,rate_bps,original_commission
  from tcg.order_items
  where id = new.order_item_id;

  if net_sale is null then
    raise exception 'Refund references an unknown order item'
      using errcode='23503';
  end if;

  select coalesce(-sum(amount_minor),0)::bigint
  into cumulative_refund
  from tcg.financial_ledger_entries
  where order_item_id = new.order_item_id
    and entry_type = 'REFUND';

  if cumulative_refund > net_sale then
    raise exception 'Item refunds exceed original net sale'
      using errcode='23514';
  end if;

  target_retained_commission := tcg.calculate_commission_minor(
    net_sale - cumulative_refund,
    rate_bps
  );
  target_reversal := original_commission - target_retained_commission;

  select coalesce(sum(amount_minor),0)::bigint
  into current_reversal
  from tcg.financial_ledger_entries
  where order_item_id = new.order_item_id
    and entry_type = 'COMMISSION_REVERSAL';

  reversal_delta := target_reversal - current_reversal;

  if reversal_delta < 0 then
    raise exception 'Commission reversal state is inconsistent'
      using errcode='23514';
  end if;

  if reversal_delta > 0 then
    insert into tcg.financial_ledger_entries(
      owner_id,order_id,order_item_id,entry_type,amount_minor,
      currency,funds_status,source_key,occurred_at,available_at,notes
    ) values(
      new.owner_id,new.order_id,new.order_item_id,'COMMISSION_REVERSAL',
      reversal_delta,new.currency,new.funds_status,
      'commission-reversal:' || new.source_key,
      new.occurred_at,new.available_at,
      'Drop Rate commission reversed proportionally to item refund.'
    )
    on conflict(source_key) do nothing;
  end if;

  return new;
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.prevent_finance_mutation()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
AS $function$
begin
    raise exception '% is immutable; append a compensating finance record instead', tg_table_name
        using errcode = '55000';
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.protect_reserved_inventory()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
AS $function$
begin
  if old.status = 'RESERVED' then
    if current_setting('tcg.allow_reserved_transition', true) = 'on'
       and new.status in ('APPROVED','SOLD')
       and new.version = old.version + 1
       and (to_jsonb(new) - 'status' - 'version' - 'updated_at')
           = (to_jsonb(old) - 'status' - 'version' - 'updated_at') then
      return new;
    end if;
    raise exception 'Reserved inventory is immutable; use the reservation workflow'
      using errcode = '55000';
  end if;

  if new.status = 'RESERVED' and old.status <> 'RESERVED' then
    if current_setting('tcg.allow_reserved_transition', true) = 'on'
       and old.status = 'APPROVED'
       and new.version = old.version + 1
       and (to_jsonb(new) - 'status' - 'version' - 'updated_at')
           = (to_jsonb(old) - 'status' - 'version' - 'updated_at') then
      return new;
    end if;
    raise exception 'Inventory can only be reserved through the reservation workflow'
      using errcode = '55000';
  end if;

  return new;
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.protect_sold_inventory()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
AS $function$
begin
    if old.status = 'SOLD' then
        if current_setting('tcg.allow_sold_return', true) = 'on'
           and new.status = 'INSPECTION'
           and new.version = old.version + 1
           and (to_jsonb(new) - 'status' - 'version' - 'updated_at')
               = (to_jsonb(old) - 'status' - 'version' - 'updated_at') then
            return new;
        end if;
        raise exception 'Sold inventory is immutable; use the refund/return workflow'
            using errcode = '55000';
    end if;
    return new;
end;
$function$;

CREATE OR REPLACE FUNCTION tcg.audit_finance_change()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
begin
    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(nullif(current_setting('tcg.user_id', true), ''), session_user::text),
        nullif(current_setting('tcg.request_id', true), ''),
        tg_op,
        tg_table_name,
        case when tg_op = 'DELETE' then old.id else new.id end,
        case when tg_op = 'INSERT' then null else to_jsonb(old) end,
        case when tg_op = 'DELETE' then null else to_jsonb(new) end
    );
    return null;
end;
$function$;

CREATE TRIGGER financial_ledger_audit AFTER INSERT OR DELETE OR UPDATE ON tcg.financial_ledger_entries FOR EACH ROW EXECUTE FUNCTION tcg.audit_finance_change();
CREATE TRIGGER financial_ledger_commission AFTER INSERT ON tcg.financial_ledger_entries FOR EACH ROW EXECUTE FUNCTION tcg.apply_commission_ledger();
CREATE TRIGGER financial_ledger_immutable BEFORE DELETE OR UPDATE ON tcg.financial_ledger_entries FOR EACH ROW EXECUTE FUNCTION tcg.prevent_finance_mutation();
CREATE TRIGGER inventory_reserved_guard BEFORE UPDATE ON tcg.inventory_items FOR EACH ROW EXECUTE FUNCTION tcg.protect_reserved_inventory();
CREATE TRIGGER inventory_sold_immutable BEFORE UPDATE ON tcg.inventory_items FOR EACH ROW EXECUTE FUNCTION tcg.protect_sold_inventory();
CREATE TRIGGER order_items_audit AFTER INSERT OR DELETE OR UPDATE ON tcg.order_items FOR EACH ROW EXECUTE FUNCTION tcg.audit_finance_change();
CREATE TRIGGER order_items_commission_snapshot BEFORE INSERT ON tcg.order_items FOR EACH ROW EXECUTE FUNCTION tcg.snapshot_order_item_commission();
CREATE TRIGGER order_items_immutable BEFORE DELETE OR UPDATE ON tcg.order_items FOR EACH ROW EXECUTE FUNCTION tcg.prevent_finance_mutation();
CREATE TRIGGER orders_audit AFTER INSERT OR DELETE OR UPDATE ON tcg.orders FOR EACH ROW EXECUTE FUNCTION tcg.audit_finance_change();
CREATE TRIGGER owners_commission_default_guard BEFORE INSERT OR UPDATE OF owner_type, commission_bps ON tcg.owners FOR EACH ROW EXECUTE FUNCTION tcg.apply_owner_commission_default();
CREATE TRIGGER refund_events_audit AFTER INSERT OR DELETE OR UPDATE ON tcg.refund_events FOR EACH ROW EXECUTE FUNCTION tcg.audit_finance_change();
CREATE TRIGGER refund_events_immutable BEFORE DELETE OR UPDATE ON tcg.refund_events FOR EACH ROW EXECUTE FUNCTION tcg.prevent_finance_mutation();
CREATE TRIGGER shopify_delivery_account_immutable BEFORE DELETE OR UPDATE ON tcg.shopify_delivery_accounts FOR EACH ROW EXECUTE FUNCTION tcg.prevent_finance_mutation();
CREATE TRIGGER shopify_delivery_accounts_audit AFTER INSERT ON tcg.shopify_delivery_accounts FOR EACH ROW EXECUTE FUNCTION tcg.audit_finance_change();
CREATE TRIGGER shopify_delivery_refund_immutable BEFORE DELETE OR UPDATE ON tcg.shopify_delivery_refunds FOR EACH ROW EXECUTE FUNCTION tcg.prevent_finance_mutation();
CREATE TRIGGER shopify_delivery_refunds_audit AFTER INSERT ON tcg.shopify_delivery_refunds FOR EACH ROW EXECUTE FUNCTION tcg.audit_finance_change();
