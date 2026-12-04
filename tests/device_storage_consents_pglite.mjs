// Plan 24-H part 3: migration 20261204100000 (tcg.device_storage_consents) in a
// disposable in-memory PostgreSQL (PGlite). No network, Supabase project or
// credentials are used. Checks: the app role records and reads only its own
// choices; the time is the database's; a choice cannot be changed or deleted
// by the app; another person's rows are invisible and cannot be forged; every
// insert and delete is audited; the browser roles have no access.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const modulePath = process.env.PGLITE_MODULE
  ?? new URL('../tools/history-archive-verify/node_modules/@electric-sql/pglite/dist/index.js', import.meta.url).href;
const { PGlite } = await import(modulePath);
const migration = await readFile(new URL(
  '../database/migrations/20261204100000_device_storage_consents.sql', import.meta.url), 'utf8');

const OWNER = '00000000-0000-4000-8000-0000000000a1';
const OTHER_OWNER = '00000000-0000-4000-8000-0000000000a2';
const USER = '00000000-0000-4000-8000-0000000000b1';
const OTHER_USER = '00000000-0000-4000-8000-0000000000b2';

const db = new PGlite();
await db.waitReady;
let checks = 0;
const refused = async (sql, pattern, label) => {
  await assert.rejects(db.exec(sql), pattern, label);
  await db.exec('rollback').catch(() => {});
  checks++;
};
const as = async (role, user, sql) => {
  await db.exec(`begin; set local role ${role}; select set_config('tcg.user_id', '${user}', true); select set_config('tcg.request_id', 'req-${user.slice(-2)}', true);`);
  try { const result = await db.query(sql); await db.exec('commit'); return result.rows; }
  catch (error) { await db.exec('rollback'); throw error; }
};
try {
  await db.exec(`
    do $$ begin
      create role tcg_api; create role anon; create role authenticated;
    exception when duplicate_object then null; end $$;
    create schema auth; create schema tcg;
    create table auth.users(id uuid primary key);
    create function tcg.current_user_id() returns uuid language sql stable as
      $$ select nullif(current_setting('tcg.user_id', true), '')::uuid $$;
    create table tcg.owners(id uuid primary key, user_id uuid);
    alter table tcg.owners enable row level security;
    create policy own_owner on tcg.owners for select to tcg_api using (user_id = tcg.current_user_id());
    create table tcg.audit_events(id bigserial primary key, actor text not null, request_id text, action text not null,
      entity_type text not null, entity_id uuid not null, old_values jsonb, new_values jsonb);
    grant usage on schema tcg to tcg_api, anon, authenticated;
    grant select on tcg.owners to tcg_api;
    insert into auth.users values ('${USER}'), ('${OTHER_USER}');
    insert into tcg.owners values ('${OWNER}', '${USER}'), ('${OTHER_OWNER}', '${OTHER_USER}');
  `);
  await db.exec(migration);

  // Happy path: a yes is recorded with the database's time, whatever the browser sends.
  const [granted] = await as('tcg_api', USER, `
    insert into tcg.device_storage_consents(user_id, owner_id, notice_version, choice, source, device_class, decided_at)
    values (tcg.current_user_id(), '${OWNER}', 1, 'GRANTED', 'SIGN_UP', 'PHONE', '2001-01-01')
    returning id, decided_at, decided_at > now() - interval '1 minute' as recent`);
  assert.equal(granted.recent, true, 'decided_at is set by the database'); checks++;

  // A later choice is a new row; history is kept in order.
  await as('tcg_api', USER, `
    insert into tcg.device_storage_consents(user_id, owner_id, notice_version, choice, source, device_class)
    values (tcg.current_user_id(), '${OWNER}', 1, 'WITHDRAWN', 'PROFILE', 'PHONE')`);
  const history = await as('tcg_api', USER, `select choice from tcg.device_storage_consents order by decided_at, id`);
  assert.equal(history.length, 2); checks++;

  // Another person sees none of it, and can record only for themselves and their own account.
  assert.equal((await as('tcg_api', OTHER_USER, `select 1 from tcg.device_storage_consents`)).length, 0); checks++;
  await refused(`begin; set local role tcg_api; select set_config('tcg.user_id', '${OTHER_USER}', true);
    insert into tcg.device_storage_consents(user_id, owner_id, notice_version, choice, source, device_class)
    values ('${USER}', '${OWNER}', 1, 'GRANTED', 'PROFILE', 'DESKTOP');`, /row-level security/, 'forging another user');
  await refused(`begin; set local role tcg_api; select set_config('tcg.user_id', '${OTHER_USER}', true);
    insert into tcg.device_storage_consents(user_id, owner_id, notice_version, choice, source, device_class)
    values ('${OTHER_USER}', '${OWNER}', 1, 'GRANTED', 'PROFILE', 'DESKTOP');`, /row-level security/, 'another owner account');

  // Append-only for the app: no update, delete or truncate.
  for (const sql of [`update tcg.device_storage_consents set choice = 'GRANTED'`, `delete from tcg.device_storage_consents`,
    `truncate tcg.device_storage_consents`]) {
    await refused(`begin; set local role tcg_api; select set_config('tcg.user_id', '${USER}', true); ${sql};`, /permission denied/, sql);
  }
  // Not even the table owner can rewrite a recorded choice.
  await refused(`update tcg.device_storage_consents set choice = 'GRANTED'`, /cannot be changed/, 'owner update');

  // Invalid values are refused by the table itself.
  for (const [column, value] of [['choice', 'MAYBE'], ['source', 'ELSEWHERE'], ['device_class', 'FRIDGE']]) {
    const row = {choice: 'GRANTED', source: 'PROFILE', device_class: 'PHONE', [column]: value};
    await refused(`begin; set local role tcg_api; select set_config('tcg.user_id', '${USER}', true);
      insert into tcg.device_storage_consents(user_id, owner_id, notice_version, choice, source, device_class)
      values ('${USER}', '${OWNER}', 1, '${row.choice}', '${row.source}', '${row.device_class}');`, /check constraint/, column);
  }
  await refused(`begin; set local role tcg_api; select set_config('tcg.user_id', '${USER}', true);
    insert into tcg.device_storage_consents(user_id, owner_id, notice_version, choice, source, device_class)
    values ('${USER}', '${OWNER}', 0, 'GRANTED', 'PROFILE', 'PHONE');`, /check constraint/, 'notice version');

  // The browser roles have nothing.
  for (const role of ['anon', 'authenticated']) {
    await refused(`begin; set local role ${role}; select 1 from tcg.device_storage_consents;`, /permission denied/, role);
  }

  // Every insert was audited with who and which request; a lawful erasure by the owner role is audited too.
  const audits = (await db.query(`select actor, request_id, action, entity_id, new_values->>'choice' as choice
    from tcg.audit_events where entity_type = 'device_storage_consents' order by id`)).rows;
  assert.deepEqual(audits.map(row => [row.actor, row.request_id, row.action, row.choice]),
    [[USER, 'req-b1', 'INSERT', 'GRANTED'], [USER, 'req-b1', 'INSERT', 'WITHDRAWN']]); checks++;
  await db.exec(`delete from tcg.device_storage_consents where id = '${granted.id}'`);
  const erased = (await db.query(`select action, old_values->>'choice' as choice from tcg.audit_events order by id desc limit 1`)).rows[0];
  assert.deepEqual([erased.action, erased.choice], ['DELETE', 'GRANTED']); checks++;

  // Applying it twice fails cleanly inside its own transaction (nothing half-made).
  await refused(migration, /already exists/, 'second apply');
  console.log(`Device storage consents migration: ${checks} checks passed.`);
} finally {
  await db.close();
}
