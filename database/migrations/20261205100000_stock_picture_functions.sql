begin;

-- The automatic Shopify sync could not create a card's stock picture (plan 24
-- follow-up, 4 Dec 2026). The sync runs as the catalogue maintenance actor, a
-- founder who is not a member of the seller's account, so the media_assets
-- row-level security refused the insert (STOCK_IMAGE_PREPARE_FAILED ... new
-- row violates row-level security policy). The same step works when the
-- seller presses List it, because it then runs as the seller.
--
-- Two narrow SECURITY DEFINER functions let the sync do exactly that step,
-- and nothing else. The RLS policies are unchanged.
--
-- create_stock_picture: inserts ONE catalogue stock-picture row
--   * caller: a platform admin (the sync's actor);
--   * for a card of that owner that is APPROVED and FOR_SALE, a raw card
--     (no grader, no grade): an owner the sync is already processing;
--   * catalogue, scope, side, rights, approval are fixed by the function;
--   * the picture URL must be https on an official publisher host below,
--     with no query other than a numeric cache tag, and must already be a
--     picture in our card library (reference_cards.image_url);
--   * the row is recorded in tcg.stock_picture_rows (the marker), which only
--     these functions can write;
--   * one audit event.
-- record_stock_picture_file: writes ONLY the Shopify file fields and the
--   enlargement provenance (content hash, appended note) on a row the first
--   function created (it must have a marker), for a platform admin caller;
--   one audit event.
-- No update of any other column, no delete, no arbitrary owner, path or row.
-- Execute is granted to tcg_api only.

create table tcg.stock_picture_rows (
    media_asset_id uuid primary key references tcg.media_assets(id),
    owner_id uuid not null,
    inventory_id uuid not null,
    created_at timestamptz not null default pg_catalog.now()
);

comment on table tcg.stock_picture_rows is
    'Stock-picture rows created by tcg.create_stock_picture for the listing sync. Only that function writes it; record_stock_picture_file updates only rows listed here.';

alter table tcg.stock_picture_rows enable row level security;
revoke all on tcg.stock_picture_rows from public, anon, authenticated, tcg_api;

create function tcg.create_stock_picture(
    p_inventory_id uuid,
    p_owner_id uuid,
    p_url text,
    p_language text,
    p_variant text,
    p_alt text
) returns uuid
language plpgsql
security definer
set search_path = ''
as $create$
declare
    v_item record;
    v_host text;
    v_actor uuid := tcg.current_user_id();
    v_id uuid;
begin
    if v_actor is null or not tcg.is_platform_admin() then
        raise exception 'Only the listing sync may create a stock picture for another account'
            using errcode = '42501';
    end if;

    select i.id, i.owner_id, i.catalogue_id, i.status, i.sale_intent, i.grading_company, i.grade,
           p.product_type, p.name, p.set_name, p.card_number
      into v_item
      from tcg.inventory_items i
      join tcg.catalogue_products p on p.id = i.catalogue_id
     where i.id = p_inventory_id and i.owner_id = p_owner_id;
    if not found or v_item.status <> 'APPROVED' or v_item.sale_intent <> 'FOR_SALE'
       or v_item.product_type <> 'CARD'
       or nullif(pg_catalog.btrim(coalesce(v_item.grading_company, '')), '') is not null
       or nullif(pg_catalog.btrim(coalesce(v_item.grade, '')), '') is not null then
        raise exception 'Not a raw card for sale of this owner' using errcode = '22023';
    end if;

    if p_url is null
       or p_url !~ '^https://[a-z0-9.-]+/[A-Za-z0-9_./()%-]+\.(png|jpg|jpeg|webp)(\?[0-9]{1,12})?$' then
        raise exception 'Picture URL is not an accepted official picture address' using errcode = '22023';
    end if;
    v_host := pg_catalog.split_part(p_url, '/', 3);
    if v_host not in ('www.onepiece-cardgame.com', 'en.onepiece-cardgame.com', 'asia-en.onepiece-cardgame.com',
                      'www.pokemon.com', 'assets.pokemon.com', 'www.dbs-cardgame.com', 'www.pokemon-card.com') then
        raise exception 'Picture host is not an official publisher host' using errcode = '22023';
    end if;
    if not exists (select 1 from tcg.reference_cards r where r.image_url = p_url) then
        raise exception 'Picture is not a picture in the card library' using errcode = '22023';
    end if;
    if p_language is null or pg_catalog.length(p_language) > 40
       or pg_catalog.length(coalesce(p_variant, '')) > 200 or pg_catalog.length(coalesce(p_alt, '')) > 500 then
        raise exception 'Invalid picture details' using errcode = '22023';
    end if;

    insert into tcg.media_assets(
        owner_id, catalogue_id, scope, side, source_type, rights_tier, source_provider, provider_asset_id,
        source_reference, public_source_url, permission_evidence_url, media_language, media_variant,
        rights_status, rights_basis, approval_status, approved_by_user_id, approved_at, alt_text,
        created_by_user_id, rights_verified_at, source_status, source_status_note, source_checked_at)
    values (
        p_owner_id, v_item.catalogue_id, 'CANONICAL_CARD', 'FRONT', 'OFFICIAL_PROVIDER', 'STOREFRONT_ALLOWED',
        pg_catalog.left('Catalogue reference (' || v_host || ')', 200), 'catalogue:' || v_item.catalogue_id::text,
        pg_catalog.left('Catalogue reference picture for ' || coalesce(nullif(p_alt, ''), 'card'), 500),
        p_url, 'https://www.legislation.gov.uk/ukpga/1988/48/section/63', p_language, coalesce(p_variant, ''),
        'VERIFIED',
        'Stock catalogue picture used only to advertise the sale of this genuine physical card '
        '(UK CDPA 1988 s63). Approved automatically under the owner''s rule of 29 Nov 2026; '
        'not approved for social, merchandise, AI training or unrelated marketing.',
        'APPROVED', v_actor, pg_catalog.clock_timestamp(), coalesce(nullif(p_alt, ''), 'Card front'),
        v_actor, pg_catalog.clock_timestamp(), 'ACTIVE',
        pg_catalog.left('Catalogue reference picture from ' || v_host
            || '; approved automatically at listing (owner rule 29 Nov 2026); created by the listing sync', 1000),
        pg_catalog.clock_timestamp())
    on conflict do nothing
    returning id into v_id;

    if v_id is null then
        return null;  -- a live stock picture for this printing and owner already exists
    end if;

    insert into tcg.stock_picture_rows(media_asset_id, owner_id, inventory_id)
    values (v_id, p_owner_id, p_inventory_id);

    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values (v_actor::text, nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
            'STOCK_PICTURE_CREATED_BY_SYNC', 'media_assets', v_id, null,
            pg_catalog.jsonb_build_object('owner_id', p_owner_id, 'inventory_id', p_inventory_id,
                                          'catalogue_id', v_item.catalogue_id, 'public_source_url', p_url));
    return v_id;
end;
$create$;

create function tcg.record_stock_picture_file(
    p_media_id uuid,
    p_status text,
    p_file_gid text,
    p_cdn_url text,
    p_error text,
    p_content_sha256 text,
    p_clear_content_sha256 boolean,
    p_note text
) returns uuid
language plpgsql
security definer
set search_path = ''
as $record$
declare
    v_actor uuid := tcg.current_user_id();
    v_old record;
begin
    if v_actor is null or not tcg.is_platform_admin() then
        raise exception 'Only the listing sync may record a stock picture file' using errcode = '42501';
    end if;
    if not exists (select 1 from tcg.stock_picture_rows s where s.media_asset_id = p_media_id) then
        raise exception 'Not a stock picture created by the listing sync' using errcode = '42501';
    end if;
    select m.id, m.scope, m.shopify_file_status, m.shopify_file_gid, m.content_sha256
      into v_old from tcg.media_assets m where m.id = p_media_id;
    if not found or v_old.scope <> 'CANONICAL_CARD' then
        raise exception 'Not a stock picture' using errcode = '42501';
    end if;
    if p_status not in ('UPLOADED', 'PROCESSING', 'READY', 'FAILED')
       or p_file_gid is null or p_file_gid !~ '^gid://shopify/(MediaImage|GenericFile)/[0-9]{1,20}$'
       or (p_cdn_url is not null and (p_cdn_url !~ '^https://cdn\.shopify\.com/[^\s]+$'
                                      or pg_catalog.length(p_cdn_url) > 1000))
       or pg_catalog.length(coalesce(p_error, '')) > 300
       or (p_content_sha256 is not null and p_content_sha256 !~ '^[0-9a-f]{64}$')
       or pg_catalog.length(coalesce(p_note, '')) > 500 then
        raise exception 'Invalid Shopify file details' using errcode = '22023';
    end if;

    update tcg.media_assets
       set shopify_file_status = p_status,
           shopify_file_gid = p_file_gid,
           shopify_cdn_url = coalesce(p_cdn_url, shopify_cdn_url),
           shopify_error = p_error,
           content_sha256 = case when p_content_sha256 is not null then p_content_sha256
                                 when p_clear_content_sha256 then null else content_sha256 end,
           source_status_note = case when nullif(p_note, '') is null then source_status_note
                                     else pg_catalog.left(coalesce(source_status_note, '') || ' · ' || p_note, 1000) end,
           version = version + 1,
           updated_at = pg_catalog.clock_timestamp()
     where id = p_media_id;

    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values (v_actor::text, nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
            'STOCK_PICTURE_FILE_RECORDED_BY_SYNC', 'media_assets', p_media_id,
            pg_catalog.jsonb_build_object('shopify_file_status', v_old.shopify_file_status,
                                          'shopify_file_gid', v_old.shopify_file_gid),
            pg_catalog.jsonb_build_object('shopify_file_status', p_status, 'shopify_file_gid', p_file_gid,
                                          'content_sha256', p_content_sha256));
    return p_media_id;
end;
$record$;

revoke all on function tcg.create_stock_picture(uuid, uuid, text, text, text, text) from public, anon, authenticated;
revoke all on function tcg.record_stock_picture_file(uuid, text, text, text, text, text, boolean, text) from public, anon, authenticated;
grant execute on function tcg.create_stock_picture(uuid, uuid, text, text, text, text) to tcg_api;
grant execute on function tcg.record_stock_picture_file(uuid, text, text, text, text, text, boolean, text) to tcg_api;

commit;
