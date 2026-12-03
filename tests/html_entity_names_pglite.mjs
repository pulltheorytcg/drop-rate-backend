// Fix 5 (3 Dec 2026): the data repair 20261203153500 in a disposable in-memory
// PostgreSQL (PGlite). No network, Supabase project or credentials are used.
// Checks: exact rows only, decoded values, Fusion rarity receipt kept in step,
// one audit row per changed reference card (trigger audit for catalogue rows),
// collision guard, idempotent second run, clean rows untouched.
import { PGlite } from '../tools/history-archive-verify/node_modules/@electric-sql/pglite/dist/index.js';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const migration = await readFile(new URL(
  '../database/migrations/20261203153500_decode_html_entities_in_card_names.sql', import.meta.url), 'utf8');

const db = new PGlite();
await db.waitReady;
try {
  await db.exec(`
    create schema tcg;
    create table tcg.audit_events(
      id bigserial primary key, occurred_at timestamptz not null default clock_timestamp(),
      actor text not null, request_id text, action text not null, entity_type text not null,
      entity_id uuid not null, old_values jsonb, new_values jsonb);
    create function tcg.audit_change() returns trigger language plpgsql as $$
    begin
      insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
      values (coalesce(nullif(current_setting('tcg.user_id', true), ''), session_user::text),
              nullif(current_setting('tcg.request_id', true), ''), TG_OP, TG_TABLE_NAME,
              case when TG_OP = 'DELETE' then OLD.id else NEW.id end,
              case when TG_OP = 'INSERT' then null else to_jsonb(OLD) end,
              case when TG_OP = 'DELETE' then null else to_jsonb(NEW) end);
      return null;
    end $$;
    create table tcg.catalogue_products(
      id uuid primary key, identity_key text not null unique, product_type text not null,
      game text not null, name text not null, set_name text, card_number text, variant text,
      rarity text, language text, created_at timestamptz not null default now());
    create trigger catalogue_audit after insert or delete or update on tcg.catalogue_products
      for each row execute function tcg.audit_change();
    create table tcg.reference_cards(
      provider text not null, system_code text not null, language text not null,
      provider_id text not null, set_id text not null, name text not null, card_number text,
      rarity text, evidence jsonb not null default '{}', refreshed_at timestamptz not null default '2026-12-03T04:00:00Z',
      primary key(provider, system_code, language, provider_id));
  `);
  await db.exec(`
    insert into tcg.catalogue_products(id, identity_key, product_type, game, name, set_name, card_number, variant, language) values
     ('00000000-0000-4000-8000-000000000001','k1','CARD','One Piece','Kid &amp; Killer','Promotion card','EB01-003','EB01-003_p2','English'),
     ('00000000-0000-4000-8000-000000000002','k2','CARD','One Piece','Chaka &amp; Pell','BOOSTER PACK','EB04-023','EB04-023','English'),
     ('00000000-0000-4000-8000-000000000003','k3','CARD','One Piece','Kid & Killer','Promotion card','EB01-003','EB01-003','English'),
     -- collides with 5 once decoded: same type, game, language, number, set, variant
     ('00000000-0000-4000-8000-000000000004','k4','CARD','One Piece','Nami &amp; Robin','ST','ST01-001','ST01-001','English'),
     ('00000000-0000-4000-8000-000000000005','k5','CARD','One Piece','Nami & Robin','ST','ST01-001','ST01-001','English'),
     ('00000000-0000-4000-8000-000000000006','k6','CARD','Pokemon','Plain Name','Base','1/102','','English');
    insert into tcg.reference_cards(provider, system_code, language, provider_id, set_id, name, card_number, rarity, evidence) values
     ('Punk Records','ONE_PIECE_CARD_GAME','English','EB01-003_p2','569901','Kid &amp; Killer','EB01-003',null,'{"printing_id":"EB01-003_p2"}'),
     ('Punk Records','ONE_PIECE_CARD_GAME','Japanese','EB01-003','569901','Kid &amp; Killer','EB01-003',null,'{}'),
     ('Bandai Official','DRAGON_BALL_SUPER_FUSION_WORLD','English','583003:FB03-101','583003','Babidi&#039;s Spaceship','FB03-101','UC',
      '{"provider_variant":"","rarity_reference":{"rarity":"UC","verification":"BANDAI_OFFICIAL_FILTERED_RARITY_V1","reference_identity":{"name":"Babidi&#039;s Spaceship","set_id":"583003","language":"English"}}}'),
     ('Bandai Official','DRAGON_BALL_SUPER_FUSION_WORLD','English','583901:FB03-101_p1','583901','Babidi&#039;s Spaceship','FB03-101',null,'{"provider_variant":"_p1"}'),
     ('Test','T','English','dbl','s','A &amp;amp; B &#x27;hex&#x27; &quot;q&quot; &lt;x&gt;','1',null,'{}'),
     ('Test','T','English','unknown','s','Tom &copy; Jerry','2',null,'{}'),
     ('Test','T','English','bad-code','s','Zero &#0; here','3',null,'{}'),
     ('Test','T','English','plain','s','Kid & Killer','4',null,'{}');
  `);

  const run = () => db.exec(migration);
  await run();

  const cat = Object.fromEntries((await db.query('select id, name, set_name from tcg.catalogue_products order by id')).rows
    .map(r => [r.id.slice(-1), r]));
  assert.equal(cat['1'].name, 'Kid & Killer');
  assert.equal(cat['2'].name, 'Chaka & Pell');
  assert.equal(cat['3'].name, 'Kid & Killer');
  assert.equal(cat['4'].name, 'Nami &amp; Robin', 'collision guard leaves the row alone');
  assert.equal(cat['5'].name, 'Nami & Robin');
  assert.equal(cat['6'].name, 'Plain Name');

  const ref = Object.fromEntries((await db.query(
    'select language, provider_id, name, evidence, refreshed_at from tcg.reference_cards')).rows
    .map(r => [r.language + ':' + r.provider_id, r]));
  assert.equal(ref['English:EB01-003_p2'].name, 'Kid & Killer');
  assert.deepEqual(ref['English:EB01-003_p2'].evidence, { printing_id: 'EB01-003_p2' });
  assert.equal(ref['Japanese:EB01-003'].name, 'Kid & Killer');
  assert.equal(ref['English:583003:FB03-101'].name, "Babidi's Spaceship");
  assert.equal(ref['English:583003:FB03-101'].evidence.rarity_reference.reference_identity.name, "Babidi's Spaceship");
  assert.equal(ref['English:583003:FB03-101'].evidence.rarity_reference.rarity, 'UC');
  assert.equal(ref['English:583901:FB03-101_p1'].name, "Babidi's Spaceship");
  assert.deepEqual(ref['English:583901:FB03-101_p1'].evidence, { provider_variant: '_p1' });
  assert.equal(ref['English:dbl'].name, `A & B 'hex' "q" <x>`);
  assert.equal(ref['English:unknown'].name, 'Tom &copy; Jerry', 'unknown names are not guessed');
  assert.equal(ref['English:bad-code'].name, 'Zero &#0; here', 'invalid code point left as is');
  assert.equal(ref['English:plain'].name, 'Kid & Killer');
  assert.equal(new Date(ref['English:EB01-003_p2'].refreshed_at).toISOString(), '2026-12-03T04:00:00.000Z');

  const audit = (await db.query(`select entity_type, action, request_id, old_values, new_values
    from tcg.audit_events order by id`)).rows;
  const catalogueAudit = audit.filter(a => a.entity_type === 'catalogue_products');
  const referenceAudit = audit.filter(a => a.entity_type === 'reference_cards');
  assert.equal(catalogueAudit.length, 2 + 6, 'six seed inserts plus two decoded updates');
  const updates = catalogueAudit.filter(a => a.action === 'UPDATE');
  assert.deepEqual(updates.map(a => [a.old_values.name, a.new_values.name]).sort(),
    [['Chaka &amp; Pell', 'Chaka & Pell'], ['Kid &amp; Killer', 'Kid & Killer']]);
  for (const a of [...updates, ...referenceAudit]) {
    assert.equal(a.request_id, 'migration:20261203153500_decode_html_entities_in_card_names');
  }
  assert.equal(referenceAudit.length, 5, 'one audit row per changed reference card');
  const fusion = referenceAudit.find(a => a.old_values.provider_id === '583003:FB03-101');
  assert.equal(fusion.old_values.name, 'Babidi&#039;s Spaceship');
  assert.equal(fusion.new_values.name, "Babidi's Spaceship");
  assert.equal(fusion.old_values.rarity_receipt_name, 'Babidi&#039;s Spaceship');
  assert.equal(fusion.new_values.rarity_receipt_name, "Babidi's Spaceship");

  // Idempotent: a second run changes nothing and writes no audit rows.
  const before = (await db.query('select count(*)::int as n from tcg.audit_events')).rows[0].n;
  await run();
  const after = (await db.query('select count(*)::int as n from tcg.audit_events')).rows[0].n;
  assert.equal(after, before);
  assert.equal((await db.query("select name from tcg.reference_cards where provider_id='dbl'")).rows[0].name,
    `A & B 'hex' "q" <x>`);
  // The helper function is session-only and dropped at the end.
  assert.equal((await db.query("select count(*)::int as n from pg_proc where proname='fix5_decode_entities'")).rows[0].n, 0);
  console.log('html entity name repair: ok');
} finally {
  await db.close();
}
