/* "Wanted now" rows carry the exact printing's reference picture (owner, 24 Dec 2026). The real
   owner-wanted.js runs in jsdom; only the network is a fake.
   - Each row asks the signed-in catalogue route for its own key (provider, game, language, printing):
     a Japanese card asks for the Japanese picture, never another language.
   - No picture (404), a provider failure (502), a non-picture answer, a thrown request or a malformed
     key leaves a blank tile; name, details and price read exactly as before.
   - At most four pictures are requested at once; "Show more" rows get theirs too; no row is asked twice.
   - Without a session nothing is requested. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/owner-wanted.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 40; i++) await tick(); };
const card = (n, extra = {}) => ({card_key: `TCGdex|POKEMON_TCG|Japanese|M2a-${n}`, name: `Card ${n}`, number: `${n}/193`,
  set_name: 'MEGA Dream ex (M2a)', language: 'Japanese', price_minor: 2668, reasons: ['Searched for in our store'], ...extra});

function fixture({cards, answer, session = true, total = cards.length, first = 8}) {
  const dom = new JSDOM('<main id="owner-view-overview"><section class="owner-latest-panel"></section></main>',
    {url: 'https://example.test', runScripts: 'outside-only'});
  const w = dom.window, asked = [], revoked = [];
  let open = 0, most = 0;
  w.URL.createObjectURL = () => `blob:${asked.length}`; w.URL.revokeObjectURL = url => revoked.push(url);
  w.eval(`var state = {session: ${session ? "{access_token: 'tok'}" : 'null'}};`);
  let offset = 0;
  w.apiRequest = async url => {
    const limit = Number(new URL(url, 'https://example.test').searchParams.get('limit'));
    const page = cards.slice(offset, offset + limit); offset += page.length;
    return {total, cards: page};
  };
  w.fetch = async (url, options) => {
    asked.push({url, auth: options.headers.Authorization});
    open += 1; most = Math.max(most, open);
    await tick();
    open -= 1;
    return answer(url);
  };
  w.eval(source);
  w.document.dispatchEvent(new w.Event('hub:overview-updated'));
  const rows = () => [...w.document.querySelectorAll('.owner-wanted-row')];
  // jsdom never loads a picture itself: fire the load a browser would.
  const loadAll = () => { /* images are appended only after load */ };
  return {w, asked, revoked, rows, most: () => most, loadAll, close: () => w.close()};
}
const png = () => ({ok: true, blob: async () => ({type: 'image/png'})});

(async () => {
  let checks = 0;
  { // The exact printing is asked for, signed in; the row reads as before.
    const f = fixture({cards: [card(223, {name: 'Mega Charizard X ex'})], answer: png});
    await settle();
    assert.equal(f.asked.length, 1);
    const q = new URL(f.asked[0].url, 'https://example.test');
    assert.equal(q.pathname, '/api/v1/catalogue-browser/reference-image');
    assert.deepEqual(Object.fromEntries(q.searchParams), {provider: 'TCGdex', system_code: 'POKEMON_TCG',
      language: 'Japanese', provider_id: 'M2a-223', size: 'grid'});
    assert.equal(f.asked[0].auth, 'Bearer tok');
    const row = f.rows()[0];
    assert.deepEqual([...row.children].map(n => n.className), ['owner-wanted-thumb', 'owner-wanted-text', 'owner-wanted-price']);
    assert.equal(row.querySelector('.owner-wanted-name').textContent, 'Mega Charizard X ex');
    assert.equal(row.querySelector('.owner-wanted-meta').textContent, '223/193 · MEGA Dream ex (M2a) · Japanese');
    assert.equal(row.querySelector('.owner-wanted-price').textContent, '£26.68');
    assert.equal(row.querySelector('.owner-wanted-thumb').getAttribute('aria-hidden'), 'true');
    f.close(); checks++;
  }
  { // No picture, provider failure, wrong kind of answer, thrown request: a blank tile, nothing else changes.
    for (const answer of [() => ({ok: false, status: 404}), () => ({ok: false, status: 502}),
      () => ({ok: true, blob: async () => ({type: 'text/html'})}), () => { throw new Error('offline'); }]) {
      const f = fixture({cards: [card(1), card(2)], answer});
      await settle();
      assert.equal(f.asked.length, 2, 'each row asked once, no retry');
      assert.equal(f.w.document.querySelectorAll('.owner-wanted-thumb img').length, 0);
      assert.equal(f.rows().length, 2);
      assert.equal(f.w.document.querySelector('.owner-wanted-status').textContent, '2 of 2 wanted cards · prices are UK market prices');
      f.close();
    }
    checks++;
  }
  { // A key that is not exactly provider|game|language|printing asks for nothing.
    const f = fixture({cards: [card(1, {card_key: 'TCGdex|POKEMON_TCG|Japanese'}), card(2, {card_key: null}),
      card(3, {card_key: 'TCGdex||Japanese|M2a-3'}), card(4, {card_key: 'a|b|c|d|e'})], answer: png});
    await settle();
    assert.equal(f.asked.length, 0);
    assert.equal(f.w.document.querySelectorAll('.owner-wanted-thumb').length, 4, 'the blank tile keeps rows in line');
    f.close(); checks++;
  }
  { // Four at a time; "Show more" rows get pictures; nothing is asked twice.
    const cards = Array.from({length: 20}, (_, i) => card(i + 1));
    const f = fixture({cards, answer: png});
    await settle();
    assert.equal(f.asked.length, 8);
    f.w.document.querySelector('.owner-wanted-more').click();
    await settle();
    assert.equal(f.rows().length, 20);
    assert.equal(f.asked.length, 20);
    assert.equal(new Set(f.asked.map(a => a.url)).size, 20);
    assert.ok(f.most() <= 4, `at most four at once, saw ${f.most()}`);
    f.close(); checks++;
  }
  { // Signed out: nothing is requested.
    const f = fixture({cards: [card(1)], answer: png, session: false});
    await settle();
    assert.equal(f.asked.length, 0);
    assert.equal(f.rows().length, 1);
    f.close(); checks++;
  }
  { // The picture is shown only once it has loaded, and its temporary address is released either way.
    const f = fixture({cards: [card(1), card(2)], answer: png});
    const made = [];
    const create = f.w.document.createElement.bind(f.w.document);
    f.w.document.createElement = tag => { const el = create(tag); if (tag === 'img') made.push(el); return el; };
    await settle();
    assert.equal(made.length, 2);
    assert.equal(f.w.document.querySelectorAll('.owner-wanted-thumb img').length, 0, 'not shown before it loads');
    made[0].dispatchEvent(new f.w.Event('load')); made[1].dispatchEvent(new f.w.Event('error'));
    const tiles = [...f.w.document.querySelectorAll('.owner-wanted-thumb')];
    assert.equal(tiles[0].querySelectorAll('img').length, 1);
    assert.equal(tiles[1].querySelectorAll('img').length, 0);
    assert.equal(f.revoked.length, 2);
    f.close(); checks++;
  }
  { // Where the browser can tell, a picture is asked for only when its row nears the screen.
    const cards = [card(1), card(2), card(3)];
    const dom = new JSDOM('<main id="owner-view-overview"></main>', {url: 'https://example.test', runScripts: 'outside-only'});
    const w = dom.window, asked = [], watched = [];
    let fire = null;
    w.IntersectionObserver = function (callback) { fire = callback; this.observe = el => watched.push(el); this.unobserve = el => watched.splice(watched.indexOf(el), 1); };
    w.eval("var state = {session: {access_token: 'tok'}};");
    w.apiRequest = async () => ({total: 3, cards});
    w.fetch = async url => { asked.push(url); return {ok: false}; };
    w.eval(source);
    w.document.dispatchEvent(new w.Event('hub:overview-updated'));
    await settle();
    assert.equal(watched.length, 3); assert.equal(asked.length, 0, 'nothing asked while off screen');
    const second = watched[1];
    fire([{isIntersecting: false, target: watched[0]}, {isIntersecting: true, target: second}]);
    await settle();
    assert.equal(asked.length, 1); assert.match(asked[0], /provider_id=M2a-2&/);
    assert.ok(!watched.includes(second), 'a row is asked once');
    w.close(); checks++;
  }
  console.log(`owner-wanted-pictures: ${checks} checks passed`);
})().catch(error => { console.error(error); process.exit(1); });
