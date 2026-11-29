-- Owner decision 29 Nov 2026: the owner may end a live eBay listing while the
-- card stays for sale on Shopify (first use: nine Dragon Ball Super £1 cards
-- whose small catalogue images eBay refuses on revision, so they cannot carry
-- the fee-covering price). Adds the OWNER_ENDED withdrawal reason; every other
-- transition is unchanged. Restore after a Shopify release still only applies
-- to SHOPIFY_RESERVED, so an owner-ended listing never comes back by itself.
--
-- Rollback: re-run the record_ebay_channel_result definition from
-- 20261030233511_ebay_background_channel_results.sql.

begin;

create or replace function tcg.record_ebay_channel_result(
 p_link uuid,p_version integer,p_state text,p_offer text,p_listing text,p_reason text,p_error text
) returns boolean language plpgsql security definer set search_path=pg_catalog,tcg as $function$
declare
 link tcg.ebay_inventory_links%rowtype;
 item tcg.inventory_items%rowtype;
begin
 select * into link from tcg.ebay_inventory_links where id=p_link for update;
 if not found or link.version<>p_version or link.state='SOLD' then return false; end if;
 select * into strict item from tcg.inventory_items where id=link.inventory_id and owner_id=link.owner_id;
 if p_state='WITHDRAWN' then
   if (link.state in ('LIVE','ERROR') and
     ((p_reason='PERSONAL_COLLECTION' and item.sale_intent='PERSONAL_COLLECTION')
      or (p_reason='SHOPIFY_RESERVED' and item.status='RESERVED')
      or (p_reason='SHOPIFY_SOLD' and item.status='SOLD')
      or p_reason='OWNER_ENDED')) is not true then return false; end if;
 elsif p_state='LIVE' then
   if nullif(btrim(p_listing),'') is null or not tcg.ebay_restore_ready(p_link) then return false; end if;
 elsif p_state='ERROR' then
   if link.state not in ('PUBLISHING','LIVE','WITHDRAWN','ERROR') or nullif(btrim(p_error),'') is null
     then return false; end if;
 else
   raise exception 'Unsupported eBay channel transition' using errcode='23514';
 end if;
 update tcg.ebay_inventory_links set state=p_state,
   offer_id=coalesce(nullif(btrim(p_offer),''),offer_id),
   listing_id=case when p_state='LIVE' then p_listing else listing_id end,
   withdrawal_reason=case when p_state='WITHDRAWN' then p_reason when p_state='LIVE' then null else withdrawal_reason end,
   withdrawn_at=case when p_state='WITHDRAWN' then clock_timestamp() when p_state='LIVE' then null else withdrawn_at end,
   last_verified_at=case when p_state in ('WITHDRAWN','LIVE') then clock_timestamp() else last_verified_at end,
   last_error_code=case when p_state='ERROR' then left(p_error,120) else null end,
   version=version+1,updated_at=clock_timestamp()
 where id=p_link and version=p_version;
 return found;
end;
$function$;

revoke all on function tcg.record_ebay_channel_result(uuid,integer,text,text,text,text,text) from public,anon,authenticated;
grant execute on function tcg.record_ebay_channel_result(uuid,integer,text,text,text,text,text) to tcg_api;

commit;
