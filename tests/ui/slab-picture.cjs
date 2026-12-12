// 12 Dec 2026: the grader's slab photo on the scanner's slab result (static/slab-picture.js), in jsdom.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/slab-picture.js'), 'utf8');
const tick = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 2)); };

function page(answer) {
  const dom = new JSDOM('<body></body>', {url: 'https://example.test/owner', runScripts: 'outside-only'});
  const w = dom.window, calls = [];
  w.fetch = async (url, options) => { calls.push({url, options}); return answer(); };
  w.URL.createObjectURL = () => 'blob:slab'; w.URL.revokeObjectURL = () => {};
  w.eval(source);
  return {w, calls};
}
const image = (type = 'image/webp') => ({ok: true, blob: async () => ({type, size: 1000})});
const ctx = extra => ({runId: 'run-1', provider: 'ace', certificate: '590532', verified: true,
  session: () => ({access_token: 'tok'}), ...extra});

(async () => {
  // Nothing to ask for: not verified, another grader, no or odd certificate.
  {
    const {w, calls} = page(image);
    for (const extra of [{verified: false}, {verified: undefined}, {provider: 'BGS'}, {certificate: ''}, {certificate: '<x>'}]) {
      assert.equal(w.DropRateSlabPicture.render(ctx(extra)), null, JSON.stringify(extra));
    }
    assert.equal(w.DropRateSlabPicture.render(null), null);
    await tick(); assert.equal(calls.length, 0);
  }
  // Verified ACE: our own route with the session token, hidden until the picture loads, then ready + event.
  {
    const {w, calls} = page(image);
    const node = w.DropRateSlabPicture.render(ctx());
    assert.equal(node.hidden, true);
    assert.equal(node.querySelector('figcaption').textContent, "ACE's photo of this slab");
    let ready = 0; node.addEventListener('slabpicture:ready', () => ready++);
    await tick();
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, '/api/v1/grading-certificates/official-picture?provider=ACE&certificate=590532&side=FRONT');
    assert.equal(calls[0].options.headers.Authorization, 'Bearer tok');
    const img = node.querySelector('img');
    assert.equal(img.src, 'blob:slab');
    img.dispatchEvent(new w.Event('load'));
    assert.equal(node.hidden, false); assert.equal(node.dataset.ready, 'true'); assert.equal(ready, 1);
  }
  // Switched off (404), not an image, or fetch failing: the node stays hidden; the scanner keeps its card art.
  for (const answer of [() => ({ok: false}), () => image('text/html'), () => { throw new Error('offline'); }]) {
    const {w} = page(answer);
    const node = w.DropRateSlabPicture.render(ctx({provider: 'PSA', certificate: '113437109'}));
    await tick();
    assert.equal(node.hidden, true); assert.equal(node.dataset.ready, undefined);
    assert.equal(node.querySelector('img').getAttribute('src'), null);
  }
  // Never the grader's own host in the page.
  assert.doesNotMatch(source, /digitaloceanspaces|psacard|https:\/\//);
  console.log('slab picture: ok');
})().catch(error => { console.error(error); process.exit(1); });
