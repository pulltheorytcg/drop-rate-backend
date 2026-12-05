-- A slab's grader photo is its listing picture (owner decision, 5 Dec 2026).
--
-- The grader's own photo of that exact slab (ACE certificate page front image,
-- PSA API images) becomes the slab's first listing picture on Shopify and eBay
-- (and Whatnot through Shopify's Whatnot channel), with the stock card picture
-- second. Until now such a row was INTERNAL_REFERENCE_ONLY (owner collection
-- display only). The app checks, before calling these functions, that the
-- grader's verified record matches the chosen card's number and name.
--
-- Three narrow SECURITY DEFINER functions, callable by the item's own account
-- members or a platform admin (the listing sync and the backfill run as the
-- system admin), write only grader-photo rows:
--   * tcg.save_slab_grader_photo: create the row, or promote an existing grader
--     row for the same item, side and certificate, to STOREFRONT_ALLOWED. The
--     item's grader and certificate must be the ones given, and the URL must be
--     that grader's own image of that certificate (ACE exact path; PSA's image
--     hosts). The seller's scan photo can never be one: it is never a grader URL.
--   * tcg.record_slab_grader_photo_copy: record our own stored copy (object
--     store key and sha256) so a listing does not depend on the grader's CDN.
--   * tcg.record_slab_grader_photo_file: record the Shopify file made from it.
-- No table or policy changes; nothing is published here.
--
-- Rollback:
--   drop function tcg.save_slab_grader_photo(uuid, text, text, text, text, text, text, text, text);
--   drop function tcg.record_slab_grader_photo_copy(uuid, text, text, integer);
--   drop function tcg.record_slab_grader_photo_file(uuid, text, text, text, text);
--   drop function tcg.slab_grader_photo_source(uuid);
--   drop function tcg.slab_grader_photo_row_owner(uuid);
--   drop function tcg.slab_grader_photo_caller_allowed(uuid);
--   update tcg.media_assets set rights_tier = 'INTERNAL_REFERENCE_ONLY'
--    where source_type = 'OFFICIAL_PROVIDER' and capture_context = 'GRADED_SLAB' and scope = 'INVENTORY_ITEM';

begin;

create or replace function tcg.slab_grader_photo_caller_allowed(p_owner_id uuid)
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $$
    select tcg.current_user_id() is not null and (
        (select tcg.is_platform_admin())
        or exists (select 1 from tcg.owner_memberships om
                   where om.owner_id = p_owner_id and om.user_id = tcg.current_user_id() and om.active)
    )
$$;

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
    v_id uuid;
    v_user uuid := tcg.current_user_id();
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

    -- An existing grader row for this item, side and certificate (any id format) is promoted.
    select m.id into v_id
      from tcg.media_assets m
     where m.inventory_id = p_inventory_id and m.scope = 'INVENTORY_ITEM'
       and m.source_type = 'OFFICIAL_PROVIDER' and m.capture_context = 'GRADED_SLAB'
       and m.side = p_side and upper(btrim(m.source_provider)) = p_provider
       and position(p_certificate in coalesce(m.provider_asset_id, '')) > 0
       and m.revoked_at is null and m.source_status = 'ACTIVE'
     order by m.created_at, m.id
     limit 1;
    if v_id is not null then
        update tcg.media_assets m
           set rights_tier = 'STOREFRONT_ALLOWED', rights_status = 'VERIFIED', rights_basis = p_rights_basis,
               rights_verified_at = clock_timestamp(), approval_status = 'APPROVED',
               approved_by_user_id = coalesce(m.approved_by_user_id, v_user),
               approved_at = coalesce(m.approved_at, clock_timestamp()),
               alt_text = case when btrim(m.alt_text) = '' then p_alt else m.alt_text end,
               media_language = coalesce(m.media_language, nullif(btrim(p_language), '')),
               source_status_note = left(coalesce(m.source_status_note, '')
                   || ' · Listing picture (owner decision 5 Dec 2026)', 1000),
               version = m.version + 1, updated_at = clock_timestamp()
         where m.id = v_id and m.rights_tier <> 'STOREFRONT_ALLOWED';
        return v_id;
    end if;

    insert into tcg.media_assets (
        owner_id, inventory_id, scope, media_kind, side, capture_context,
        source_type, source_provider, source_reference, provider_asset_id, public_source_url,
        rights_tier, rights_status, rights_basis, rights_verified_at,
        approval_status, approved_by_user_id, approved_at, alt_text, media_language,
        created_by_user_id, source_status, source_checked_at, source_status_note
    ) values (
        v_item.owner_id, p_inventory_id, 'INVENTORY_ITEM', 'IMAGE', p_side, 'GRADED_SLAB',
        'OFFICIAL_PROVIDER', p_provider, left(p_source_reference, 500),
        lower(p_provider) || '-certificate:' || p_certificate || ':' || lower(p_side), p_url,
        'STOREFRONT_ALLOWED', 'VERIFIED', p_rights_basis, clock_timestamp(),
        'APPROVED', v_user, clock_timestamp(), left(p_alt, 300), nullif(btrim(p_language), ''),
        v_user, 'ACTIVE', clock_timestamp(), 'Listing picture (owner decision 5 Dec 2026)'
    ) returning id into v_id;
    return v_id;
end;
$$;

create or replace function tcg.slab_grader_photo_row_owner(p_media_id uuid)
returns uuid
language sql
stable
security definer
set search_path = pg_catalog, tcg
as $$
    select m.owner_id from tcg.media_assets m
     where m.id = p_media_id and m.scope = 'INVENTORY_ITEM' and m.source_type = 'OFFICIAL_PROVIDER'
       and m.capture_context = 'GRADED_SLAB' and m.rights_tier = 'STOREFRONT_ALLOWED'
       and m.approval_status = 'APPROVED' and m.rights_status = 'VERIFIED'
       and m.source_status = 'ACTIVE' and m.revoked_at is null
       and upper(btrim(m.source_provider)) in ('PSA', 'ACE')
$$;

-- What the copy step needs to read about one grader photo (the system admin is not an account member).
create or replace function tcg.slab_grader_photo_source(p_media_id uuid)
returns table (id uuid, public_source_url text, alt_text text, shopify_file_status text,
               shopify_file_gid text, content_sha256 text)
language plpgsql
stable
security definer
set search_path = pg_catalog, tcg
as $$
declare
    v_owner uuid := tcg.slab_grader_photo_row_owner(p_media_id);
begin
    if v_owner is null or not tcg.slab_grader_photo_caller_allowed(v_owner) then
        return;
    end if;
    return query
        select m.id, m.public_source_url, m.alt_text, m.shopify_file_status, m.shopify_file_gid, m.content_sha256
          from tcg.media_assets m where m.id = p_media_id;
end;
$$;

create or replace function tcg.record_slab_grader_photo_copy(
    p_media_id uuid,
    p_object_key text,
    p_sha256 text,
    p_size integer
) returns boolean
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $$
declare
    v_owner uuid := tcg.slab_grader_photo_row_owner(p_media_id);
begin
    if v_owner is null or not tcg.slab_grader_photo_caller_allowed(v_owner) then
        raise exception 'slab grader photo copy: not a listing grader photo this account may record';
    end if;
    insert into tcg.media_object_mirrors as mirror (media_asset_id, source_url, object_key, content_sha256, size_bytes)
    select m.id, m.public_source_url, p_object_key, p_sha256, p_size
      from tcg.media_assets m where m.id = p_media_id
    on conflict (media_asset_id) do update
       set source_url = excluded.source_url, object_key = excluded.object_key,
           content_sha256 = excluded.content_sha256, size_bytes = excluded.size_bytes,
           verified_at = clock_timestamp(), updated_at = clock_timestamp();
    update tcg.media_assets
       set content_sha256 = p_sha256, version = version + 1, updated_at = clock_timestamp()
     where id = p_media_id and content_sha256 is distinct from p_sha256;
    return true;
end;
$$;

create or replace function tcg.record_slab_grader_photo_file(
    p_media_id uuid,
    p_state text,
    p_file_gid text,
    p_cdn_url text,
    p_error text
) returns boolean
language plpgsql
security definer
set search_path = pg_catalog, tcg
as $$
declare
    v_owner uuid := tcg.slab_grader_photo_row_owner(p_media_id);
begin
    if v_owner is null or not tcg.slab_grader_photo_caller_allowed(v_owner) then
        raise exception 'slab grader photo file: not a listing grader photo this account may record';
    end if;
    if p_state not in ('UPLOADED', 'PROCESSING', 'READY', 'FAILED') or nullif(btrim(p_file_gid), '') is null then
        raise exception 'slab grader photo file: invalid Shopify file state';
    end if;
    update tcg.media_assets
       set shopify_file_status = p_state, shopify_file_gid = p_file_gid,
           shopify_cdn_url = coalesce(case when p_cdn_url ~ '^https://' then p_cdn_url end, shopify_cdn_url),
           shopify_error = left(p_error, 1000), version = version + 1, updated_at = clock_timestamp()
     where id = p_media_id;
    return true;
end;
$$;

revoke all on function tcg.slab_grader_photo_caller_allowed(uuid) from public, anon, authenticated;
revoke all on function tcg.slab_grader_photo_row_owner(uuid) from public, anon, authenticated;
revoke all on function tcg.slab_grader_photo_source(uuid) from public, anon, authenticated;
revoke all on function tcg.save_slab_grader_photo(uuid, text, text, text, text, text, text, text, text) from public, anon, authenticated;
revoke all on function tcg.record_slab_grader_photo_copy(uuid, text, text, integer) from public, anon, authenticated;
revoke all on function tcg.record_slab_grader_photo_file(uuid, text, text, text, text) from public, anon, authenticated;
grant execute on function tcg.slab_grader_photo_caller_allowed(uuid) to tcg_api;
grant execute on function tcg.slab_grader_photo_row_owner(uuid) to tcg_api;
grant execute on function tcg.slab_grader_photo_source(uuid) to tcg_api;
grant execute on function tcg.save_slab_grader_photo(uuid, text, text, text, text, text, text, text, text) to tcg_api;
grant execute on function tcg.record_slab_grader_photo_copy(uuid, text, text, integer) to tcg_api;
grant execute on function tcg.record_slab_grader_photo_file(uuid, text, text, text, text) to tcg_api;

commit;
