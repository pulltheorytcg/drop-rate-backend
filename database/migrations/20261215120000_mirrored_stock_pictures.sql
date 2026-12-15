begin;

-- Listing pictures from two new sources, used only from Drop Rate's own stored copy
-- (owner confirmed both on 14 Dec 2026; rights basis UK CDPA 1988 s63, the picture
-- advertises the sale of that exact card; backend/app/stock_listing_image.py):
--   * TCGplayer product pictures that the TCGCSV pass filled into TCGdex Pokemon library rows
--     (backend/app/tcgcsv_pokemon_artwork.py), exact product-picture path only;
--   * the one Sports Card Checklist front picture of a football card a seller added from the
--     checklist (backend/app/football_checklist_api.py), exact picture path only.
--
-- The listing sync runs as the maintenance actor, who is not a member of the seller's account,
-- and tcg.create_stock_picture (20261205100000) accepts official publisher hosts only. This adds
-- ONE sibling function with the same shape and guards, for these two sources only:
--   * caller: a platform admin (the sync's actor);
--   * a raw card of that owner that is APPROVED and FOR_SALE (same as create_stock_picture);
--   * TCGplayer: the exact path, a TCGdex Pokemon library row in the copy's language holding
--     exactly that picture, and our VERIFIED stored copy of it (tcg.reference_image_mirrors);
--   * football: the exact path, our VERIFIED stored copy of exactly that checklist card, and the
--     card's catalogue entry linked to that same checklist card (reference_key, written by
--     tcg_private.football_checklist_link_reference). The exact-card check (same player,
--     number, parallel and print run; a parallel never takes the base card's picture) is made
--     by the backend before calling, against the published checklist snapshot;
--   * source type LICENSED_PROVIDER (the constraint's only non-official third-party value), the
--     real source named in source_provider/source_reference, the s63 basis in rights_basis;
--   * the row is marked in tcg.stock_picture_rows so tcg.record_stock_picture_file can record
--     its Shopify file; one audit event.
-- The Shopify file itself is made by the backend from the stored copy's bytes (staged upload);
-- the source address is never given to Shopify. No policy, table or existing function changes.
-- Rollback: drop function tcg.create_mirrored_stock_picture(uuid, uuid, text, text, text, text).

create or replace function tcg.create_mirrored_stock_picture(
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
    v_actor uuid := tcg.current_user_id();
    v_kind text;
    v_checklist text;
    v_provider text;
    v_described text;
    v_id uuid;
begin
    if v_actor is null or not tcg.is_platform_admin() then
        raise exception 'Only the listing sync may create a stock picture for another account'
            using errcode = '42501';
    end if;

    select i.id, i.owner_id, i.catalogue_id, i.status, i.sale_intent, i.grading_company, i.grade,
           p.product_type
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
    if p_language is null or pg_catalog.length(p_language) > 40
       or pg_catalog.length(coalesce(p_variant, '')) > 200 or pg_catalog.length(coalesce(p_alt, '')) > 500 then
        raise exception 'Invalid picture details' using errcode = '22023';
    end if;

    if p_url ~ '^https://tcgplayer-cdn[.]tcgplayer[.]com/product/[1-9][0-9]{0,9}_(200w|400w|in_1000x1000)[.]jpg$' then
        if not exists (
            select 1 from tcg.reference_cards r
              join tcg.reference_image_mirrors m
                on (m.provider, m.system_code, m.language, m.provider_id)
                 = (r.provider, r.system_code, r.language, r.provider_id)
             where r.provider = 'TCGdex' and r.system_code = 'POKEMON_TCG'
               and r.language = p_language and r.image_url = p_url
               and m.source_url = p_url and m.status = 'VERIFIED' and m.object_key is not null) then
            raise exception 'No stored copy of this library picture' using errcode = '22023';
        end if;
        v_kind := 'TCGPLAYER';
        v_provider := 'TCGplayer product picture (TCGCSV catalogue), Drop Rate stored copy';
        v_described := 'TCGplayer product picture filled from the TCGCSV catalogue export';
    elsif p_url ~ '^https://stock-photos[.]gletech[.]com/Soccer/[0-9]{4}(-[0-9]{2})?/[1-9][0-9]{0,9}/front_[1-9][0-9]{0,11}[.]jpg$' then
        v_checklist := pg_catalog.substring(p_url, 'front_([1-9][0-9]{0,11})[.]jpg$');
        if p_language <> 'English' or not exists (
            select 1 from tcg.reference_image_mirrors m
             where (m.provider, m.system_code, m.language, m.provider_id)
                 = ('sportscardchecklist', 'SPORTS_CARDS', 'English', 'sportscardchecklist:' || v_checklist)
               and m.source_url = p_url and m.status = 'VERIFIED' and m.object_key is not null) then
            raise exception 'No stored copy of this checklist picture' using errcode = '22023';
        end if;
        if not exists (
            select 1 from tcg.catalogue_product_profiles cp
             where cp.catalogue_id = v_item.catalogue_id and cp.system_code = 'SPORTS_CARDS'
               and cp.attributes ->> 'reference_provider' = 'sportscardchecklist'
               and cp.attributes ->> 'reference_key' = 'x:' || pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
                     '["sportscardchecklist","SPORTS_CARDS","English","sportscardchecklist:' || v_checklist || '"]',
                     'UTF8')), 'hex')) then
            raise exception 'This card is not linked to that checklist card' using errcode = '22023';
        end if;
        v_kind := 'FOOTBALL';
        v_provider := 'Sports Card Checklist front picture, Drop Rate stored copy';
        v_described := 'Sports Card Checklist front picture of exactly this card';
    else
        raise exception 'Picture is not a stored-copy listing source' using errcode = '22023';
    end if;

    insert into tcg.media_assets(
        owner_id, catalogue_id, scope, side, source_type, rights_tier, source_provider, provider_asset_id,
        source_reference, public_source_url, permission_evidence_url, media_language, media_variant,
        rights_status, rights_basis, approval_status, approved_by_user_id, approved_at, alt_text,
        created_by_user_id, rights_verified_at, source_status, source_status_note, source_checked_at)
    values (
        p_owner_id, v_item.catalogue_id, 'CANONICAL_CARD', 'FRONT', 'LICENSED_PROVIDER', 'STOREFRONT_ALLOWED',
        v_provider, 'catalogue:' || v_item.catalogue_id::text,
        pg_catalog.left(v_described || ' for ' || coalesce(nullif(p_alt, ''), 'card'), 500),
        p_url, 'https://www.legislation.gov.uk/ukpga/1988/48/section/63', p_language, coalesce(p_variant, ''),
        'VERIFIED',
        'Stock catalogue picture used only to advertise the sale of this genuine physical card '
        '(UK CDPA 1988 s63). Approved automatically under the owner''s rule of 29 Nov 2026; '
        'not approved for social, merchandise, AI training or unrelated marketing.',
        'APPROVED', v_actor, pg_catalog.clock_timestamp(), coalesce(nullif(p_alt, ''), 'Card front'),
        v_actor, pg_catalog.clock_timestamp(), 'ACTIVE',
        pg_catalog.left(v_described || ' (' || pg_catalog.split_part(p_url, '/', 3)
            || '); listed only from Drop Rate''s stored copy, never by its address; approved automatically at '
            || 'listing (owner rule 29 Nov 2026; source confirmed 14 Dec 2026); created by the listing sync', 1000),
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
                                          'catalogue_id', v_item.catalogue_id, 'public_source_url', p_url,
                                          'source', v_kind, 'stored_copy_only', true));
    return v_id;
end;
$create$;

revoke all on function tcg.create_mirrored_stock_picture(uuid, uuid, text, text, text, text)
    from public, anon, authenticated;
grant execute on function tcg.create_mirrored_stock_picture(uuid, uuid, text, text, text, text) to tcg_api;

commit;
