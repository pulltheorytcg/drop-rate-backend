/* Plan 24-H part 2: the seller hub fetches only what the opened screen draws,
   finance answers only when a money screen is opened, the scanner's settings
   once, and safe reads are revalidated with If-None-Match (an unchanged answer
   is an empty 304). Money endpoints never carry If-None-Match. The real page
   and scripts run in jsdom; only the network is a stand-in. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 12; i++) await tick(); }
let checks = 0;

const MONEY = ['/api/v1/owner/finance/summary', '/api/v1/owner/finance/sales', '/api/v1/owner/finance/settlements',
  '/api/v1/owner/finance/payouts', '/api/v1/payout-preferences', '/api/v1/stripe/connect/status'];
const ANSWERS = {
  '/api/v1/access/me': {access: {access_role: 'OWNER', portal: 'OWNER_PORTAL', display_name: 'Test seller'}},
  '/api/v1/owner/overview': {summary: {total_inventory_count: 2, active_valued_count: 2, active_unvalued_count: 0, active_market_value_minor: 1234}},
  '/api/v1/owner/inventory': {items: [], total: 0, copy_total: 0},
  '/api/v1/owner/insights': {top_valued: [], weekly_movers: []},
  '/api/v1/owner/channels': {channels: [], items: [], total: 0},
  '/api/v1/owner/profile': {profile: {display_name: 'Test seller', username: 'tester'}},
  '/api/v1/owner/finance/summary': {next_payout: {}},
  '/api/v1/owner/finance/sales': {items: [], total: 0},
  '/api/v1/owner/finance/settlements': {items: [], total: 0},
  '/api/v1/owner/finance/payouts': {items: []},
  '/api/v1/payout-preferences': {preference: {cadence: 'MANUAL', version: 1}},
  '/api/v1/stripe/connect/status': {},
  '/api/v1/recognition/status': {configured: true, vision_model: 'test', manual_entry_games: ['Lorcana']},
};

function hub({etags = true} = {}) {
  const html = fs.readFileSync(path.join(base, 'owner.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
  const dom = new JSDOM(html, {url: 'https://example.test/owner', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window, ctx = dom.getInternalVMContext();
  const run = code => vm.runInContext(code, ctx);
  w.scrollTo = () => {};
  const f = {w, run, calls: [], versions: {}, close: () => w.close()};
  f.paths = () => f.calls.map(call => call.path);
  f.reset = () => { f.calls.length = 0; };
  w.fetch = async (url, options = {}) => {
    const [pathOnly] = String(url).split('?');
    const call = {url: String(url), path: pathOnly, headers: options.headers || {}, cache: options.cache};
    f.calls.push(call);
    if (!(pathOnly in ANSWERS)) throw new Error(`Unexpected request: ${url}`);
    const etag = etags && !MONEY.includes(pathOnly) && pathOnly.startsWith('/api/v1/owner/') && pathOnly !== '/api/v1/owner/insights'
      ? `"${pathOnly}-${f.versions[pathOnly] || 1}"` : null;
    if (etag && call.headers['If-None-Match'] === etag) {
      call.status = 304;
      return {ok: false, status: 304, headers: {get: () => etag}, json: async () => { throw new Error('a 304 has no body'); }};
    }
    call.status = 200;
    return {ok: true, status: 200, headers: {get: name => (name === 'ETag' ? etag : null)},
      json: async () => JSON.parse(JSON.stringify(ANSWERS[pathOnly]))};
  };
  // The page's own scripts, in its own order, up to the hub script.
  const scripts = [...fs.readFileSync(path.join(base, 'owner.html'), 'utf8').matchAll(/<script src="\/assets\/([^"?]+)/g)].map(m => m[1]);
  for (const name of scripts.slice(0, scripts.indexOf('owner-portal.js') + 1)) {
    let text = fs.readFileSync(path.join(base, name), 'utf8');
    if (name === 'owner-portal.js') text = text.replace(/\ninitialise\(\);\s*$/, '\n').replaceAll('window.location.replace(', 'window.testNavigate(');
    run(text);
  }
  w.testNavigate = url => { f.route = url; };
  f.signIn = user => run(`saveSession({access_token:'access-${user}',refresh_token:'refresh-${user}',user:{id:'${user}',email:'${user}@example.test'}});`);
  f.open = async view => { run(`activateOwnerView(${JSON.stringify(view)})`); await settle(); };
  return f;
}
const sorted = list => [...list].sort();

(async () => {
  // Opening the hub on Home asks for Home's answers, not all eleven. 24-G:
  // "Recently added" is its own four newest items, whatever the collection's sort.
  {
    const f = hub(); f.signIn('a');
    await f.run('openOwnerPortal()'); await settle();
    assert.deepEqual(sorted(f.paths()), ['/api/v1/access/me', '/api/v1/owner/insights', '/api/v1/owner/inventory', '/api/v1/owner/inventory', '/api/v1/owner/overview']);
    const latest = f.calls.find(call => call.url.includes('sort=newest'));
    assert.ok(latest && new URL(latest.url, 'https://x.test').searchParams.get('limit') === '4', 'Home asks for the four newest items');
    assert.equal(f.paths().some(p => MONEY.includes(p)), false, 'no finance request until a money screen is opened');
    assert.equal(f.w.document.getElementById('owner-total-inventory').textContent, '2');
    assert.equal(f.w.document.getElementById('owner-portal-message').textContent, '');
    // Collection: its list is already here; only the channel snapshot for the item sheet is new.
    f.reset(); await f.open('inventory');
    assert.deepEqual(f.paths(), ['/api/v1/owner/channels']);
    // Payouts: the four money answers, once.
    f.reset(); await f.open('balance');
    assert.deepEqual(sorted(f.paths()), ['/api/v1/owner/finance/payouts', '/api/v1/owner/finance/summary', '/api/v1/payout-preferences', '/api/v1/stripe/connect/status']);
    // Orders reuses the summary and adds the sales list; sale breakdowns and profile ask for their own one.
    f.reset(); await f.open('sales');
    assert.deepEqual(f.paths(), ['/api/v1/owner/finance/sales']);
    f.reset(); await f.open('settlements');
    assert.deepEqual(f.paths(), ['/api/v1/owner/finance/settlements']);
    f.reset(); await f.open('profile');
    assert.deepEqual(f.paths(), ['/api/v1/owner/profile']);
    assert.equal(f.w.document.getElementById('owner-profile-username').value, 'tester');
    // Selling draws from two answers already fetched; screens that draw nothing fetch nothing.
    f.reset();
    for (const view of ['selling', 'search', 'settings', 'more', 'overview', 'inventory', 'balance', 'sales', 'settlements', 'profile', 'channels']) await f.open(view);
    assert.deepEqual(f.paths(), [], 'nothing is fetched twice by moving between screens');
    f.close(); checks++;
  }
  // Each screen opened first (a reload on that screen) fetches exactly its own answers.
  {
    const expected = {
      inventory: ['/api/v1/owner/channels', '/api/v1/owner/inventory'],
      selling: ['/api/v1/owner/finance/summary', '/api/v1/owner/overview'],
      sales: ['/api/v1/owner/finance/sales', '/api/v1/owner/finance/summary'],
      balance: ['/api/v1/owner/finance/payouts', '/api/v1/owner/finance/summary', '/api/v1/payout-preferences', '/api/v1/stripe/connect/status'],
      settlements: ['/api/v1/owner/finance/settlements'],
      channels: ['/api/v1/owner/channels'],
      profile: ['/api/v1/owner/profile'],
      settings: [], more: [], search: [],
    };
    for (const [view, wanted] of Object.entries(expected)) {
      const f = hub(); f.signIn('a');
      f.w.history.replaceState({}, '', `/owner#${view}`);
      await f.run('openOwnerPortal()'); await settle();
      assert.deepEqual(sorted(f.paths()), sorted(['/api/v1/access/me', ...wanted]), view);
      f.close();
    }
    // Every loader the old all-at-once load ran is still reachable from some screen.
    const f = hub();
    const names = f.run('JSON.stringify(Object.keys(OWNER_DATA_LOADERS))'), used = f.run('JSON.stringify([...new Set(Object.values(OWNER_VIEW_DATA).flat())])');
    assert.equal(JSON.parse(names).length, 12, "the eleven answers, plus Home's own recent list (24-G)");
    assert.deepEqual(sorted(JSON.parse(used)), sorted(JSON.parse(names)));
    f.close(); checks++;
  }
  // Refresh loads the open screen again now, and the other screens when next opened.
  {
    const f = hub(); f.signIn('a');
    await f.run('openOwnerPortal()'); await settle();
    await f.open('balance'); f.reset();
    await f.run('reloadOwnerDashboard()'); await settle();
    assert.deepEqual(sorted(f.paths()), ['/api/v1/owner/finance/payouts', '/api/v1/owner/finance/summary', '/api/v1/payout-preferences', '/api/v1/stripe/connect/status']);
    f.reset(); await f.open('overview');
    assert.deepEqual(sorted(f.paths()), ['/api/v1/owner/insights', '/api/v1/owner/inventory', '/api/v1/owner/inventory', '/api/v1/owner/overview']);
    f.close(); checks++;
  }
  // A screen whose answer failed says so and asks again the next time it is opened.
  {
    const f = hub(); f.signIn('a');
    await f.run('openOwnerPortal()'); await settle();
    const real = f.w.fetch; let fail = true;
    f.w.fetch = async (url, options) => (fail && String(url).startsWith('/api/v1/owner/profile')
      ? {ok: false, status: 503, headers: {get: () => null}, json: async () => ({detail: 'Profile is unavailable.'})} : real(url, options));
    await f.open('profile');
    assert.equal(f.w.document.getElementById('owner-portal-message').textContent, 'Profile is unavailable.');
    fail = false; f.reset();
    await f.open('overview'); await f.open('profile');
    assert.deepEqual(f.paths(), ['/api/v1/owner/profile']);
    assert.equal(f.w.document.getElementById('owner-profile-username').value, 'tester');
    f.close(); checks++;
  }
  // Safe reads send If-None-Match; an unchanged answer is a 304 drawn from this page's copy.
  {
    const f = hub(); f.signIn('a');
    await f.run('openOwnerPortal()'); await settle();
    const first = f.calls.find(call => call.path === '/api/v1/owner/overview');
    assert.equal(first.headers['If-None-Match'], undefined);
    assert.equal(first.cache, 'no-store', "the browser's own disk cache is kept out of it");
    f.w.document.getElementById('owner-total-inventory').textContent = 'stale';
    f.reset(); await f.run('loadOwnerOverview()');
    assert.equal(f.calls[0].headers['If-None-Match'], '"/api/v1/owner/overview-1"');
    assert.equal(f.calls[0].status, 304);
    assert.equal(f.w.document.getElementById('owner-total-inventory').textContent, '2', 'drawn again from the kept answer');
    // A changed answer replaces the kept one.
    f.versions['/api/v1/owner/overview'] = 2; ANSWERS['/api/v1/owner/overview'].summary.total_inventory_count = 3;
    f.reset(); await f.run('loadOwnerOverview()');
    assert.equal(f.calls[0].status, 200);
    assert.equal(f.w.document.getElementById('owner-total-inventory').textContent, '3');
    f.reset(); await f.run('loadOwnerOverview()');
    assert.equal(f.calls[0].headers['If-None-Match'], '"/api/v1/owner/overview-2"');
    ANSWERS['/api/v1/owner/overview'].summary.total_inventory_count = 2;
    // Each query string is its own answer.
    f.reset(); await f.run('loadOwnerInventory()');
    assert.equal(f.calls[0].status, 304);
    f.run('state.inventory.offset = 24'); f.reset(); await f.run('loadOwnerInventory()').catch(() => {});
    assert.equal(f.calls[0].headers['If-None-Match'], undefined);
    // Money is always fetched whole and never revalidated.
    await f.open('balance'); await f.open('sales'); await f.open('settlements');
    f.reset(); await f.run('reloadOwnerDashboard()'); await f.open('balance'); await f.open('sales');
    const money = f.calls.filter(call => MONEY.includes(call.path));
    assert.ok(money.length >= 5);
    for (const call of money) {
      assert.equal(call.headers['If-None-Match'], undefined, call.path);
      assert.equal(call.cache, undefined, call.path);
      assert.equal(call.status, 200);
    }
    const listed = JSON.parse(f.run('JSON.stringify([...REVALIDATED_READS])'));
    for (const name of listed) assert.doesNotMatch(name, /financ|payout|settlement|stripe|sales/);
    f.close(); checks++;
  }
  // Kept answers never cross accounts and are dropped at sign-out.
  {
    const f = hub(); f.signIn('a');
    await f.run('openOwnerPortal()'); await settle();
    assert.ok(f.run('revalidatedReads.size') >= 2);
    f.run('clearSession()');
    assert.equal(f.run('revalidatedReads.size'), 0);
    assert.equal(f.run('ownerDataLoaded.size'), 0);
    f.signIn('b'); f.reset();
    await f.run('openOwnerPortal()'); await settle();
    for (const call of f.calls) assert.equal(call.headers['If-None-Match'], undefined, call.path);
    assert.equal(f.calls.filter(call => call.path === '/api/v1/owner/overview').length, 1, 'the new account loads its own data');
    // A server that sends no ETag (older release) simply gets whole answers.
    const plain = hub({etags: false}); plain.signIn('a');
    await plain.run('openOwnerPortal()'); await settle(); plain.reset();
    await plain.run('loadOwnerOverview()');
    assert.equal(plain.calls[0].headers['If-None-Match'], undefined);
    assert.equal(plain.run('revalidatedReads.size'), 0);
    plain.close(); f.close(); checks++;
  }
  // The scanner's settings are asked once, however many parts of it want them.
  {
    const f = hub(); f.signIn('a');
    await f.run('openOwnerPortal()'); await settle(); f.reset();
    const answers = await Promise.all([
      f.run(`apiRequest('/api/v1/recognition/status')`),
      f.run(`apiRequest('/api/v1/recognition/status', {}, false)`),
      f.run(`apiRequest('/api/v1/recognition/status')`),
    ]);
    const later = await f.run(`apiRequest('/api/v1/recognition/status')`);
    assert.equal(f.paths().filter(p => p === '/api/v1/recognition/status').length, 1);
    for (const answer of [...answers, later]) assert.deepEqual(JSON.parse(JSON.stringify(answer)), ANSWERS['/api/v1/recognition/status']);
    answers[0].manual_entry_games.push('changed by one caller');
    assert.equal(later.manual_entry_games.length, 1, 'each caller has its own copy');
    // A failure is not remembered; another account asks for itself.
    const real = f.w.fetch; let fail = true;
    f.run('clearSession()'); f.signIn('b'); f.reset();
    f.w.fetch = async (url, options) => (fail && String(url) === '/api/v1/recognition/status'
      ? {ok: false, status: 503, headers: {get: () => null}, json: async () => ({detail: 'Busy'})} : real(url, options));
    await assert.rejects(f.run(`apiRequest('/api/v1/recognition/status')`), /Busy/);
    fail = false;
    assert.equal((await f.run(`apiRequest('/api/v1/recognition/status')`)).configured, true);
    assert.equal(f.paths().filter(p => p === '/api/v1/recognition/status').length, 1);
    f.close(); checks++;
  }
  console.log('Hub load on demand: ' + checks + ' per-screen request, refresh, failure, If-None-Match, account and shared-settings scenarios passed.');
})().catch(error => { console.error(error); process.exit(1); });
