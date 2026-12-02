-- Plan 23 WP-S (scan foundation). NOT APPLIED: awaiting the owner's yes.
--
-- Problem: when a seller confirms a card from the storage-file catalogue
-- (Magic, Yu-Gi-Oh!, Lorcana), the app creates tcg.catalogue_products and
-- tcg_private.r2_first_catalogue_links rows but no
-- tcg.catalogue_product_profiles row. Recognition finds catalogue cards by
-- joining that profile on its game (system_code), so a confirmed card stays
-- invisible to later scans and cannot be recorded as a scan correction.
--
-- Today only a platform admin may insert a profile (policy api_insert), plus
-- the two narrow seller policies for books and for sports cards/figures. This
-- adds a third narrow policy and nothing else: no table, column, grant, trigger
-- or existing policy changes; no row is written, changed or deleted.
--
-- What a signed-in seller may insert, and only this:
--   * a CARD profile in status NEEDS_REVIEW (never STRUCTURED or VERIFIED);
--   * for a catalogue product that already has its own storage-file link;
--   * in exactly that link's game, naming exactly that link's reference key;
--   * with no set, printing, region or release-date claims.
-- Sellers still cannot update or delete any profile. The existing validation
-- trigger (CARD product, TCG system) still runs on every insert.
--
-- Safe in either order: until this is applied the app keeps working as it
-- does today (the profile insert is refused, logged and skipped; the card is
-- still added). After it is applied the profile row is written as well.
--
-- Rollback: drop policy r2_first_reference_profile_insert on tcg.catalogue_product_profiles;

begin;

create policy r2_first_reference_profile_insert on tcg.catalogue_product_profiles
for insert to tcg_api with check (
    (select tcg.current_access_role()) is not null
    and collectible_type='CARD'
    and identity_status='NEEDS_REVIEW'
    and attributes->>'identity_source'='R2_FIRST_REFERENCE'
    and set_code is null and printing_code is null
    and release_region is null and release_date is null
    and exists(
        select 1
        from tcg_private.r2_first_catalogue_links l
        join tcg.catalogue_products p on p.id=l.catalogue_id
        where l.catalogue_id=catalogue_product_profiles.catalogue_id
          and l.system_code=catalogue_product_profiles.system_code
          and l.reference_key=catalogue_product_profiles.attributes->>'reference_key'
          and p.product_type='CARD'
          and p.identity_key='r2:v1:' || substring(l.reference_key from 3)
    )
);

comment on policy r2_first_reference_profile_insert on tcg.catalogue_product_profiles is
    'Plan 23 WP-S: a seller-confirmed storage-file card gets a NEEDS_REVIEW game profile so scans can see it. Never an identity approval.';

commit;
