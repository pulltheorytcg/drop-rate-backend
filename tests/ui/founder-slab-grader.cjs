// Founders page: "Slab grader photos" card (owner decision 5 Dec 2026). Check is a dry run through the
// app's own authenticated client; Apply is enabled only after a check found matches, asks for
// confirmation inside the card naming the count (the browser's confirm() is suppressed in embedded
// browsers, so it is never used), and sends apply=true. Values are shown as text, never as HTML.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-dashboard.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

function fixture(answer) {
  const dom = new JSDOM(`<main>
    <section id="owner-view-settings"><button class="workspace-back">Back</button></section>
    <section id="owner-view-founders" class="hidden"><div class="business-heading"><h1>x</h1><p>y</p></div>
      <div id="business-content"></div></section></main>`, {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.DropRateWorkspace = {icon: () => w.document.createElement('span')};
  w.activateOwnerView = () => {};
  w.confirm = () => { throw new Error('window.confirm must not be used'); };
  w.apiRequest = async (url, options = {}) => {
    calls.push({url, method: options.method || 'GET'});
    if (url.startsWith('/api/v1/catalogue-browser/coverage')) throw new Error('not in this test');
    return answer(url);
  };
  w.eval(source);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="Slab grader photos"]');
  const [check, apply, yes, cancel] = panel.querySelectorAll('button');
  const confirmBox = panel.querySelector('[aria-label="Confirm applying grader photos"]');
  return {dom, w, calls, panel, check, apply, yes, cancel, confirmBox, status: panel.querySelector('[role="status"]')};
}

const ITEMS = [
  {grader: 'ACE', certificate: '590532', card_name: 'Nico Robin (Premium Card Collection)', outcome: 'MATCH', images: ['FRONT'], existing_grader_rows: 1},
  {grader: 'PSA', certificate: '113437109', card_name: '<b>Eevee</b>', outcome: 'NOT_CHECKED_NO_PSA_TOKEN', images: [], existing_grader_rows: 2},
  {grader: 'PSA', certificate: '62398872', card_name: 'Charizard V', outcome: 'RECORD_IS_ANOTHER_CARD', images: [], existing_grader_rows: 0},
];

(async () => {
  let checks = 0;
  {
    const f = fixture(url => url.endsWith('?apply=true')
      ? {mode: 'APPLY', items: [{...ITEMS[0], saved: 1, prepared: ['READY']}, ITEMS[1], ITEMS[2]]}
      : {mode: 'DRY_RUN', items: ITEMS});
    assert.equal(f.apply.disabled, true, 'Apply waits for a check');
    f.apply.click(); await tick();
    assert.equal(f.calls.filter(call => call.url.includes('slab-grader')).length, 0);

    f.check.click(); await tick(); await tick();
    const check = f.calls.find(call => call.url.includes('slab-grader'));
    assert.deepEqual([check.url, check.method], ['/api/v1/founder/slab-grader-photos/backfill', 'POST']);
    const rows = [...f.panel.querySelectorAll('tbody tr')].map(row => [...row.cells].map(cell => cell.textContent));
    assert.deepEqual(rows[0], ['ACE', '590532', 'Nico Robin (Premium Card Collection)', 'Matches', 'FRONT', '1', '']);
    assert.equal(rows[1][2], '<b>Eevee</b>', 'card names are text, never HTML');
    assert.equal(f.panel.querySelector('tbody b'), null);
    assert.equal(rows[1][3], 'Not checked (PSA token not set)');
    assert.match(f.status.textContent, /Checked 3 slab\(s\): 1 match with a grader photo\. Nothing has changed\./);
    assert.equal(f.apply.disabled, false);

    assert.equal(f.confirmBox.hidden, true);
    f.apply.click(); await tick();
    assert.equal(f.confirmBox.hidden, false);
    assert.match(f.confirmBox.textContent, /^Apply to 1 slab\? .*Nothing is published/);
    assert.deepEqual([f.yes.textContent, f.cancel.textContent], ['Yes, apply', 'Cancel']);
    assert.equal(f.apply.disabled, true, 'one confirm at a time');
    f.cancel.click(); await tick();
    assert.equal(f.confirmBox.hidden, true); assert.equal(f.apply.disabled, false);
    assert.equal(f.calls.filter(call => call.url.endsWith('?apply=true')).length, 0, 'cancel sends nothing');

    f.apply.click(); await tick(); f.yes.click(); await tick(); await tick();
    assert.equal(f.confirmBox.hidden, true);
    const applied = f.calls.filter(call => call.url.endsWith('?apply=true'));
    assert.equal(applied.length, 1); assert.equal(applied[0].method, 'POST');
    assert.match(f.status.textContent, /Applied: 1 slab\(s\) saved\. Nothing was published/);
    assert.equal(f.panel.querySelector('tbody tr').cells[6].textContent, '1 saved · READY');
    assert.equal(f.apply.disabled, true, 'a new check is needed before applying again');
    f.dom.window.close(); checks++;
  }
  {
    // No match: Apply stays off. Losing founder access clears the table.
    const f = fixture(() => ({mode: 'DRY_RUN', items: [ITEMS[2]]}));
    f.check.click(); await tick(); await tick();
    assert.equal(f.apply.disabled, true);
    f.w.document.dispatchEvent(new f.w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
    assert.equal(f.panel.querySelectorAll('tbody tr').length, 0);
    f.dom.window.close(); checks++;
  }
  {
    const f = fixture(() => { throw new Error('Platform admin access is required'); });
    f.check.click(); await tick(); await tick();
    assert.match(f.status.textContent, /Could not check: Platform admin access is required/);
    assert.equal(f.apply.disabled, true); assert.equal(f.check.disabled, false);
    f.dom.window.close(); checks++;
  }
  console.log(`Founder slab grader photos: ${checks} check, confirm, apply and access scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
