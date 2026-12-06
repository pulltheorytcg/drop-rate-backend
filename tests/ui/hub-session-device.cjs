/* One session per device, shared by every tab (plan 24-H; owner decisions of
   29 Nov and 3 Dec 2026: stay signed in). The device copy is the session:
   a refresh or sign-out in one tab reaches the others, the token is renewed
   ahead of expiry under a cross-tab lock, sign-out revokes the refresh token,
   the copy lapses after 30 days, never crosses accounts, and no token is ever
   put in a URL. Storage that is blocked leaves the tab working. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const staticDir = path.join(__dirname, '../../backend/app/static');
const source = fs.readFileSync(path.join(staticDir, 'hub-session.js'), 'utf8');
const portal = fs.readFileSync(path.join(staticDir, 'owner-portal.js'), 'utf8');
const app = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');
const ownerHtml = fs.readFileSync(path.join(staticDir, 'owner.html'), 'utf8');
const KEY = 'drop_rate_hub_session', DEVICE = 'drop_rate_hub_session_device';
const AUTH = 'https://auth.example.test';
let checks = 0;
const tick = (ms = 0) => new Promise(resolve => setTimeout(resolve, ms));
async function until(test, message) {
  for (let i = 0; i < 400; i++) { if (test()) return; await tick(5); }
  assert.fail(message || 'condition was not reached');
}

function jwt(claims) {
  const part = value => Buffer.from(JSON.stringify(value)).toString('base64url');
  return `${part({alg: 'none'})}.${part(claims)}.sig`;
}
const now = () => Math.floor(Date.now() / 1000);
/* A session whose access token is `used` of the way through a one-hour life. */
function timed(user, n, used) {
  const iat = now() - Math.round(3600 * used);
  return {access_token: jwt({sub: user, iat, exp: iat + 3600, n}), refresh_token: `refresh-${user}-${n}`, user: {id: user}};
}
const session = (user, n = 1) => ({access_token: `access-${user}-${n}`, refresh_token: `refresh-${user}-${n}`, user: {id: user}});

function page() {
  const dom = new JSDOM('<p></p>', {url: 'https://app.example.test/owner', runScripts: 'outside-only'});
  dom.window.eval(source);
  return dom.window;
}

/* Several tabs of one browser: one device store, and a `storage` event in
   every other tab on each change, as browsers do. */
function device() {
  const data = new Map(), tabs = [], requests = [];
  let refreshCount = 0, locks = null;
  const api = {
    data, requests,
    refreshes: () => requests.filter(r => r.url.includes('/token?grant_type=refresh_token')).length,
    answer: null,                      // optional override: (url, options) => response
    useWebLocks() {                    // a navigator.locks stand-in shared by the tabs
      let chain = Promise.resolve();
      locks = {request(_name, task) { const run = chain.then(() => task()); chain = run.catch(() => {}); return run; }};
    },
    tab() {
      const dom = new JSDOM('<p></p>', {url: 'https://app.example.test/owner', runScripts: 'outside-only'});
      const w = dom.window;
      const notify = (key, newValue) => tabs.forEach(other => {
        if (other !== w) other.dispatchEvent(new other.StorageEvent('storage', {key, newValue}));
      });
      Object.defineProperty(w, 'localStorage', {configurable: true, value: {
        getItem: name => (data.has(name) ? data.get(name) : null),
        setItem(name, value) { data.set(name, String(value)); notify(name, String(value)); },
        removeItem(name) { if (data.delete(name)) notify(name, null); },
      }});
      if (locks) Object.defineProperty(w.navigator, 'locks', {configurable: true, value: locks});
      w.fetch = async (url, options = {}) => {
        requests.push({url: String(url), options, tab: tabs.indexOf(w)});
        if (api.answer) { const custom = await api.answer(String(url), options); if (custom) return custom; }
        if (String(url) === `${AUTH}/auth/v1/token?grant_type=refresh_token`) {
          await tick(20);
          const used = JSON.parse(options.body).refresh_token, user = used.split('-')[1];
          refreshCount++;
          return {ok: true, status: 200, json: async () => timed(user, 100 + refreshCount, 0)};
        }
        if (String(url).startsWith(`${AUTH}/auth/v1/logout`)) return {ok: true, status: 204, json: async () => ({})};
        throw new Error(`Unexpected request: ${url}`);
      };
      w.eval(source);
      w.PullTheoryHubSession.configure({supabase_url: AUTH, publishable_key: 'publishable'});
      w.events = [];
      for (const name of ['hub-session-updated', 'hub-session-cleared', 'hub-session-ended']) {
        w.addEventListener(name, event => w.events.push(event.detail?.reason ? `${name}:${event.detail.reason}` : name));
      }
      tabs.push(w);
      return w;
    },
    close() { tabs.forEach(w => w.close()); },
  };
  return api;
}

(async () => {
  // The device copy is the session: nothing is kept per tab, and a new tab has it at once.
  {
    const d = device(), a = d.tab(), b = d.tab();
    a.PullTheoryHubSession.save(session('a'));
    assert.equal(JSON.parse(d.data.get(DEVICE)).session.access_token, 'access-a-1');
    assert.equal(a.sessionStorage.getItem(KEY), null, 'no per-tab copy');
    assert.equal(b.PullTheoryHubSession.read().access_token, 'access-a-1');
    d.close(); checks++;
  }
  // A reload that lost the tab storage (iOS) still restores from the device.
  {
    const w = page(), hub = w.PullTheoryHubSession;
    hub.save(session('a'));
    w.sessionStorage.clear();
    assert.equal(hub.read().access_token, 'access-a-1');
    checks++;
  }
  // A per-tab copy left by an older build moves to the device once; the device copy wins over a stale one.
  {
    const w = page(), hub = w.PullTheoryHubSession;
    w.sessionStorage.setItem(KEY, JSON.stringify(session('a')));
    assert.equal(hub.read().access_token, 'access-a-1');
    assert.equal(JSON.parse(w.localStorage.getItem(DEVICE)).session.user.id, 'a');
    assert.equal(w.sessionStorage.getItem(KEY), null);
    const w2 = page();
    w2.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now(), session: session('a', 2)}));
    w2.sessionStorage.setItem(KEY, JSON.stringify(session('a', 1)));
    assert.equal(w2.PullTheoryHubSession.read().access_token, 'access-a-2');
    assert.equal(w2.sessionStorage.getItem(KEY), null);
    checks++;
  }
  // Signing out removes it everywhere on the device.
  {
    const w = page(), hub = w.PullTheoryHubSession;
    hub.save(session('a')); hub.clear();
    assert.equal(w.sessionStorage.getItem(KEY), null);
    assert.equal(w.localStorage.getItem(DEVICE), null);
    assert.equal(hub.read(), null);
    assert.equal(hub.current(), null);
    checks++;
  }
  // Signing out of one account never removes another account's device copy.
  {
    const w = page(), hub = w.PullTheoryHubSession;
    hub.save(session('a'));
    w.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now(), session: session('b')}));  // another tab signed in as b
    hub.clear();
    assert.equal(JSON.parse(w.localStorage.getItem(DEVICE)).session.user.id, 'b');
    checks++;
  }
  // 30-day sliding expiry: an old copy, or one without a refresh token, is ignored and removed; a save restarts the clock.
  {
    const w = page(), hub = w.PullTheoryHubSession;
    w.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now() - 31 * 24 * 3600 * 1000, session: session('a')}));
    assert.equal(hub.read(), null);
    assert.equal(w.localStorage.getItem(DEVICE), null);
    w.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now(), session: {access_token: 'x', user: {id: 'a'}}}));
    assert.equal(hub.read(), null);
    w.localStorage.setItem(DEVICE, 'not json');
    assert.equal(hub.read(), null);
    w.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now() - 29 * 24 * 3600 * 1000, session: session('a')}));
    assert.equal(hub.read().user.id, 'a');
    hub.save(session('a', 2));
    assert.ok(Date.now() - JSON.parse(w.localStorage.getItem(DEVICE)).saved_at < 5000);
    checks++;
  }
  // A used refresh token recovers the newer session of the same account only.
  {
    const w = page(), hub = w.PullTheoryHubSession;
    const old = session('a', 1);
    hub.save(session('a', 2));
    assert.equal(hub.recover(old).access_token, 'access-a-2');
    assert.equal(hub.recover(session('a', 2)), null, 'the same session is not a recovery');
    assert.equal(hub.recover(session('b', 1)), null, 'never another account');
    assert.equal(hub.recover(null), null);
    checks++;
  }
  // Storage that is full (writes throw) or blocked (reads throw) leaves the tab working, with no error.
  {
    const w = page(), hub = w.PullTheoryHubSession;
    const original = w.Storage.prototype.setItem;
    w.Storage.prototype.setItem = function (name, value) {
      if (this === w.localStorage) throw new Error('QuotaExceededError');
      return original.call(this, name, value);
    };
    hub.save(session('a'));
    assert.equal(hub.read().access_token, 'access-a-1');
    w.Storage.prototype.setItem = original;
    const blocked = new JSDOM('<p></p>', {url: 'https://app.example.test/owner', runScripts: 'outside-only'}).window;
    const refuse = () => { throw new Error('SecurityError'); };
    Object.defineProperty(blocked, 'localStorage', {value: {getItem: refuse, setItem: refuse, removeItem: refuse}});
    Object.defineProperty(blocked, 'sessionStorage', {value: {getItem: refuse, setItem: refuse, removeItem: refuse}});
    blocked.eval(source);
    blocked.PullTheoryHubSession.save(session('a'));
    assert.equal(blocked.PullTheoryHubSession.read().access_token, 'access-a-1');
    blocked.PullTheoryHubSession.configure({supabase_url: AUTH, publishable_key: 'publishable'});
    blocked.fetch = async () => ({ok: true, status: 200, json: async () => session('a', 2)});
    assert.equal((await blocked.PullTheoryHubSession.refresh()).access_token, 'access-a-2');
    blocked.PullTheoryHubSession.clear();
    assert.equal(blocked.PullTheoryHubSession.read(), null);
    checks++;
  }
  // A refresh in one tab updates every tab, with one request to Supabase.
  {
    const d = device(), a = d.tab(), b = d.tab();
    a.PullTheoryHubSession.save(timed('a', 1, 0.1));
    b.PullTheoryHubSession.read();
    const fresh = await a.PullTheoryHubSession.refresh();
    assert.equal(d.refreshes(), 1);
    assert.equal(b.PullTheoryHubSession.current().access_token, fresh.access_token, 'the other tab holds the new token');
    assert.ok(b.events.includes('hub-session-updated'));
    assert.equal(b.events.includes('hub-session-ended:signed-out'), false);
    d.close(); checks++;
  }
  // Two tabs refreshing at once never spend the same refresh token: the loser reads the winner's token.
  for (const webLocks of [false, true]) {
    const d = device();
    if (webLocks) d.useWebLocks();
    const a = d.tab(), b = d.tab(), c = d.tab();
    a.PullTheoryHubSession.save(timed('a', 1, 0.1));
    b.PullTheoryHubSession.read(); c.PullTheoryHubSession.read();
    // Each tab still holds the old token when it asks (the storage event has not been acted on).
    const results = await Promise.all([a, b, c].map(w => w.PullTheoryHubSession.refresh()));
    assert.equal(d.refreshes(), 1, `one refresh request (${webLocks ? 'navigator.locks' : 'storage lock'})`);
    assert.equal(new Set(results.map(r => r.access_token)).size, 1);
    assert.equal(new Set(d.requests.map(r => JSON.parse(r.options.body).refresh_token)).size, 1);
    assert.equal(d.data.has('drop_rate_hub_session_lock'), false, 'the lock is released');
    // Calls made together in one tab share one refresh too.
    const [x, y] = await Promise.all([a.PullTheoryHubSession.refresh(), a.PullTheoryHubSession.refresh()]);
    assert.equal(x, y);
    assert.equal(d.refreshes(), 2);
    d.close(); checks++;
  }
  // Supabase says the refresh token was already used: the newer session of the same account is used instead of signing out.
  {
    const d = device(), a = d.tab();
    a.PullTheoryHubSession.save(session('a', 1));
    d.answer = async url => {
      if (!url.includes('grant_type=refresh_token')) return null;
      d.data.set(DEVICE, JSON.stringify({saved_at: Date.now(), session: session('a', 2)}));  // the other tab finished first, unseen
      return {ok: false, status: 400, json: async () => ({code: 'refresh_token_already_used'})};
    };
    assert.equal((await a.PullTheoryHubSession.refresh()).access_token, 'access-a-2');
    // With nothing newer it is an expired session, and the page decides what to show.
    d.answer = async url => (url.includes('grant_type=refresh_token')
      ? {ok: false, status: 400, json: async () => ({code: 'refresh_token_not_found'})} : null);
    await assert.rejects(a.PullTheoryHubSession.refresh(), error => error.sessionExpired === true);
    assert.equal(a.PullTheoryHubSession.read().access_token, 'access-a-2', 'a failed refresh does not sign the device out by itself');
    d.close(); checks++;
  }
  // Refresh ahead of expiry: at about 80% of the token's life, without waiting for a 401.
  {
    const d = device(), a = d.tab(), hub = a.PullTheoryHubSession;
    const young = timed('a', 1, 0.1), claims = JSON.parse(Buffer.from(young.access_token.split('.')[1], 'base64url'));
    assert.equal(hub.refreshDueAt(young), (claims.iat + 2880) * 1000, '80% of a one-hour token is 48 minutes');
    assert.equal(hub.refreshDueAt(session('a')), null, 'an unreadable token is left to the 401 path');
    assert.equal(hub.refreshDueAt({access_token: 'opaque', expires_at: 2000, expires_in: 1000}), 1800 * 1000);
    hub.save(young);
    await tick(60);
    assert.equal(d.refreshes(), 0, 'a young token is not renewed');
    hub.save(timed('a', 2, 0.9));
    await until(() => d.refreshes() === 1, 'a token past 80% of its life is renewed');
    await until(() => hub.current().refresh_token !== 'refresh-a-2');
    assert.ok(hub.refreshDueAt(hub.current()) > Date.now(), 'the next renewal is scheduled from the new token');
    await tick(60);
    assert.equal(d.refreshes(), 1, 'renewed once');
    d.close(); checks++;
  }
  // A hidden tab leaves early renewal to the tab in use, and checks again when it is shown.
  {
    const d = device(), a = d.tab(), hub = a.PullTheoryHubSession;
    let visibility = 'hidden';
    Object.defineProperty(a.document, 'visibilityState', {configurable: true, get: () => visibility});
    hub.save(timed('a', 1, 0.9));
    await tick(60);
    assert.equal(d.refreshes(), 0);
    visibility = 'visible';
    a.document.dispatchEvent(new a.Event('visibilitychange'));
    await until(() => d.refreshes() === 1, 'renewed when the tab is shown');
    await until(() => hub.current().refresh_token !== 'refresh-a-1');
    d.close(); checks++;
  }
  // Sign-out in one tab signs every tab out and revokes the refresh token at Supabase.
  {
    const d = device(), a = d.tab(), b = d.tab();
    const signedIn = timed('a', 1, 0.1);
    a.PullTheoryHubSession.save(signedIn);
    b.PullTheoryHubSession.read();
    const revoked = a.PullTheoryHubSession.signOut();
    assert.equal(d.data.has(DEVICE), false, 'the device copy is gone before any request finishes');
    assert.equal(b.PullTheoryHubSession.current(), null);
    assert.ok(b.events.includes('hub-session-ended:signed-out'));
    assert.ok(b.events.includes('hub-session-cleared'));
    assert.equal(b.PullTheoryHubSession.read(), null);
    assert.equal(await revoked, true);
    const logout = d.requests.find(r => r.url.includes('/logout'));
    assert.equal(logout.url, `${AUTH}/auth/v1/logout?scope=local`);
    assert.equal(logout.options.method, 'POST');
    assert.equal(logout.options.headers.Authorization, `Bearer ${signedIn.access_token}`);
    assert.equal(logout.options.keepalive, true, 'the request outlives the page that is leaving');
    // A failed revocation still leaves the device signed out.
    a.PullTheoryHubSession.save(timed('a', 2, 0.1));
    d.answer = async url => (url.includes('/logout') ? {ok: false, status: 503, json: async () => ({})} : null);
    assert.equal(await a.PullTheoryHubSession.signOut(), false);
    assert.equal(d.data.has(DEVICE), false);
    d.close(); checks++;
  }
  // An expired access token is renewed once so Supabase accepts the revocation.
  {
    const d = device(), a = d.tab();
    Object.defineProperty(a.document, 'visibilityState', {configurable: true, get: () => 'hidden'});  // no early renewal in this check
    const iat = now() - 7200;
    a.PullTheoryHubSession.save({access_token: jwt({sub: 'a', iat, exp: iat + 3600}), refresh_token: 'refresh-a-1', user: {id: 'a'}});
    assert.equal(await a.PullTheoryHubSession.signOut(), true);
    assert.deepEqual(d.requests.map(r => r.url.replace(AUTH, '')), ['/auth/v1/token?grant_type=refresh_token', '/auth/v1/logout?scope=local']);
    assert.equal(JSON.parse(d.requests[0].options.body).refresh_token, 'refresh-a-1');
    assert.match(d.requests[1].options.headers.Authorization, /^Bearer [\w-]+\.[\w-]+\.sig$/);
    assert.notEqual(d.requests[1].options.headers.Authorization, `Bearer ${jwt({sub: 'a', iat, exp: iat + 3600})}`, 'the fresh token is the one presented');
    assert.equal(d.data.has(DEVICE), false, 'the renewed session is never saved back');
    d.close(); checks++;
  }
  // "Sign out everywhere" uses Supabase's global scope and keeps this device signed in if it could not be done.
  {
    const d = device(), a = d.tab(), b = d.tab();
    a.PullTheoryHubSession.save(timed('a', 1, 0.1));
    b.PullTheoryHubSession.read();
    d.answer = async url => (url.includes('/logout') ? {ok: false, status: 503, json: async () => ({})} : null);
    await assert.rejects(a.PullTheoryHubSession.signOutEverywhere());
    assert.equal(d.data.has(DEVICE), true, 'still signed in after a failure');
    d.answer = null;
    assert.equal(await a.PullTheoryHubSession.signOutEverywhere(), true);
    assert.equal(d.requests.at(-1).url, `${AUTH}/auth/v1/logout?scope=global`);
    assert.equal(d.data.has(DEVICE), false);
    assert.ok(b.events.includes('hub-session-ended:signed-out'));
    d.close(); checks++;
  }
  // A different person signing in from another tab ends this tab's session without touching theirs.
  {
    const d = device(), a = d.tab(), b = d.tab();
    a.PullTheoryHubSession.save(session('a'));
    const guard = a.PullTheoryHubSession.capture(() => a.PullTheoryHubSession.current());
    a.addEventListener('hub-session-ended', () => a.PullTheoryHubSession.clear());   // what the hubs do
    b.PullTheoryHubSession.save(session('b'));
    assert.ok(a.events.includes('hub-session-ended:switched'));
    assert.equal(JSON.parse(d.data.get(DEVICE)).session.user.id, 'b', "the new account's copy survives the old tab's clean-up");
    assert.throws(guard, error => error.code === 'SESSION_CHANGED', 'requests in flight for the old account are refused');
    assert.equal(b.PullTheoryHubSession.current().user.id, 'b');
    assert.equal(b.events.some(name => name.startsWith('hub-session-ended')), false);
    d.close(); checks++;
  }
  // No token in any URL, on any channel message, or in a log line.
  {
    const d = device(), a = d.tab(), b = d.tab();
    const first = timed('a', 1, 0.1);
    a.PullTheoryHubSession.save(first);
    b.PullTheoryHubSession.read();
    const second = await a.PullTheoryHubSession.refresh();
    await a.PullTheoryHubSession.signOutEverywhere();
    const secrets = [first.access_token, first.refresh_token, second.access_token, second.refresh_token];
    for (const request of d.requests) {
      for (const secret of secrets) assert.equal(request.url.includes(secret), false, `no token in ${request.url.split('?')[0]}`);
      assert.doesNotMatch(request.url, /[?&](access_token|refresh_token|token|jwt)=/);
    }
    assert.doesNotMatch(source, /console\.|alert\(/, 'the session file logs nothing');
    assert.doesNotMatch(source, /postMessage\(\{[^}]*(session|token)/, 'tab messages never carry the session');
    assert.doesNotMatch(source, /location\.(assign|replace|href)[^\n]*token/);
    d.close(); checks++;
  }
  // Both hubs renew through hub-session.js only, follow other tabs, and revoke on sign-out.
  {
    for (const text of [portal, app]) {
      const block = text.slice(text.indexOf('async function refreshSession()'), text.indexOf('async function apiRequest('));
      assert.match(block, /await window\.PullTheoryHubSession\.refresh\(\)/);
      assert.doesNotMatch(block, /grant_type=refresh_token/);
      assert.match(text, /window\.PullTheoryHubSession\.configure\(state\.config\)/);
      assert.match(text, /addEventListener\("hub-session-updated"/);
      assert.match(text, /addEventListener\("hub-session-ended"/);
      assert.match(text, /window\.PullTheoryHubSession\.signOut\(\);/);
    }
    assert.match(ownerHtml, /<button id="owner-signout-everywhere"[^>]*type="button">Sign out everywhere<\/button>/);
    assert.match(portal, /await window\.PullTheoryHubSession\.signOutEverywhere\(\);/);
    // The session key is touched by this one file.
    for (const name of fs.readdirSync(staticDir).filter(file => file.endsWith('.js') && file !== 'hub-session.js')) {
      const text = fs.readFileSync(path.join(staticDir, name), 'utf8');
      assert.doesNotMatch(text, /drop_rate_hub_session/, `${name} must use PullTheoryHubSession`);
    }
    checks++;
  }
  console.log('Hub session: ' + checks + ' device copy, cross-tab refresh and sign-out, early renewal, lock, revocation, account-switch and no-token-in-URL scenarios passed.');
})().catch(error => { console.error(error); process.exit(1); });
