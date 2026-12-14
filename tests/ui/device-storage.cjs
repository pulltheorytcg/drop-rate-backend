/* Plan 24-H part 3: the optional on-device copy of someone's collection.
   Off by default; nothing optional is written before a recorded yes; a return
   visit draws from the device and then re-checks; sign-out, withdrawal and a
   different user delete the copy before the next screen; money answers,
   searches and anything with a private field never reach the device; a
   blocked device store is not an error. The real pages and scripts run in
   jsdom; the network, IndexedDB, cache storage and the service-worker
   registry are stand-ins that record what was asked of them. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle(turns = 40) { for (let i = 0; i < turns; i++) await tick(); }
const clone = value => (value === undefined ? undefined : JSON.parse(JSON.stringify(value)));
let groups = 0;

const MONEY = ['/api/v1/owner/finance/summary', '/api/v1/owner/finance/sales', '/api/v1/owner/finance/settlements',
  '/api/v1/owner/finance/payouts', '/api/v1/payout-preferences', '/api/v1/stripe/connect/status'];
const ALLOWED_STORES = ['collection', 'games', 'meta', 'profile'];
const item = (id, extra = {}) => ({id, inventory_code: `INV-${id}`, name: `Card ${id}`, status: 'APPROVED', version: 1,
  market_value_minor: 100, image_url: `https://cdn.shopify.com/${id}.webp`, ...extra});

/* One device: what survives between page loads. One server: what the app talks to. */
function newDevice() { return {databases: new Map(), storage: {}, caches: new Set(), workers: new Set(), log: []}; }
function newServer() {
  return {
    versions: {}, down: false, refuse: null, consentStatus: 201, consents: [], consentBy: [], account: null, readStatus: null, hold: null, held: [],
    feed: {cursor: 'cursor-1', reset: false, changed: [], removed: []},
    answers: {
      '/api/v1/access/me': {access: {access_role: 'OWNER', portal: 'OWNER_PORTAL', display_name: 'Test seller'}},
      '/api/v1/owner/overview': {summary: {total_inventory_count: 2, active_valued_count: 2, active_unvalued_count: 0, active_market_value_minor: 1234}},
      '/api/v1/owner/inventory': {items: [item('one'), item('two')], total: 2, copy_total: 2},
      '/api/v1/owner/insights': {top_valued: [], weekly_movers: []},
      '/api/v1/owner/channels': {channels: [], items: [], total: 0},
      '/api/v1/owner/profile': {profile: {display_name: 'Test seller', username: 'tester'}, email: 'a@example.test'},
      '/api/v1/owner/finance/summary': {next_payout: {amount_minor: 500}},
      '/api/v1/owner/finance/sales': {items: [], total: 0},
      '/api/v1/owner/finance/settlements': {items: [], total: 0},
      '/api/v1/owner/finance/payouts': {items: [{payout_reference: 'p-1'}]},
      '/api/v1/payout-preferences': {preference: {cadence: 'MANUAL', version: 1}},
      '/api/v1/stripe/connect/status': {stripe_account: 'acct'},
      '/api/v1/recognition/status': {configured: true, vision_model: 'test', manual_entry_games: ['Lorcana']},
    },
  };
}
const ETAGGED = ['/api/v1/owner/overview', '/api/v1/owner/inventory', '/api/v1/owner/profile', '/api/v1/owner/channels'];

function fakeIndexedDB(device, {blocked = false} = {}) {
  const request = compute => {
    const pending = {};
    setImmediate(() => { try { pending.result = compute(); pending.onsuccess?.(); } catch (error) { pending.error = error; pending.onerror?.(); } });
    return pending;
  };
  return {
    open(name) {
      if (blocked) throw new Error('SecurityError: storage is blocked');
      const pending = {};
      setImmediate(() => {
        const fresh = !device.databases.has(name);
        if (fresh) device.databases.set(name, new Map());
        const stores = device.databases.get(name);
        device.log.push(['open', name]);
        pending.result = {
          objectStoreNames: {contains: store => stores.has(store)},
          createObjectStore: store => { stores.set(store, new Map()); },
          transaction: store => ({objectStore: () => {
            const rows = stores.get(store);
            if (!rows) throw new Error(`No object store ${store}`);
            return {
              get: key => request(() => { device.log.push(['get', name, store, key]); return clone(rows.get(key)); }),
              getAll: () => request(() => [...rows.values()].map(clone)),
              put: value => request(() => { device.log.push(['put', name, store, value.key]); rows.set(value.key, clone(value)); }),
              delete: key => request(() => { rows.delete(key); }),
            };
          }}),
          close() {},
        };
        if (fresh) pending.onupgradeneeded?.();
        pending.onsuccess?.();
      });
      return pending;
    },
    deleteDatabase: name => request(() => { device.log.push(['deleteDatabase', name]); device.databases.delete(name); }),
    databases: async () => [...device.databases.keys()].map(name => ({name})),
  };
}

function page(device, server, {file = 'owner.html', url = 'https://example.test/owner', blocked = false, noDatabase = false} = {}) {
  const source = fs.readFileSync(path.join(base, file), 'utf8');
  const dom = new JSDOM(source.replace(/<script[^>]*><\/script>/g, ''), {url, runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window, ctx = dom.getInternalVMContext();
  const run = code => vm.runInContext(code, ctx);
  for (const [key, value] of Object.entries(device.storage)) w.localStorage.setItem(key, value);
  w.scrollTo = () => {};
  w.confirm = () => true;
  if (!noDatabase) w.indexedDB = fakeIndexedDB(device, {blocked});
  w.caches = {keys: async () => [...device.caches], delete: async name => device.caches.delete(name)};
  Object.defineProperty(w.navigator, 'serviceWorker', {configurable: true, value: {
    register: async script => { device.workers.add(script); return {}; },
    getRegistrations: async () => [...device.workers].map(script => ({unregister: async () => device.workers.delete(script)})),
  }});
  const f = {w, run, device, server, calls: [], route: undefined};
  f.paths = () => f.calls.map(call => call.path);
  f.reset = () => { f.calls.length = 0; };
  f.text = id => w.document.getElementById(id).textContent;
  f.hidden = id => w.document.getElementById(id).classList.contains('hidden');
  f.puts = () => device.log.filter(entry => entry[0] === 'put');
  f.leave = () => { device.storage = {}; for (let i = 0; i < w.localStorage.length; i++) { const key = w.localStorage.key(i); device.storage[key] = w.localStorage.getItem(key); } w.close(); };
  w.fetch = async (address, options = {}) => {
    const [pathOnly] = String(address).split('?');
    const method = String(options.method || 'GET').toUpperCase();
    const call = {url: String(address), path: pathOnly, method, headers: options.headers || {}, body: options.body};
    f.calls.push(call);
    if (server.hold?.(call)) await new Promise(resolve => server.held.push(resolve));
    if (server.down && pathOnly !== '/api/v1/access/me') throw new TypeError('Failed to fetch');
    const json = (status, body, etag = null) => ({ok: status >= 200 && status < 300, status,
      headers: {get: name => (name === 'ETag' ? etag : null)}, json: async () => clone(body)});
    if (server.refuse?.[pathOnly]) return json(server.refuse[pathOnly], {detail: 'Owner profile unavailable'});
    if (pathOnly === '/api/v1/owner/device-storage-consent' && method === 'GET') {
      // The account's latest recorded answer, from any device (server.account), for the hub's "ask or not".
      if (server.readStatus) return json(server.readStatus, {detail: 'unavailable'});
      const who = String(call.headers.Authorization || call.headers.authorization || '');
      const own = server.consents.filter((_, index) => server.consentBy[index] === who);
      const latest = own.length ? own[own.length - 1] : (server.account?.[who.replace('Bearer access-', '')] || null);
      return json(200, {notice_version: 1, consent: clone(latest)});
    }
    if (pathOnly === '/api/v1/owner/device-storage-consent') {
      if (server.consentStatus !== 201) return json(server.consentStatus, {detail: 'unavailable'});
      const payload = JSON.parse(call.body);
      server.consents.push(payload);
      server.consentBy.push(String(call.headers.Authorization || call.headers.authorization || ''));
      return json(201, {recorded: true, replayed: false, consent: payload});
    }
    if (pathOnly === '/api/v1/owner/inventory/changes') return json(200, server.feed);
    if (!(pathOnly in server.answers)) throw new Error(`Unexpected request: ${address}`);
    const etag = ETAGGED.includes(pathOnly) ? `"${pathOnly}-${server.versions[pathOnly] || 1}"` : null;
    if (etag && call.headers['If-None-Match'] === etag) {
      call.status = 304;
      return {ok: false, status: 304, headers: {get: () => etag}, json: async () => { throw new Error('a 304 has no body'); }};
    }
    call.status = 200;
    return json(200, server.answers[pathOnly], etag);
  };
  const scripts = [...source.matchAll(/<script src="\/assets\/([^"?]+)/g)].map(match => match[1]);
  const last = file === 'owner.html' ? 'owner-portal.js' : 'owner-join.js';
  for (const name of scripts.slice(0, scripts.indexOf(last) + 1)) {
    let text = fs.readFileSync(path.join(base, name), 'utf8');
    if (name === last) text = text.replace(/\ninitialise\(\);\s*$/, '\n').replaceAll('window.location.replace(', 'window.testNavigate(');
    run(text);
  }
  w.testNavigate = address => { f.route = address; f.databasesAtNavigation = [...device.databases.keys()]; };
  f.signIn = user => run(`saveSession({access_token:'access-${user}',refresh_token:'refresh-${user}',user:{id:'${user}',email:'${user}@example.test'}});`);
  f.open = async () => { await run('openOwnerPortal()'); await settle(); };
  f.view = async view => { run(`activateOwnerView(${JSON.stringify(view)})`); await settle(); };
  f.click = async id => { w.document.getElementById(id).click(); await settle(); };
  f.toggle = async (id, on) => { const box = w.document.getElementById(id); box.checked = on; box.dispatchEvent(new w.Event('change')); await settle(); };
  f.store = () => w.DropRateDeviceStore;
  return f;
}
async function hubFor(device, server, user, options) {
  const f = page(device, server, options);
  f.signIn(user);
  await f.open();
  return f;
}
/* A device on which user "a" has said yes and opened Home once. */
async function consentedDevice() {
  const device = newDevice(), server = newServer();
  const f = await hubFor(device, server, 'a');
  await f.click('owner-device-storage-yes');
  f.leave();
  const again = await hubFor(device, server, 'a');   // this visit fills the device
  again.leave();
  device.log.length = 0;
  return {device, server};
}
const stored = (device, user, store) => [...(device.databases.get(`drop-rate-device-${user}`)?.get(store)?.keys() || [])];

(async () => {
  // Off by default: a first visit asks, and writes nothing optional while it waits for an answer.
  {
    const device = newDevice(), server = newServer();
    const f = await hubFor(device, server, 'a');
    assert.equal(f.hidden('owner-device-storage-prompt'), false, 'an existing user is asked on their next sign-in');
    assert.equal(f.w.document.getElementById('owner-device-storage-switch').checked, false);
    await f.view('inventory'); await f.view('profile');
    assert.equal(device.databases.size, 0, 'no database before a yes');
    assert.deepEqual(f.puts(), []);
    assert.equal(device.workers.size, 0, 'no service worker before a yes');
    assert.equal(server.consents.length, 0);
    assert.equal(f.paths().includes('/api/v1/owner/inventory/changes'), false);
    assert.equal(f.store().allowed('a'), false);
    f.leave(); groups++;
  }

  // "No thanks" is recorded, keeps nothing, and is not asked again on this device.
  {
    const device = newDevice(), server = newServer();
    const f = await hubFor(device, server, 'a');
    await f.click('owner-device-storage-no');
    assert.deepEqual(server.consents.map(c => [c.choice, c.source, c.notice_version]), [['REFUSED', 'SIGN_IN_PROMPT', 1]]);
    assert.ok(['PHONE', 'TABLET', 'DESKTOP', 'UNKNOWN'].includes(server.consents[0].device_class));
    assert.equal(f.hidden('owner-device-storage-prompt'), true);
    await f.view('inventory');
    assert.equal(device.databases.size, 0); assert.equal(device.workers.size, 0);
    f.leave();
    const next = await hubFor(device, server, 'a');
    assert.equal(next.hidden('owner-device-storage-prompt'), true, 'asked once');
    assert.equal(server.consents.length, 1);
    assert.equal(device.databases.size, 0);
    next.leave(); groups++;
  }

  // A yes counts only once the server has recorded it: nothing is written while the answer is in flight.
  {
    const device = newDevice(), server = newServer();
    const f = await hubFor(device, server, 'a');
    server.hold = call => call.path === '/api/v1/owner/device-storage-consent';
    f.w.document.getElementById('owner-device-storage-yes').click();
    await settle();
    await f.view('inventory');
    assert.equal(f.store().allowed('a'), false);
    assert.equal(device.databases.size, 0, 'nothing written before the yes is recorded');
    assert.equal(device.workers.size, 0);
    server.hold = null; server.held.splice(0).forEach(release => release());
    await settle();
    assert.equal(f.store().allowed('a'), true);
    assert.deepEqual(server.consents.map(c => [c.choice, c.source]), [['GRANTED', 'SIGN_IN_PROMPT']]);
    assert.deepEqual([...device.workers], ['/sw.js']);
    assert.ok(f.paths().includes('/api/v1/owner/inventory/changes'));
    await f.view('profile');
    assert.deepEqual(stored(device, 'a', 'profile'), ['/api/v1/owner/profile']);
    assert.deepEqual(stored(device, 'a', 'meta'), ['collection-cursor']);
    f.leave(); groups++;
  }

  // The server could not record the yes: nothing is kept, the person is told, and it is retried next time.
  {
    const device = newDevice(), server = newServer();
    server.consentStatus = 503;
    const f = await hubFor(device, server, 'a');
    await f.click('owner-device-storage-yes');
    assert.equal(f.store().allowed('a'), false);
    assert.match(f.text('owner-device-storage-message'), /nothing is being kept on this device yet/);
    await f.view('profile');
    assert.equal(device.databases.size, 0); assert.equal(device.workers.size, 0);
    f.leave();
    server.consentStatus = 201;
    const next = await hubFor(device, server, 'a');
    assert.equal(next.store().allowed('a'), true, 'the unsent yes is sent on the next visit');
    assert.equal(server.consents.length, 1);
    next.leave(); groups++;
  }

  // A notice that changed since the page loaded: the answer does not stand and the person is asked again.
  {
    const device = newDevice(), server = newServer();
    server.consentStatus = 409;
    const f = await hubFor(device, server, 'a');
    await f.click('owner-device-storage-yes');
    assert.equal(f.store().choice('a'), null);
    assert.equal(f.hidden('owner-device-storage-prompt'), false);
    assert.equal(device.databases.size, 0);
    f.leave(); groups++;
  }

  // Return visit: Home is drawn from the device before the server has answered, then re-checked with If-None-Match.
  {
    const {device, server} = await consentedDevice();
    // 24-G: Home's newest-first "Recently added" list is kept beside the collection list.
    assert.deepEqual(stored(device, 'a', 'collection').sort().map(key => key.split('?')[0]), ['/api/v1/owner/inventory', '/api/v1/owner/inventory', '/api/v1/owner/overview']);
    server.hold = call => ETAGGED.includes(call.path);
    const f = page(device, server); f.signIn('a');
    f.run('openOwnerPortal()'); await settle();
    assert.equal(f.text('owner-total-inventory'), '2', 'drawn from the device while the network is still silent');
    assert.equal(server.held.length >= 2, true);
    const checks = f.calls.filter(call => ETAGGED.includes(call.path));
    assert.ok(checks.every(call => /^"\/api/.test(call.headers['If-None-Match'])), 'each saved answer is re-checked with its ETag');
    assert.ok(checks.every(call => !('signal' in call)));
    server.hold = null; server.held.splice(0).forEach(release => release());
    await settle();
    assert.ok(checks.every(call => call.status === 304));
    assert.equal(f.calls.filter(call => call.path === '/api/v1/owner/overview').length, 1, 'unchanged: one empty 304, no second request');
    assert.equal(f.hidden('owner-saved-data-note'), true);
    assert.deepEqual(f.puts().filter(entry => entry[2] === 'collection'), [], 'an unchanged answer is not rewritten');
    f.leave(); groups++;
  }

  // Return visit after a change: the saved copy shows first, then the new answer replaces it on screen and on the device.
  {
    const {device, server} = await consentedDevice();
    server.versions['/api/v1/owner/overview'] = 2;
    server.answers['/api/v1/owner/overview'].summary.total_inventory_count = 3;
    server.hold = call => call.path === '/api/v1/owner/overview';
    const f = page(device, server); f.signIn('a');
    f.run('openOwnerPortal()'); await settle();
    assert.equal(f.text('owner-total-inventory'), '2');
    server.hold = null; server.held.splice(0).forEach(release => release());
    await settle();
    assert.equal(f.text('owner-total-inventory'), '3', 'redrawn with the newer answer');
    assert.equal(f.calls.filter(call => call.path === '/api/v1/owner/overview').length, 1, 'the redraw reads memory, not the network again');
    const kept = device.databases.get('drop-rate-device-a').get('collection').get('/api/v1/owner/overview');
    assert.equal(kept.etag, '"/api/v1/owner/overview-2"');
    assert.equal(JSON.parse(kept.body).summary.total_inventory_count, 3);
    f.leave(); groups++;
  }

  // Offline or server failure on a return visit: saved data with its time and a Retry, never a blank screen.
  {
    const {device, server} = await consentedDevice();
    server.down = true;
    const f = await hubFor(device, server, 'a');
    assert.equal(f.text('owner-total-inventory'), '2');
    assert.equal(f.hidden('owner-saved-data-note'), false);
    assert.match(f.text('owner-saved-data-text'), /^Showing saved data from .+\.$/);
    assert.equal(f.text('owner-saved-data-retry'), 'Retry');
    server.down = false; f.reset();
    await f.click('owner-saved-data-retry');
    assert.ok(f.paths().includes('/api/v1/owner/overview'));
    assert.equal(f.hidden('owner-saved-data-note'), true, 'the note goes once the server has answered');
    f.leave(); groups++;
  }

  // Access taken away since the copy was saved: the copy is dropped and the refusal shown, not stale data.
  {
    const {device, server} = await consentedDevice();
    const first = await hubFor(device, server, 'a'); await first.view('profile'); first.leave();
    assert.deepEqual(stored(device, 'a', 'profile'), ['/api/v1/owner/profile']);
    server.refuse = {'/api/v1/owner/profile': 403};
    const f = await hubFor(device, server, 'a');
    await f.view('profile');
    assert.deepEqual(stored(device, 'a', 'profile'), []);
    assert.equal(f.hidden('owner-saved-data-note'), true);
    f.leave(); groups++;
  }

  // Sign-out deletes the database before the next screen is shown; the recorded choice itself stays.
  {
    const {device, server} = await consentedDevice();
    const f = await hubFor(device, server, 'a');
    assert.equal(device.databases.size, 1);
    await f.click('owner-logout-button');
    assert.equal(f.route, '/app');
    assert.deepEqual(f.databasesAtNavigation, [], 'deleted before navigating away');
    assert.equal(f.w.localStorage.getItem('drop_rate_device_store_holder'), null);
    assert.equal(f.store().choice('a').choice, 'GRANTED', 'the answer is remembered so they are not asked again');
    f.leave(); groups++;
  }

  // A save that was still opening the database when sign-out happened must not bring the copy back.
  {
    const {device, server} = await consentedDevice();
    const f = page(device, server); f.signIn('a');
    const late = f.store().write('a', 'profile', '/api/v1/owner/profile', {etag: '"e"', body: '{"profile":{}}'});
    await f.store().wipe();
    assert.equal(await late, false);
    await settle();
    assert.equal(device.databases.size, 0, 'nothing is recreated after the delete');
    assert.equal(f.w.localStorage.getItem('drop_rate_device_store_holder'), null);
    f.leave(); groups++;
  }

  // Another tab signing out (or signing in as someone else) deletes it here too.
  {
    const {device, server} = await consentedDevice();
    const f = await hubFor(device, server, 'a');
    f.w.dispatchEvent(new f.w.CustomEvent('hub-session-ended', {detail: {reason: 'signed-out'}}));
    await settle();
    assert.equal(device.databases.size, 0);
    assert.equal(f.route, '/app');
    f.leave(); groups++;
  }

  // Switching it off on the profile screen: recorded as a withdrawal, and everything optional goes at once.
  {
    const {device, server} = await consentedDevice();
    device.caches.add('drop-rate-shell-v1'); device.caches.add('drop-rate-data-old'); device.caches.add('someone-elses-cache');
    const f = await hubFor(device, server, 'a');
    assert.equal(f.w.document.getElementById('owner-device-storage-switch').checked, true);
    await f.toggle('owner-device-storage-switch', false);
    assert.deepEqual(server.consents.map(c => [c.choice, c.source]).at(-1), ['WITHDRAWN', 'PROFILE']);
    assert.equal(device.databases.size, 0);
    assert.deepEqual([...device.caches], ['someone-elses-cache']);
    assert.equal(device.workers.size, 0, 'the static-file worker is removed');
    assert.match(f.text('owner-device-storage-message'), /has been deleted/);
    device.log.length = 0; f.reset();
    await f.view('inventory'); await f.view('overview');
    assert.deepEqual(f.puts(), [], 'nothing is written after withdrawal');
    assert.ok(f.calls.filter(call => ETAGGED.includes(call.path)).every(call => !call.headers['If-None-Match']), 'in-memory copies were dropped too');
    // And back on again from the same switch.
    await f.toggle('owner-device-storage-switch', true);
    assert.deepEqual(server.consents.map(c => [c.choice, c.source]).at(-1), ['GRANTED', 'PROFILE']);
    assert.equal(f.store().allowed('a'), true);
    f.leave(); groups++;
  }

  // A different user on the same device: the first user's copy is deleted before anything is read or drawn.
  {
    const {device, server} = await consentedDevice();
    server.answers['/api/v1/owner/overview'].summary.total_inventory_count = 9;
    server.versions['/api/v1/owner/overview'] = 5;
    const f = await hubFor(device, server, 'b');
    assert.deepEqual(device.log.filter(entry => entry[0] === 'get'), [], "user a's copy is never read for user b");
    assert.equal(device.log.findIndex(entry => entry[0] === 'deleteDatabase' && entry[1] === 'drop-rate-device-a') >= 0, true);
    assert.equal(device.databases.size, 0);
    assert.equal(f.text('owner-total-inventory'), '9');
    assert.ok(f.calls.filter(call => ETAGGED.includes(call.path)).every(call => !call.headers['If-None-Match']));
    assert.equal(f.hidden('owner-device-storage-prompt'), false, 'the new user is asked for themselves');
    assert.equal(f.store().allowed('b'), false);
    f.leave(); groups++;
  }

  // Never on the device: money answers, searches, and any answer carrying a private field.
  {
    const {device, server} = await consentedDevice();
    const f = await hubFor(device, server, 'a');
    for (const view of ['balance', 'sales', 'settlements', 'selling', 'inventory', 'profile']) await f.view(view);
    assert.ok(MONEY.every(money => f.paths().includes(money)), 'the money screens were really opened');
    const database = device.databases.get('drop-rate-device-a');
    assert.deepEqual([...database.keys()].sort(), ALLOWED_STORES);
    const keys = [...database.values()].flatMap(rows => [...rows.keys()]);
    assert.ok(keys.every(key => !/finance|payout|settlement|stripe|insights|channels|recognition|access/.test(key)), keys.join(' '));
    const everything = JSON.stringify([...database.values()].flatMap(rows => [...rows.values()]));
    assert.ok(!/access-a|refresh-a|payout_reference|stripe_account|amount_minor/.test(everything));
    assert.ok(f.calls.filter(call => MONEY.includes(call.path)).every(call => !call.headers['If-None-Match']));
    const before = keys.length;
    await f.run(`apiRequest('/api/v1/owner/inventory?search=charizard&limit=24')`); await settle();
    assert.equal([...database.values()].flatMap(rows => [...rows.keys()]).length, before, 'searches are not kept');
    const store = f.store();
    for (const body of [{items: [{id: 1, payout_reference: 'x'}]}, {bank_account: {}}, {profile: {address_line1: 'x'}},
      {session: {access_token: 'x'}}, {items: [{scan_photo_url: 'x'}]}, {stripe: {}}, {settlements: []}]) {
      assert.equal(await store.write('a', 'collection', '/probe', {etag: '"e"', body: JSON.stringify(body)}), false, JSON.stringify(body));
    }
    assert.equal(await store.write('a', 'payouts', '/probe', {etag: '"e"', body: '{}'}), false, 'no such store');
    assert.equal(await store.write('b', 'collection', '/probe', {etag: '"e"', body: '{}'}), false, 'only the signed-in, consenting user');
    assert.equal(await store.read('b', 'collection', '/api/v1/owner/overview'), null);
    assert.equal(database.get('collection').has('/probe'), false);
    f.leave(); groups++;
  }

  // The changes feed: sold items leave the saved lists, changed ones get new values, a stale cursor starts again.
  {
    const {device, server} = await consentedDevice();
    const rows = device.databases.get('drop-rate-device-a').get('collection');
    const listKey = [...rows.keys()].find(key => key.startsWith('/api/v1/owner/inventory'));
    assert.equal(device.databases.get('drop-rate-device-a').get('meta').get('collection-cursor').body, 'cursor-1');
    server.feed = {cursor: 'cursor-2', reset: false, removed: ['one'], changed: [item('two', {market_value_minor: 999, status: 'RESERVED', name: 'Not patched'})]};
    server.hold = call => ETAGGED.includes(call.path);     // look at the device before the re-check replaces it
    const f = page(device, server); f.signIn('a'); f.run('openOwnerPortal()'); await settle();
    const follow = f.run('followCollectionChanges()'); await settle(); await follow;
    assert.match(f.calls.find(call => call.path === '/api/v1/owner/inventory/changes').url, /\?since=cursor-1$/);
    const patched = JSON.parse(rows.get(listKey).body);
    assert.deepEqual(patched.items.map(entry => [entry.id, entry.market_value_minor, entry.status, entry.name]), [['two', 999, 'RESERVED', 'Card two']]);
    assert.equal(device.databases.get('drop-rate-device-a').get('meta').get('collection-cursor').body, 'cursor-2');
    assert.equal(await f.store().applyChanges('a', {reset: true, changed: [], removed: []}) >= 1, true);
    assert.equal([...rows.keys()].some(key => key.startsWith('/api/v1/owner/inventory')), false, 'reset drops the saved lists');
    assert.equal(rows.has('/api/v1/owner/overview'), true);
    server.hold = null; server.held.splice(0).forEach(release => release()); await settle();
    f.leave(); groups++;
  }

  // Storage blocked, missing or full: the app works from the network as before and shows no error.
  for (const options of [{blocked: true}, {noDatabase: true}]) {
    const {device, server} = await consentedDevice();
    device.databases.clear();
    const f = await hubFor(device, server, 'a', options);
    assert.equal(f.text('owner-total-inventory'), '2');
    assert.equal(f.text('owner-portal-message'), '');
    assert.equal(f.hidden('owner-saved-data-note'), true);
    await f.view('profile');
    assert.equal(f.w.document.getElementById('owner-profile-display-name').value, 'Test seller');
    assert.equal(await f.store().write('a', 'profile', '/x', {etag: '"e"', body: '{}'}), false);
    assert.equal(await f.store().read('a', 'profile', '/x'), null);
    f.leave(); groups++;
  }
  {
    const device = newDevice(), server = newServer();
    const f = await hubFor(device, server, 'a');
    f.w.Storage.prototype.setItem = () => { throw new Error('QuotaExceededError'); };
    await f.click('owner-device-storage-yes');
    assert.equal(f.store().allowed('a'), false, 'a choice that cannot be remembered is not acted on');
    assert.equal(device.databases.size, 0);
    assert.equal(f.text('owner-portal-message'), '');
    f.leave(); groups++;
  }

  // Sign-up page: stay-signed-in is stated, the box is off, and a tick becomes an unsent answer the hub records.
  {
    const device = newDevice(), server = newServer();
    const join = page(device, server, {file: 'owner-join.html', url: 'https://example.test/owner/join'});
    const boxes = [...join.w.document.querySelectorAll('[data-device-storage-choice]')];
    assert.equal(boxes.length, 3);
    assert.ok(boxes.every(box => box.checked === false && box.required === false), 'off by default, never required');
    assert.equal(join.store().signUpTick(), null);
    boxes[0].checked = true; boxes[0].dispatchEvent(new join.w.Event('change'));
    assert.ok(boxes.every(box => box.checked), 'the three forms show one choice');
    boxes[0].form.dispatchEvent(new join.w.Event('submit', {cancelable: true}));
    assert.equal(join.store().signUpTick(), true);
    assert.equal(join.store().adoptSignUpTick('a'), true);
    assert.equal(join.store().allowed('a'), false, 'not acted on until the server has it');
    assert.equal(device.databases.size, 0);
    join.leave();
    const f = await hubFor(device, server, 'a');
    assert.deepEqual(server.consents.map(c => [c.choice, c.source]), [['GRANTED', 'SIGN_UP']]);
    assert.equal(f.store().allowed('a'), true);
    assert.equal(f.hidden('owner-device-storage-prompt'), true, 'someone who chose at sign-up is not asked again');
    f.leave(); groups++;
  }
  {
    // Left unticked at sign-up: recorded as a no; nothing is kept and the hub does not ask again.
    const device = newDevice(), server = newServer();
    const join = page(device, server, {file: 'owner-join.html', url: 'https://example.test/owner/join'});
    join.w.document.getElementById('owner-join-form').dispatchEvent(new join.w.Event('submit', {cancelable: true}));
    assert.equal(join.store().signUpTick(), false);
    join.store().adoptSignUpTick('a');
    join.leave();
    const f = await hubFor(device, server, 'a');
    assert.deepEqual(server.consents.map(c => [c.choice, c.source]), [['REFUSED', 'SIGN_UP']]);
    assert.equal(f.hidden('owner-device-storage-prompt'), true);
    assert.equal(device.databases.size, 0); assert.equal(device.workers.size, 0);
    f.leave(); groups++;
  }

  // Cut list 14 Dec 2026, item 4: the hub question is only for an account that has never answered.
  {
    // Answered at sign-up on another device: this device does not ask; nothing is kept; Settings still works.
    const CONSENT = '/api/v1/owner/device-storage-consent';
    const device = newDevice(), server = newServer();
    server.account = {a: {choice: 'REFUSED', source: 'SIGN_UP', notice_version: 1, device_class: 'PHONE'}};
    const f = await hubFor(device, server, 'a');
    assert.equal(f.hidden('owner-device-storage-prompt'), true, 'an account that answered at sign-up is not asked in the hub');
    assert.equal(f.calls.filter(call => call.path === CONSENT && call.method === 'GET').length, 1);
    assert.equal(server.consents.length, 0, 'not asking records nothing');
    f.leave();
    const second = await hubFor(device, server, 'a');
    assert.equal(second.calls.filter(call => call.path === CONSENT).length, 0, 'the server is asked once, not on every visit');
    assert.equal(second.hidden('owner-device-storage-prompt'), true);
    second.leave();
    const f2 = await hubFor(device, server, 'a');
    await f2.view('inventory'); await f2.view('profile');
    assert.equal(device.databases.size, 0); assert.equal(device.workers.size, 0);
    assert.equal(f2.store().allowed('a'), false, 'a yes on another device is not a yes for this one');
    const box = f2.w.document.getElementById('owner-device-storage-switch');
    assert.equal(box.checked, false); assert.equal(box.disabled, false, 'the setting stays in Settings');
    await f2.toggle('owner-device-storage-switch', true);
    assert.deepEqual(server.consents.map(c => [c.choice, c.source]), [['GRANTED', 'PROFILE']]);
    assert.equal(f2.store().allowed('a'), true);
    f2.leave();
    const next = await hubFor(device, server, 'a');
    assert.equal(next.calls.filter(call => call.path === CONSENT).length, 0, 'a device with its own answer does not ask the server');
    assert.equal(next.hidden('owner-device-storage-prompt'), true);
    next.leave(); groups++;
  }
  {
    // Said yes at sign-up elsewhere: still no question here, and still nothing kept here without its own yes.
    const device = newDevice(), server = newServer();
    server.account = {a: {choice: 'GRANTED', source: 'SIGN_UP', notice_version: 1, device_class: 'PHONE'}};
    const f = await hubFor(device, server, 'a');
    assert.equal(f.hidden('owner-device-storage-prompt'), true);
    await f.view('inventory');
    assert.equal(device.databases.size, 0); assert.deepEqual(f.puts(), []); assert.equal(device.workers.size, 0);
    f.leave(); groups++;
  }
  {
    // An answer given under an older notice is not an answer to this one: asked, as before.
    const device = newDevice(), server = newServer();
    server.account = {a: {choice: 'GRANTED', source: 'SIGN_UP', notice_version: 0, device_class: 'PHONE'}};
    const f = await hubFor(device, server, 'a');
    assert.equal(f.hidden('owner-device-storage-prompt'), false);
    f.leave(); groups++;
  }
  {
    // The check fails: no question, nothing kept, the hub still opens.
    const device = newDevice(), server = newServer();
    server.readStatus = 503;
    const f = await hubFor(device, server, 'a');
    assert.equal(f.hidden('owner-device-storage-prompt'), true);
    assert.equal(f.text('owner-total-inventory'), '2');
    assert.equal(device.databases.size, 0); assert.equal(server.consents.length, 0);
    assert.equal(f.w.document.getElementById('owner-device-storage-switch').disabled, false);
    f.leave(); groups++;
  }
  {
    // Another user signs in on the same device while the first user's check is still out: its answer is dropped.
    const device = newDevice(), server = newServer();
    server.hold = call => call.path === '/api/v1/owner/device-storage-consent' && call.method === 'GET' && server.held.length === 0;
    const f = await hubFor(device, server, 'a');
    assert.equal(server.held.length, 1);
    f.run("saveSession({access_token:'access-b',refresh_token:'refresh-b',user:{id:'b',email:'b@example.test'}});");
    server.held.shift()(); await settle();
    assert.equal(f.hidden('owner-device-storage-prompt'), true, "user a's answer never opens the question for user b");
    f.leave(); groups++;
  }
  console.log(`Device storage: ${groups} consent, return-visit, clearing, never-stored and failure groups passed.`);
})().catch(error => { console.error(error); process.exit(1); });
