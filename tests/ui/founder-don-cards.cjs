// Founders page: "DON!! cards" card (handover item 5, 6 Dec 2026). Check is the dry run (GET report);
// "Add to library" is enabled only after a check found DON!! cards, confirms inside the card (never
// window.confirm) and posts {"confirm": "ADD_DON_CARDS"}. Values are text, never HTML.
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
    calls.push({url, method: options.method || 'GET', body: options.body});
    if (url.startsWith('/api/v1/catalogue-browser/coverage')) throw new Error('not in this test');
    return answer(url);
  };
  w.eval(source);
  w.document.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = w.document.querySelector('[aria-label="DON!! cards from CardTrader"]');
  const [check, add, yes, cancel] = panel.querySelectorAll('button');
  return {dom, w, calls, panel, check, add, yes, cancel, status: panel.querySelector('[role="status"]'),
          confirmBox: panel.querySelector('[aria-label="Confirm adding DON!! cards"]')};
}

const SETS = [{set: 'Egghead <b>DON</b> Pack', language: 'English', don_cards: 3, already_in_library: 1, new: 2, with_picture: 3},
              {set: 'Promo DON!!', language: 'Japanese', don_cards: 2, already_in_library: 0, new: 2, with_picture: 2}];

(async () => {
  let checks = 0;
  {
    const f = fixture(url => url.endsWith('/apply')
      ? {mode: 'APPLIED', added: 4, now_in_library: 5, per_set: SETS}
      : {mode: 'DRY_RUN', don_cards: 5, already_in_library: 1, new: 4, sets: 2, per_set: SETS});
    assert.equal(f.add.disabled, true, 'Add waits for a check');
    f.check.click(); await tick(); await tick();
    const check = f.calls.find(call => call.url.includes('don-cards'));
    assert.deepEqual([check.url, check.method], ['/api/v1/founder/library/don-cards/report', 'GET']);
    const rows = [...f.panel.querySelectorAll('tbody tr')].map(row => [...row.cells].map(cell => cell.textContent));
    assert.equal(rows[0].join('|'), 'Egghead <b>DON</b> Pack|English|3|1|2|3');
    assert.equal(f.panel.querySelector('tbody b'), null, 'set names are text');
    assert.match(f.status.textContent, /CardTrader has 5 DON!! card\(s\) in 2 set\(s\); 1 already in the library, 4 new\. Nothing has changed\./);
    assert.equal(f.add.disabled, false);

    f.add.click(); await tick();
    assert.equal(f.confirmBox.hidden, false);
    assert.match(f.confirmBox.textContent, /^Add 5 DON!! card\(s\) \(4 new\) to the card library\?/);
    f.cancel.click(); await tick();
    assert.equal(f.confirmBox.hidden, true);
    assert.equal(f.calls.filter(call => call.url.endsWith('/apply')).length, 0, 'cancel sends nothing');

    f.add.click(); await tick(); f.yes.click(); await tick(); await tick();
    const applied = f.calls.filter(call => call.url.endsWith('/apply'));
    assert.equal(applied.length, 1); assert.equal(applied[0].method, 'POST');
    assert.equal(applied[0].body, JSON.stringify({confirm: 'ADD_DON_CARDS'}));
    assert.match(f.status.textContent, /Added: 4 new DON!! card\(s\); 5 now in the library\. Nothing was published\./);
    assert.equal(f.add.disabled, true, 'a new check is needed before adding again');
    f.dom.window.close(); checks++;
  }
  {
    const f = fixture(() => { throw new Error('CardTrader is not configured (TCG_CARDTRADER_API_TOKEN)'); });
    f.check.click(); await tick(); await tick();
    assert.match(f.status.textContent, /Could not check: CardTrader is not configured/);
    assert.equal(f.add.disabled, true);
    f.w.document.dispatchEvent(new f.w.CustomEvent('hub:founder-access', {detail: {allowed: false}}));
    assert.equal(f.panel.querySelectorAll('tbody tr').length, 0);
    f.dom.window.close(); checks++;
  }
  console.log(`Founder DON!! cards: ${checks} check, confirm, add and error scenarios passed.`);
})().catch(error => { console.error(error); process.exit(1); });
