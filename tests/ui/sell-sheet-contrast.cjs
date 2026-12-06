// 24-G: the Sell sheet is white inside the dark hub. Live check, 4 Dec 2026:
// the hub's light heading colour (premium-hub.css, !important) made the
// sheet's title #f7f9fc on white, so "Sell <card>" was invisible. This loads
// every stylesheet owner.html links, in page order, opens the real sheet and
// asserts readable contrast for each piece of text against its own background.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const base = path.join(__dirname, '../../backend/app/static');
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); };

const html = fs.readFileSync(path.join(base, 'owner.html'), 'utf8');
const sheets = [...html.matchAll(/<link[^>]+rel="stylesheet"[^>]+href="\/assets\/([^"?]+\.css)/g)].map(match => match[1]);
assert.ok(sheets.includes('owner-quick-sell.css') && sheets.includes('premium-hub.css'), 'owner.html links both stylesheets');
const css = sheets.filter(name => fs.existsSync(path.join(base, name)))
  .map(name => fs.readFileSync(path.join(base, name), 'utf8')).join('\n');

function rgb(value) {
  const match = /rgba?\(\s*(\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?/.exec(value || '');
  if (match) return {r: +match[1], g: +match[2], b: +match[3], a: match[4] === undefined ? 1 : +match[4]};
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec((value || '').trim());
  if (!hex) return null;
  const digits = hex[1].length === 3 ? [...hex[1]].map(d => d + d).join('') : hex[1];
  return {r: parseInt(digits.slice(0, 2), 16), g: parseInt(digits.slice(2, 4), 16), b: parseInt(digits.slice(4, 6), 16), a: 1};
}

function luminance({r, g, b}) {
  const channel = c => { c /= 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

(async () => {
  const dom = new JSDOM(`<!doctype html><html><head><style>${css}</style></head>
    <body class="owner-portal-page premium-hub"><div id="host"></div></body></html>`,
  {url: 'https://example.test/owner', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window;
  const run = code => vm.runInContext(code, dom.getInternalVMContext());
  run(`var state = {access: {business_allowed: false}, ownerChannelSummaries: [{code: 'EBAY', connected: true, sync_enabled: false}]};
       async function apiRequest() { return {state: 'LIVE', item: {store_price_minor: 876, version: 2, status: 'APPROVED', sale_intent: 'FOR_SALE'}}; }`);
  run(fs.readFileSync(path.join(base, 'owner-quick-sell.js'), 'utf8'));
  const quick = w.DropRateQuickSell;

  // A custom property the cascade leaves unresolved is read from the element.
  const resolve = (element, value) => {
    const variable = /^var\((--[\w-]+)(?:,\s*([^)]+))?\)$/.exec((value || '').trim());
    if (!variable) return value;
    for (let node = element; node; node = node.parentElement) {
      const own = w.getComputedStyle(node).getPropertyValue(variable[1]).trim();
      if (own) return own;
    }
    return variable[2] || value;
  };
  const colourOf = element => rgb(resolve(element, w.getComputedStyle(element).color));
  const backgroundOf = element => {
    for (let node = element; node; node = node.parentElement) {
      const value = rgb(resolve(node, w.getComputedStyle(node).backgroundColor));
      if (value && value.a > 0) return value;
    }
    return {r: 255, g: 255, b: 255, a: 1};
  };
  let checked = 0;
  const readable = (element, label, minimum = 4.5) => {
    assert.ok(element, `${label} is on the sheet`);
    const text = colourOf(element), background = backgroundOf(element);
    assert.ok(text, `${label} has a resolvable colour (${w.getComputedStyle(element).color})`);
    const ratio = contrast(text, background);
    assert.ok(ratio >= minimum, `${label}: contrast ${ratio.toFixed(2)} is below ${minimum} (text ${JSON.stringify(text)} on ${JSON.stringify(background)})`);
    checked++;
  };

  const item = {id: 'luffy', name: 'Monkey.D.Luffy', version: 1, status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION',
    store_price_minor: 876, market_value_minor: 544, condition: 'Near Mint', grouped_quantity: 1};
  const sheet = quick.openSheet(item);
  await tick();
  const sheetBackground = backgroundOf(sheet);
  assert.ok(luminance(sheetBackground) > 0.8, 'the sheet itself is light');
  readable(sheet.querySelector('h2'), 'Sheet title "Sell Monkey.D.Luffy"');
  readable(sheet.querySelector('.owner-sell-sheet-close'), 'Close button');
  readable(sheet.querySelector('.owner-sell-sheet-status'), 'On-sale status line');
  readable(sheet.querySelector('.owner-sell-sheet-price'), 'Price label');
  readable(sheet.querySelector('.owner-sell-sheet-value'), "Today's value line");
  readable(sheet.querySelector('.owner-sell-sheet-condition'), 'Condition line');
  for (const row of sheet.querySelectorAll('.owner-sell-sheet-where li')) {
    readable(row.querySelector('strong'), `Channel name ${row.dataset.channel}`);
    readable(row.querySelector('span'), `Channel note ${row.dataset.channel}`);
  }
  readable(sheet.querySelector('[data-sell-price]'), 'Price field text');
  readable(sheet.querySelector('.owner-sell-sheet-actions button'), 'List it button');

  // The saved £8.76 is far from today's £5.44: List it asks first (live check).
  [...sheet.querySelectorAll('button')].find(b => b.textContent === 'List it').click();
  await tick();
  const confirm = sheet.querySelector('.owner-sell-sheet-confirm');
  assert.equal(confirm.hidden, false);
  assert.match(confirm.textContent, /£8\.76 is far from today's value of about £5\.44/);
  readable(confirm, 'Price confirmation');

  const result = sheet.querySelector('.owner-quick-sell-result');
  for (const tone of ['info', 'success', 'warning', 'error']) {
    result.hidden = false;
    result.className = `owner-quick-sell-result is-${tone}`;
    result.textContent = 'Not on sale yet: example.';
    readable(result, `One-line result (${tone})`);
  }

  // On sale: Change price and Stop selling are both readable.
  quick.closeSheet();
  const live = quick.openSheet({...item, status: 'APPROVED', sale_intent: 'FOR_SALE'});
  await tick();
  const [change, stop] = live.querySelectorAll('.owner-sell-sheet-actions button');
  readable(change, 'Change price button');
  readable(stop, 'Stop selling button');
  quick.closeSheet();
  w.close();
  console.log(`Sell sheet contrast: ${checked} text elements readable on the sheet inside the dark hub (minimum 4.5:1), and the far-price question shows.`);
})().catch(error => { console.error(error); process.exitCode = 1; });
