// Founders page: a card still appears when founder access is announced BEFORE founder-dashboard.js has built the
// card area (20 Dec 2026; seen in CI as every separate founder card missing). The scripts are deferred and run one
// after another, so the access check can answer in between. The dashboard says the access once more when its area
// exists; it says nothing when access was never given.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const read = name => fs.readFileSync(path.join(__dirname, '../../backend/app/static', name), 'utf8');
const card = read('founder-reader-indexes.js'), dashboard = read('founder-dashboard.js');

function page(hidden) {
  const dom = new JSDOM(`<main>
    <section id="owner-view-settings"><button class="workspace-back">Back</button></section>
    <section id="owner-view-founders" class="hidden"><div class="business-heading"><h1>x</h1><p>y</p></div>
      <div id="business-content"${hidden ? ' hidden' : ''}></div></section></main>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window;
  w.DropRateWorkspace = {icon: () => w.document.createElement('span')};
  w.activateOwnerView = () => {};
  w.eval(`var apiRequest = async () => { throw new Error('not in this test'); };`);
  return w;
}
const find = w => w.document.querySelector('[aria-label="Scanner picture indexes"]');

// Access first, the dashboard after: the card was not added at the announcement, and is once the area exists.
{
  const w = page(false);
  w.eval(card);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  assert.equal(find(w), null, 'no card area yet');
  w.eval(dashboard);
  const panel = find(w);
  assert.ok(panel && !panel.hidden && panel.closest('.founder-control-groups'), 'added when the area exists');
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  assert.equal(w.document.querySelectorAll('[aria-label="Scanner picture indexes"]').length, 1, 'added once');
}
// No access given (the content still hidden): the dashboard announces nothing.
{
  const w = page(true);
  let said = 0;
  w.document.addEventListener('hub:founder-access', () => { said += 1; });
  w.eval(card);
  w.eval(dashboard);
  assert.equal(said, 0);
  assert.equal(find(w), null);
}
// The usual order (dashboard first) is unchanged.
{
  const w = page(true);
  w.eval(card);
  w.eval(dashboard);
  w.document.getElementById('business-content').hidden = false;
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  assert.ok(find(w) && !find(w).hidden);
}
console.log('founder-cards-late-dashboard: ok');
