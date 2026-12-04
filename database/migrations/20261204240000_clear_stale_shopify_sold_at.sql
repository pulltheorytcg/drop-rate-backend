begin;

-- Two Shopify links still carry the sale date of a 30 Sep 2026 test order
-- that was cancelled (#1003) or refunded (#1004) and restocked. The cards are
-- unsold and correctly APPROVED / FOR_SALE, and the sale and refund lines
-- net to zero. The old restock path put the link back to PUBLISHED but left
-- sold_at set; today's path archives the link instead (shopify_pipeline
-- refund restock). A stale sold_at hides the copy from the copy-group and
-- picture-backfill jobs; Shopify allocation ignores it, so no double sale.
--
-- Dry run (4 Dec 2026): exactly 2 rows, inventory 1e4380d8... and f0a6e995...
-- Only a link that is PUBLISHED, whose card is APPROVED and FOR_SALE, and
-- whose every order line is on a CANCELLED or REFUNDED order is cleared.
-- Each change is written to tcg.audit_events (old and new sold_at); nothing is deleted.

with cleared as (
    update tcg.shopify_inventory_links l
       set sold_at = null, version = l.version + 1, last_synced_at = clock_timestamp()
      from tcg.inventory_items i, tcg.shopify_inventory_links before
     where i.id = l.inventory_id
       and before.id = l.id
       and l.sold_at is not null
       and l.sync_state = 'PUBLISHED'
       and i.status = 'APPROVED' and i.sale_intent = 'FOR_SALE'
       and exists (select 1 from tcg.order_items oi where oi.inventory_id = i.id)
       and not exists (select 1 from tcg.order_items oi join tcg.orders o on o.id = oi.order_id
                       where oi.inventory_id = i.id and o.status not in ('CANCELLED', 'REFUNDED'))
    returning l.id, l.inventory_id, before.sold_at as old_sold_at
)
insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
select 'migration:20261204240000', null, 'SHOPIFY_STALE_SOLD_AT_CLEARED', 'shopify_inventory_links', id,
       jsonb_build_object('sold_at', old_sold_at, 'inventory_id', inventory_id),
       jsonb_build_object('sold_at', null, 'reason', 'order cancelled or refunded and restocked')
  from cleared;

do $check$
begin
    if (select count(*) from tcg.shopify_inventory_links where sold_at is not null and sync_state = 'PUBLISHED') <> 0 then
        raise exception 'A published Shopify link still carries a sale date';
    end if;
end
$check$;

commit;
