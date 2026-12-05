-- Fix: saving a slab's grader photo as its listing picture failed for both ACE 590532 slabs
-- (5 Dec 2026, Apply on the Founders page saved 0).
--
-- 1. UniqueViolation: media_assets_inventory_live_side_uidx allows one live INVENTORY_ITEM row per
--    owner, item and side, so a grader FRONT photo could not sit beside the seller's own FRONT
--    photo. Grader photos (OFFICIAL_PROVIDER, GRADED_SLAB) now have their own one-per-side index;
--    every other item photo keeps exactly the old rule under the old index name.
-- 2. RaiseError "Media owner and physical identity cannot be reassigned": the
--    media_asset_identity_immutable trigger forbids changing a row's rights_tier, so the promote
--    path cannot update an INTERNAL_REFERENCE_ONLY grader row. It now revokes that row (with who,
--    when and why) and inserts the STOREFRONT_ALLOWED row, keeping its ready Shopify file.
--
-- Rollback:
--   drop index tcg.media_assets_inventory_grader_live_side_uidx;
--   drop index tcg.media_assets_inventory_live_side_uidx;
--   create unique index media_assets_inventory_live_side_uidx on tcg.media_assets(owner_id,inventory_id,side)
--     where scope='INVENTORY_ITEM' and approval_status <> 'REJECTED' and shopify_file_status <> 'FAILED';
--   and restore tcg.save_slab_grader_photo from 20261205210000.

begin;

drop index if exists tcg.media_assets_inventory_live_side_uidx;

create unique index media_assets_inventory_live_side_uidx
    on tcg.media_assets(owner_id, inventory_id, side)
    where scope = 'INVENTORY_ITEM'
      and approval_status <> 'REJECTED'
      and shopify_file_status <> 'FAILED'
      and not (source_type = 'OFFICIAL_PROVIDER' and coalesce(capture_context, '') = 'GRADED_SLAB');

create unique index if not exists media_assets_inventory_grader_live_side_uidx
    on tcg.media_assets(owner_id, inventory_id, side)
    where scope = 'INVENTORY_ITEM'
      and source_type = 'OFFICIAL_PROVIDER'
      and coalesce(capture_context, '') = 'GRADED_SLAB'
      and approval_status <> 'REJECTED'
      and shopify_file_status <> 'FAILED'
      and source_status <> 'REVOKED';

create or replace function tcg.save_slab_grader_photo(
    p_inventory_id uuid,
    p_provider text,
    p_certificate text,
    p_side text,
    p_url text,
    p_source_reference text,
    p_alt text,
    p_language text,
    p_rights_basis text
) returns uuid
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $$
declare
    v_item record;
    v_old record;
    v_id uuid;
    v_user uuid := tcg.current_user_id();
    v_ready boolean;
begin
    select i.id, i.owner_id, upper(btrim(i.grading_company)) as grader,
           regexp_replace(btrim(coalesce(i.certificate_number, '')), '[[:space:]-]+', '', 'g') as certificate
      into v_item
      from tcg.inventory_items i where i.id = p_inventory_id;
    if not found then
        raise exception 'slab grader photo: inventory item not found';
    end if;
    if not tcg.slab_grader_photo_caller_allowed(v_item.owner_id) then
        raise exception 'slab grader photo: not allowed for this account';
    end if;
    if p_provider not in ('PSA', 'ACE') or v_item.grader is distinct from p_provider
       or v_item.certificate is distinct from p_certificate or length(p_certificate) < 6 then
        raise exception 'slab grader photo: grader and certificate do not match the item';
    end if;
    if p_side not in ('FRONT', 'BACK') then
        raise exception 'slab grader photo: side must be FRONT or BACK';
    end if;
    if not (
        (p_provider = 'ACE' and p_url = 'https://collectible-images.ams3.cdn.digitaloceanspaces.com/public/collectible/'
             || p_certificate || '/' || p_certificate || '_' || lower(p_side) || '.webp')
        or (p_provider = 'PSA' and p_url ~ '^https://(d1htnxwo4o0jhw\.cloudfront\.net|([a-z0-9-]+\.)*psacard\.com)/[^[:space:]]+$')
    ) then
        raise exception 'slab grader photo: not the grader''s own image of this certificate';
    end if;
    if nullif(btrim(p_rights_basis), '') is null or nullif(btrim(p_alt), '') is null then
        raise exception 'slab grader photo: rights basis and alt text are required';
    end if;

    -- The live grader row for this item, side and certificate (any id format).
    select m.* into v_old
      from tcg.media_assets m
     where m.inventory_id = p_inventory_id and m.scope = 'INVENTORY_ITEM'
       and m.source_type = 'OFFICIAL_PROVIDER' and m.capture_context = 'GRADED_SLAB'
       and m.side = p_side and upper(btrim(m.source_provider)) = p_provider
       and position(p_certificate in coalesce(m.provider_asset_id, '')) > 0
       and m.revoked_at is null and m.source_status = 'ACTIVE'
       and m.approval_status <> 'REJECTED' and m.shopify_file_status <> 'FAILED'
     order by m.created_at, m.id
     limit 1;
    if found and v_old.rights_tier = 'STOREFRONT_ALLOWED' then
        return v_old.id;
    end if;
    v_ready := found and v_old.shopify_file_status = 'READY' and nullif(btrim(v_old.shopify_file_gid), '') is not null;
    if found then
        -- A row's rights tier cannot change (media_asset_identity_immutable): retire it, with a reason.
        update tcg.media_assets
           set source_status = 'REVOKED', revoked_at = clock_timestamp(), revoked_by_user_id = v_user,
               revocation_reason = 'Replaced by this slab''s listing-picture row (owner decision 5 Dec 2026)',
               version = version + 1, updated_at = clock_timestamp()
         where id = v_old.id;
    end if;

    insert into tcg.media_assets (
        owner_id, inventory_id, scope, media_kind, side, capture_context,
        source_type, source_provider, source_reference, provider_asset_id, public_source_url,
        rights_tier, rights_status, rights_basis, rights_verified_at,
        approval_status, approved_by_user_id, approved_at, alt_text, media_language,
        created_by_user_id, source_status, source_checked_at, source_status_note,
        shopify_file_status, shopify_file_gid, shopify_cdn_url
    ) values (
        v_item.owner_id, p_inventory_id, 'INVENTORY_ITEM', 'IMAGE', p_side, 'GRADED_SLAB',
        'OFFICIAL_PROVIDER', p_provider, left(p_source_reference, 500),
        lower(p_provider) || '-certificate:' || p_certificate || ':' || lower(p_side), p_url,
        'STOREFRONT_ALLOWED', 'VERIFIED', p_rights_basis, clock_timestamp(),
        'APPROVED', v_user, clock_timestamp(), left(p_alt, 300),
        coalesce(nullif(btrim(p_language), ''), case when v_ready then v_old.media_language end),
        v_user, 'ACTIVE', clock_timestamp(),
        case when v_ready then 'Listing picture (owner decision 5 Dec 2026); replaces reference row ' || v_old.id
             else 'Listing picture (owner decision 5 Dec 2026)' end,
        case when v_ready then 'READY' else 'NOT_UPLOADED' end,
        case when v_ready then v_old.shopify_file_gid end,
        case when v_ready then v_old.shopify_cdn_url end
    ) returning id into v_id;
    return v_id;
end;
$$;

revoke all on function tcg.save_slab_grader_photo(uuid, text, text, text, text, text, text, text, text) from public, anon, authenticated;
grant execute on function tcg.save_slab_grader_photo(uuid, text, text, text, text, text, text, text, text) to tcg_api;

commit;
