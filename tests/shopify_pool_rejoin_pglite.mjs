// Pool re-join (3 Dec 2026): migration 20261203194500 in a disposable in-memory
// PostgreSQL (PGlite). No network, Supabase project or credentials are used.
// Checks: the context counts live copies of every owner; ARCHIVED -> PUBLISHED
// only when the caller counted exactly the live members at their versions and
// every price agrees; a retry is a no-op; another owner's row is never changed;
// a stranger is refused; detach repoints only when no copy is live on the
// vanished product; every change is audited.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const modulePath = process.env.PGLITE_MODULE
  ?? new URL('../tools/history-archive-verify/node_modules/@electric-sql/pglite/dist/index.js', import.meta.url).href;
const { PGlite } = await import(modulePath);
const migration = await readFile(new URL(
  '../database/migrations/20261203194500_shopify_pool_rejoin.sql', import.meta.url), 'utf8');

const OWNER = '00000000-0000-4000-8000-0000000000a1';
const OTHER_OWNER = '00000000-0000-4000-8000-0000000000a2';
const USER = '00000000-0000-4000-8000-0000000000b1';
const STRANGER = '00000000-0000-4000-8000-0000000000b9';
const OWN_ITEM = '00000000-0000-4000-8000-0000000000c1';
const OUR_LIVE_ITEM = '00000000-0000-4000-8000-0000000000c2';
const THEIR_LIVE_ITEM = '00000000-0000-4000-8000-0000000000c3';
const OWN_LINK = '00000000-0000-4000-8000-0000000000d1';
const OUR_LIVE_LINK = '00000000-0000-4000-8000-0000000000d2';
const THEIR_LIVE_LINK = '00000000-0000-4000-8000-0000000000d3';
const KEY = 'shopify-pool:' + 'c'.repeat(64);

const db = new PGlite();
await db.waitReady;
try {
  await db.exec(`
    do $$ begin
      create role tcg_api; create role anon; create role authenticated; create role service_role;
    exception when duplicate_object then null; end $$;
    create schema tcg;
    create function tcg.current_user_id() returns uuid language sql stable as
      $$ select nullif(current_setting('tcg.user_id', true), '')::uuid $$;
    create function tcg.is_platform_admin() returns boolean language sql stable as $$ select false $$;
    create table tcg.owner_memberships(user_id uuid, owner_id uuid, active boolean, role text);
    create table tcg.automation_events(id uuid primary key, owner_id uuid, event_type text, schema_version int,
      status text, aggregate_type text, aggregate_id text, idempotency_key text, payload jsonb);
    create table tcg.inventory_items(id uuid primary key, owner_id uuid not null, status text, sale_intent text,
      version int not null, store_price_minor bigint);
    create table tcg.listing_inventory_members(inventory_id uuid, state text);
    create table tcg.shopify_inventory_links(
      id uuid primary key, inventory_id uuid not null unique, owner_id uuid not null, listing_key text not null,
      allocation_priority int not null, shop_domain text, shopify_product_gid text, shopify_variant_gid text,
      shopify_inventory_item_gid text, shopify_location_gid text, shopify_publication_gid text, sku text,
      sync_state text, test_mode boolean default false, synced_price_minor bigint,
      last_synced_at timestamptz, version int not null default 1,
      reserved_order_reference text, reserved_line_reference text,
      unique(listing_key, allocation_priority));
    create table tcg.audit_events(id bigserial primary key, actor text not null, request_id text, action text not null,
      entity_type text not null, entity_id uuid not null, old_values jsonb, new_values jsonb);
    create function tcg.shopify_publication_user_allowed(p_owner_id uuid, p_user_id uuid) returns boolean
      language sql stable as $$
        select coalesce(p_user_id is not null and p_user_id = tcg.current_user_id() and exists(
          select 1 from tcg.owner_memberships om where om.user_id=p_user_id and om.owner_id=p_owner_id
            and om.active and om.role in ('OWNER','PLATFORM_ADMIN')), false) $$;
    insert into tcg.owner_memberships values ('${USER}','${OWNER}',true,'OWNER');
    insert into tcg.inventory_items values
      ('${OWN_ITEM}','${OWNER}','APPROVED','FOR_SALE',7,100),
      ('${OUR_LIVE_ITEM}','${OWNER}','APPROVED','FOR_SALE',2,100),
      ('${THEIR_LIVE_ITEM}','${OTHER_OWNER}','APPROVED','FOR_SALE',2,100);
    insert into tcg.shopify_inventory_links(id,inventory_id,owner_id,listing_key,allocation_priority,shop_domain,
      shopify_product_gid,shopify_variant_gid,shopify_inventory_item_gid,shopify_location_gid,shopify_publication_gid,
      sku,sync_state,synced_price_minor,version) values
      ('${OWN_LINK}','${OWN_ITEM}','${OWNER}','${KEY}',1,'shop','P','V','I','L','PUB','DRP-X','ARCHIVED',100,4),
      ('${OUR_LIVE_LINK}','${OUR_LIVE_ITEM}','${OWNER}','${KEY}',2,'shop','P','V','I','L','PUB','DRP-X','PUBLISHED',100,3),
      ('${THEIR_LIVE_LINK}','${THEIR_LIVE_ITEM}','${OTHER_OWNER}','${KEY}',3,'shop','P','V','I','L','PUB','DRP-X','PUBLISHED',100,3);
  `);
  await db.exec(migration);
  await db.query("select set_config('tcg.user_id', $1, false)", [USER]);

  const context = (await db.query('select tcg.shopify_pool_rejoin_context($1,$2,7,$3,null) as c',
    [OWN_ITEM, OWNER, USER])).rows[0].c;
  assert.equal(context.link.sync_state, 'ARCHIVED');
  assert.deepEqual(context.members.map(m => m.link_id).sort(), [OUR_LIVE_LINK, THEIR_LIVE_LINK],
    'live copies of every owner are counted');
  assert.ok(!('owner_id' in context.members[0]), 'no owner data leaves the function');

  const rejoin = (members, { price = 100, linkVersion = 4, user = USER } = {}) => db.query(
    'select tcg.rejoin_shopify_raw_pool_member($1,$2,7,$3,null,$4,$5,$6,$7,$8::jsonb) as l',
    [OWN_ITEM, OWNER, user, 'req', OWN_LINK, linkVersion, price, JSON.stringify(members)]);
  const all = [{ link_id: OUR_LIVE_LINK, version: 3 }, { link_id: THEIR_LIVE_LINK, version: 3 }];

  await assert.rejects(rejoin([all[0]]), /membership changed/, 'a missed live copy is refused');
  await assert.rejects(rejoin([all[0], { ...all[1], version: 2 }]), /member changed/, 'stale member version');
  await assert.rejects(rejoin(all, { price: 1066 }), /no longer publishable/, 'price differs from the pool');
  await assert.rejects(rejoin(all, { linkVersion: 3 }), /Only an archived pooled/, 'stale link version');
  await db.query("select set_config('tcg.user_id', $1, false)", [STRANGER]);
  await assert.rejects(rejoin(all, { user: STRANGER }), /item owner or a platform administrator/);
  await db.query("select set_config('tcg.user_id', $1, false)", [USER]);

  const before = (await db.query('select * from tcg.shopify_inventory_links where id=$1', [THEIR_LIVE_LINK])).rows[0];
  const joined = (await rejoin(all)).rows[0].l;
  assert.equal(joined.sync_state, 'PUBLISHED');
  assert.equal(joined.version, 5);
  assert.equal(joined.shopify_variant_gid, 'V');
  const after = (await db.query('select * from tcg.shopify_inventory_links where id=$1', [THEIR_LIVE_LINK])).rows[0];
  assert.deepEqual(after, before, "another owner's copy is untouched");
  const again = (await rejoin(all)).rows[0].l;
  assert.equal(again.version, 5, 'a retry changes nothing');
  const audits = (await db.query('select action, actor from tcg.audit_events')).rows;
  assert.deepEqual(audits, [{ action: 'SHOPIFY_RAW_POOL_MEMBER_REJOINED', actor: USER }]);

  // Detach: refused while copies are live on the vanished product, then allowed.
  await db.exec(`update tcg.shopify_inventory_links set sync_state='ARCHIVED', version=6 where id='${OWN_LINK}'`);
  const detach = () => db.query(
    `select tcg.relink_archived_shopify_link($1,$2,7,$3,null,'req',$4,6,'shop','P2','V2','I2','L','PUB','INV-OWN',100) as l`,
    [OWN_ITEM, OWNER, USER, OWN_LINK]);
  await assert.rejects(detach(), /still live on the pooled product/);
  await db.exec(`update tcg.shopify_inventory_links set sync_state='SOLD' where id in ('${OUR_LIVE_LINK}','${THEIR_LIVE_LINK}')`);
  const detached = (await detach()).rows[0].l;
  assert.equal(detached.listing_key, `inventory:${OWN_ITEM}`);
  assert.equal(detached.sync_state, 'DRAFT');
  assert.equal(detached.shopify_product_gid, 'P2');
  assert.equal(detached.allocation_priority, 1);
  assert.equal((await detach()).rows[0].l.version, detached.version, 'detach retry is a no-op');
  assert.equal((await db.query("select count(*)::int n from tcg.audit_events where action='SHOPIFY_RAW_POOL_LINK_DETACHED'")).rows[0].n, 1);

  // Single-copy archived link whose own product is gone (Pikachu case): the
  // link keeps its key and priority, points at the new product, audited.
  const SINGLE_ITEM = '00000000-0000-4000-8000-0000000000c9';
  const SINGLE_LINK = '00000000-0000-4000-8000-0000000000d9';
  await db.exec(`
    insert into tcg.inventory_items values ('${SINGLE_ITEM}','${OWNER}','APPROVED','FOR_SALE',12,813);
    insert into tcg.shopify_inventory_links(id,inventory_id,owner_id,listing_key,allocation_priority,shop_domain,
      shopify_product_gid,shopify_variant_gid,shopify_inventory_item_gid,shopify_location_gid,shopify_publication_gid,
      sku,sync_state,synced_price_minor,version) values
      ('${SINGLE_LINK}','${SINGLE_ITEM}','${OWNER}','catalogue:${SINGLE_ITEM}',1,'shop','OLDP','OLDV','OLDI','L','PUB',
       'INV-S','ARCHIVED',813,3);`);
  const relinkSingle = (version = 3) => db.query(
    `select tcg.relink_archived_shopify_link($1,$2,12,$3,null,'req',$4,$5,'shop','NEWP','NEWV','NEWI','L','PUB','INV-S',813) as l`,
    [SINGLE_ITEM, OWNER, USER, SINGLE_LINK, version]);
  await assert.rejects(relinkSingle(2), /Only an archived Shopify link/, 'stale link version');
  const single = (await relinkSingle()).rows[0].l;
  assert.equal(single.listing_key, `catalogue:${SINGLE_ITEM}`);
  assert.equal(single.shopify_product_gid, 'NEWP');
  assert.equal(single.sync_state, 'DRAFT');
  assert.equal((await relinkSingle()).rows[0].l.version, single.version, 'relink retry is a no-op');
  assert.equal((await db.query("select count(*)::int n from tcg.audit_events where action='SHOPIFY_LINK_RELINKED'")).rows[0].n, 1);
  console.log('shopify_pool_rejoin_pglite: ok');
} finally {
  await db.close();
}
