-- A cancelled Shopify order must put the card back on eBay.
--
-- tcg.ebay_restore_ready required the eBay link's listed price to equal
-- store price x (1 + markup). Since the eBay price covers eBay's fees
-- (owner decision 29 Nov 2026, _ebay_listing_price in ebay_sales.py) the
-- listed price is higher than that, so the check was false for every
-- fee-covered listing and restore_ebay_after_shopify_release skipped them
-- without a word: the card went back on sale on Shopify only.
--
-- The fee rule lives in FastAPI settings, so the price comparison moves to
-- restore_ebay_after_shopify_release (it compares the link's listed price
-- with _ebay_listing_price for the current store price and flags the link
-- instead of publishing a stale price). Every other readiness check is
-- unchanged. No table, row, grant or policy changes.
--
-- Apply before or after the backend deploy: with the old function the new
-- backend flags the link (RESTORE_NOT_READY) instead of skipping silently.
--
-- Rollback: re-run the tcg.ebay_restore_ready definition from
-- 20261103184836_optional_seller_purchase_cost.sql.

begin;

create or replace function tcg.ebay_restore_ready(p_link uuid) returns boolean
language sql stable security definer set search_path=pg_catalog,tcg as $function$
 select exists(
   select 1 from tcg.ebay_inventory_links l
   join tcg.inventory_items i on i.id=l.inventory_id and i.owner_id=l.owner_id
   join tcg.owners o on o.id=i.owner_id and o.active
   where l.id=p_link and l.state='WITHDRAWN' and l.withdrawal_reason='SHOPIFY_RESERVED'
     and i.status='APPROVED' and i.sale_intent='FOR_SALE' and i.identity_confirmed
     and i.language is not null and i.storage_location_id is not null
     and i.store_price_minor>=100
     and ((i.grading_company is null and i.grade is null and i.condition='Near Mint'
           and i.condition_review_status='VERIFIED_NEAR_MINT')
       or (nullif(i.grading_company,'') is not null and nullif(i.grade,'') is not null
           and i.condition_review_status='VERIFIED_GRADED'))
     and exists(select 1 from tcg.shopify_shipping_profiles sp where sp.owner_id=i.owner_id
       and sp.active and sp.profile_key=case when nullif(i.grade,'') is not null then 'GRADED_CARD' else 'RAW_CARD' end)
     and (select count(distinct m.side) from tcg.media_assets m where m.owner_id=i.owner_id
       and m.inventory_id=i.id and m.scope='INVENTORY_ITEM' and m.media_kind='IMAGE'
       and m.side in ('FRONT','BACK') and m.rights_status='VERIFIED'
       and m.approval_status='APPROVED' and m.source_status='ACTIVE' and m.revoked_at is null
       and m.shopify_file_status='READY' and m.shopify_cdn_url is not null)=2
 );
$function$;
revoke all on function tcg.ebay_restore_ready(uuid) from public,anon,authenticated;
grant execute on function tcg.ebay_restore_ready(uuid) to tcg_api;

commit;
