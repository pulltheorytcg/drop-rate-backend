-- Whatnot ids are not always the documented decimal form (6 Dec 2026).
--
-- With the owner's new Seller API token, a live variant id failed the
-- documented pattern ^[1-9][0-9]{0,18}$. The client now accepts Whatnot's
-- real ids as a safe character set (whatnot_client._WHATNOT_ID_RE, #1390);
-- the same set is allowed here for every stored Whatnot id, so direct
-- listings, Whatnot orders and webhooks are not refused. Decimal ids already
-- stored still pass. Only the six CHECK constraints change; no data changes.
--
-- Rollback (only while every stored id is still decimal): put each check back as
--   check (<column> ~ '^[1-9][0-9]{0,18}$').

begin;

alter table tcg.whatnot_inventory_links drop constraint if exists whatnot_inventory_links_whatnot_product_id_check;
alter table tcg.whatnot_inventory_links add constraint whatnot_inventory_links_whatnot_product_id_check
  check (whatnot_product_id ~ '^[A-Za-z0-9_:=+/-]{1,200}$');
alter table tcg.whatnot_inventory_links drop constraint if exists whatnot_inventory_links_whatnot_variant_id_check;
alter table tcg.whatnot_inventory_links add constraint whatnot_inventory_links_whatnot_variant_id_check
  check (whatnot_variant_id ~ '^[A-Za-z0-9_:=+/-]{1,200}$');

alter table tcg.whatnot_order_item_links drop constraint if exists whatnot_order_item_links_whatnot_order_id_check;
alter table tcg.whatnot_order_item_links add constraint whatnot_order_item_links_whatnot_order_id_check
  check (whatnot_order_id ~ '^[A-Za-z0-9_:=+/-]{1,200}$');
alter table tcg.whatnot_order_item_links drop constraint if exists whatnot_order_item_links_whatnot_order_item_id_check;
alter table tcg.whatnot_order_item_links add constraint whatnot_order_item_links_whatnot_order_item_id_check
  check (whatnot_order_item_id ~ '^[A-Za-z0-9_:=+/-]{1,200}$');
alter table tcg.whatnot_order_item_links drop constraint if exists whatnot_order_item_links_whatnot_product_id_check;
alter table tcg.whatnot_order_item_links add constraint whatnot_order_item_links_whatnot_product_id_check
  check (whatnot_product_id ~ '^[A-Za-z0-9_:=+/-]{1,200}$');

alter table tcg.whatnot_webhook_events drop constraint if exists whatnot_webhook_events_whatnot_order_id_check;
alter table tcg.whatnot_webhook_events add constraint whatnot_webhook_events_whatnot_order_id_check
  check (whatnot_order_id ~ '^[A-Za-z0-9_:=+/-]{1,200}$');

commit;
