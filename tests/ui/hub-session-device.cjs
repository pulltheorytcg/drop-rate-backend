/* Plan 17 WP-E, owner decision 29 Nov 2026 ("Yes, stay signed in"): the
   sign-in survives an iPhone Safari reload that drops the tab's own storage.
   It is removed on sign-out, ignored after 30 days, never crosses accounts,
   and a refresh token that another tab already used recovers instead of
   signing the person out. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/hub-session.js'), 'utf8');
const portal = fs.readFileSync(path.join(__dirname, '../../backend/app/static/owner-portal.js'), 'utf8');
const app = fs.readFileSync(path.join(__dirname, '../../backend/app/static/app.js'), 'utf8');
const KEY = 'drop_rate_hub_session', DEVICE = 'drop_rate_hub_session_device';
let checks = 0;

function page() {
  const dom = new JSDOM('<p></p>', {url: 'https://app.example.test/owner', runScripts: 'outside-only'});
  dom.window.eval(source);
  return dom.window;
}
const session = (user, n = 1) => ({access_token: `access-${user}-${n}`, refresh_token: `refresh-${user}-${n}`, user: {id: user}});

// Saving keeps a device copy; a reload that lost the tab storage restores it.
{
  const w = page(), hub = w.PullTheoryHubSession;
  hub.save(session('a'));
  assert.equal(JSON.parse(w.localStorage.getItem(DEVICE)).session.access_token, 'access-a-1');
  w.sessionStorage.clear();                       // what iOS does to a killed tab
  const restored = hub.read();
  assert.equal(restored.access_token, 'access-a-1');
  assert.equal(JSON.parse(w.sessionStorage.getItem(KEY)).user.id, 'a', 'the tab copy is repopulated');
  checks++;
}
// Signing out removes it everywhere.
{
  const w = page(), hub = w.PullTheoryHubSession;
  hub.save(session('a')); hub.clear();
  assert.equal(w.sessionStorage.getItem(KEY), null);
  assert.equal(w.localStorage.getItem(DEVICE), null);
  assert.equal(hub.read(), null);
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
// A device copy older than 30 days, or without a refresh token, is ignored and removed.
{
  const w = page(), hub = w.PullTheoryHubSession;
  w.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now() - 31 * 24 * 3600 * 1000, session: session('a')}));
  assert.equal(hub.read(), null);
  assert.equal(w.localStorage.getItem(DEVICE), null);
  w.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now(), session: {access_token: 'x', user: {id: 'a'}}}));
  assert.equal(hub.read(), null);
  w.localStorage.setItem(DEVICE, 'not json');
  assert.equal(hub.read(), null);
  checks++;
}
// The tab's own session always wins over the device copy.
{
  const w = page(), hub = w.PullTheoryHubSession;
  hub.save(session('a'));
  w.localStorage.setItem(DEVICE, JSON.stringify({saved_at: Date.now(), session: session('b')}));
  assert.equal(hub.read().user.id, 'a');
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
// Storage that throws (private mode / full) leaves the tab session working.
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
  checks++;
}
// Both hubs use the recovery before declaring the session expired.
{
  for (const text of [portal, app]) {
    const block = text.slice(text.indexOf('async function refreshSession()'));
    const recover = block.indexOf('window.PullTheoryHubSession.recover?.(previous)');
    const expired = block.indexOf('error.sessionExpired ||=');
    assert.ok(recover > 0 && recover < expired);
    assert.match(block.slice(recover, expired), /saveSession\(newer\);\s*return newer\.access_token;/);
  }
  checks++;
}
console.log('Hub session device copy: ' + checks + ' restore, sign-out, expiry, account and recovery scenarios passed.');
