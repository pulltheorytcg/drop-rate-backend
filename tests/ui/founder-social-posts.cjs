// Founders page: "Social posts" (daily social posting, approval screen). Hidden until founder access; Show posts
// loads the list by date with each post's state; opening one shows each target's hosted picture or video exactly as
// stored, the caption, title and alt text, the things to check and the sources. Approve / Reject send the hash of the
// snapshot on screen; a changed post is refused and the screen says so. Text, never HTML.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-social-posts.js'), 'utf8');
const css = fs.readFileSync(path.join(__dirname, '../../backend/app/static/founder-social-posts.css'), 'utf8');
const tick = async (n = 3) => { for (let i = 0; i < n; i += 1) await new Promise(resolve => setImmediate(resolve)); };
const HASH = 'a'.repeat(64);
const ID = '00000000-0000-4000-8000-0000000000aa';
const media = (kind, key, w, h) => ({kind, format_key: key, url: `https://media.droprate.test/${key}.${kind === 'video' ? 'mp4' : 'jpg'}`,
  sha256: 'b'.repeat(64), byte_count: 2097152, content_type: kind === 'video' ? 'video/mp4' : 'image/jpeg',
  width: w, height: h, duration_ms: kind === 'video' ? 15000 : null});
const post = (extra = {}) => ({
  id: ID, post_date: '2026-12-25', revision: 2, post_type: 'new_in_stock', content_sha256: HASH, state: 'WAITING', decision: null,
  content: {
    post_type: 'new_in_stock', topic: '<b>Charizard ex</b> back in stock',
    channels: [
      {target: 'instagram_feed', title: '', caption: 'Back today.\nTwo copies.', alt_text: 'Charizard ex SAR card front',
       media: media('image', 'instagram_feed_image', 1080, 1350)},
      {target: 'youtube_short', title: 'Charizard is back', caption: 'Short caption', alt_text: 'Video of the card',
       media: media('video', 'youtube_short', 1080, 1920)},
      {target: 'tiktok_draft', title: '', caption: 'TikTok caption', alt_text: 'Video',
       media: {...media('video', 'tiktok_video', 1080, 1920), url: 'http://insecure.test/x.mp4'}},
    ],
    evidence: [
      {id: 'stock', url: 'https://droprate.co.uk/products/charizard', observed_at: '2026-12-25T09:00:00Z',
       excerpt: 'Two copies in stock at £45', rights: 'owned', origin: 'own_data'},
      {id: 'bad', url: 'javascript:alert(1)', observed_at: '2026-12-24T09:00:00Z', excerpt: 'Never a link',
       rights: 'unknown', origin: 'web_research'},
    ],
    review_reasons: ['Check the price is still £45', 'Check the card is the SAR, not the base art'],
  },
  ...extra,
});

(async () => {
  const dom = new JSDOM(`<div id="business-content"><section class="founder-control-groups"><section id="other"></section></section></div>`,
    {url: 'https://example.test/owner#founders', runScripts: 'outside-only'});
  const w = dom.window, d = w.document, calls = [];
  w.eval(`var apiRequest = async (url, options = {}) => window.__api(url, options);`);
  w.__api = async (url, options) => {
    calls.push({url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null});
    const next = w.__answers.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  w.__answers = [];
  w.eval(source);
  assert.equal(d.querySelector('[aria-label="Social posts"]'), null, 'nothing before founder access');
  d.dispatchEvent(new w.CustomEvent('hub:founder-access', {detail: {allowed: true}}));
  const panel = d.querySelector('[aria-label="Social posts"]');
  assert.ok(panel && !panel.hidden);
  assert.equal(d.querySelector('.founder-control-groups').firstElementChild, panel, 'shown first among the founder tools');
  assert.equal(calls.length, 0, 'loads only on request');

  // The list, newest first as the server sends it, with each state in words.
  w.__answers.push({posts: [
    {id: ID, post_date: '2026-12-25', revision: 2, post_type: 'new_in_stock', topic: '<i>Charizard</i>', state: 'WAITING'},
    {id: 'p2', post_date: '2026-12-24', revision: 1, post_type: 'community_question', topic: 'Best set?', state: 'APPROVED'},
    {id: 'p3', post_date: '2026-12-23', revision: 1, post_type: 'release_radar', topic: 'New set', state: 'REJECTED'},
  ]});
  panel.querySelector('button').click(); await tick();
  assert.deepEqual(calls.map(c => c.url), ['/api/v1/social/posts']);
  const items = [...panel.querySelectorAll('.social-post-item')];
  assert.equal(items.length, 3);
  assert.deepEqual(items.map(li => li.querySelector('.social-post-state').textContent), ['Waiting for you', 'Approved', 'Rejected']);
  assert.match(items[0].textContent, /Fri,? 25 Dec 2026/);
  assert.match(items[0].textContent, /New in stock · version 2/);
  assert.equal(items[0].querySelector('i'), null, 'topic is text, never HTML');
  assert.equal(items[0].querySelector('.social-post-topic').textContent, '<i>Charizard</i>');
  assert.equal(panel.querySelector('[role="status"]').textContent, '1 waiting for you.');

  // Opening a post: the things to check first, then every target exactly as hosted, then the sources.
  w.__answers.push({post: post()});
  items[0].querySelector('button').click(); await tick();
  assert.equal(calls.at(-1).url, `/api/v1/social/posts/${ID}`);
  const detail = panel.querySelector('.social-post-detail');
  assert.ok(!detail.hidden && panel.querySelector('.social-post-list').hidden);
  assert.equal(detail.querySelector('.social-post-title').textContent, '<b>Charizard ex</b> back in stock');
  assert.equal(detail.querySelector('b'), null);
  const reasons = detail.querySelector('.social-post-reasons');
  assert.equal(reasons.querySelector('h4').textContent, 'Check before you approve');
  assert.deepEqual([...reasons.querySelectorAll('li')].map(li => li.textContent),
    ['Check the price is still £45', 'Check the card is the SAR, not the base art']);
  const sectionOrder = [...detail.children].map(el => el.className);
  assert.ok(sectionOrder.indexOf('social-post-reasons') < sectionOrder.indexOf('social-post-channel'), 'reasons before the posts');
  const channels = [...detail.querySelectorAll('.social-post-channel')];
  assert.deepEqual(channels.map(c => c.querySelector('.social-post-target').textContent),
    ['Instagram feed picture', 'YouTube Short', 'TikTok draft (you post it in the TikTok app)']);
  const img = channels[0].querySelector('img.social-post-file');
  assert.equal(img.getAttribute('src'), 'https://media.droprate.test/instagram_feed_image.jpg', 'the hosted picture itself');
  assert.equal(channels[0].querySelector('a').getAttribute('href'), 'https://media.droprate.test/instagram_feed_image.jpg');
  assert.equal(channels[0].querySelector('.social-post-file-facts').textContent, '1080 × 1350, 2.0 MB');
  const fields = c => [...c.querySelectorAll('.social-post-field')].map(f => [f.querySelector('h4').textContent, f.querySelector('p').textContent]);
  assert.deepEqual(fields(channels[0]), [['Caption', 'Back today.\nTwo copies.'], ['Alt text', 'Charizard ex SAR card front']]);
  const video = channels[1].querySelector('video.social-post-file');
  assert.equal(video.getAttribute('src'), 'https://media.droprate.test/youtube_short.mp4');
  assert.ok(video.controls && video.hasAttribute('playsinline') && !video.autoplay);
  assert.equal(channels[1].querySelector('.social-post-file-facts').textContent, '1080 × 1920, 2.0 MB, 15.0 s');
  assert.deepEqual(fields(channels[1]), [['Title', 'Charizard is back'], ['Caption', 'Short caption'], ['Alt text', 'Video of the card']]);
  assert.equal(channels[2].querySelector('video'), null, 'a non-https file is never loaded');
  assert.match(channels[2].querySelector('.social-post-warning').textContent, /no https address/);
  img.dispatchEvent(new w.Event('error'));
  assert.match(channels[0].querySelector('.social-post-warning').textContent, /could not be shown here/);
  const evidence = [...detail.querySelectorAll('.social-post-evidence li')];
  assert.equal(evidence[0].querySelector('a').getAttribute('href'), 'https://droprate.co.uk/products/charizard');
  assert.equal(evidence[0].querySelector('a').textContent, 'droprate.co.uk');
  assert.match(evidence[0].textContent, /Our own data · seen 25 Dec 2026, 09:00 · rights ours/);
  assert.match(evidence[0].textContent, /Two copies in stock at £45/);
  assert.equal(evidence[1].querySelector('a'), null, 'javascript: is never a link');
  assert.match(evidence[1].textContent, /Web research/);

  // Approve: the snapshot's hash on screen and the note; then the post is read again.
  detail.querySelector('.social-post-note').value = '  Looks right  ';
  w.__answers.push({decision: {decision: 'APPROVED'}, state: 'APPROVED'});
  w.__answers.push({post: post({state: 'APPROVED', decision: {decision: 'APPROVED', decided_at: '2026-12-25T10:30:00Z', note: 'Looks right'}})});
  detail.querySelector('.social-post-approve').click(); await tick(5);
  const sent = calls.find(c => c.method === 'POST');
  assert.equal(sent.url, `/api/v1/social/posts/${ID}/decision`);
  assert.deepEqual(sent.body, {content_sha256: HASH, decision: 'APPROVED', note: 'Looks right'});
  assert.equal(calls.at(-1).url, `/api/v1/social/posts/${ID}`);
  assert.equal(panel.querySelector('.social-post-approve'), null, 'no actions once decided');
  assert.equal(panel.querySelector('.social-post-decided').textContent, 'Approved on 25 Dec 2026, 10:30.');
  assert.match(panel.querySelector('[role="status"]').textContent, /^Approved\./);

  // A changed post: refused by the server, nothing recorded, the screen says so and offers a reload.
  w.__answers.push({posts: [{id: ID, post_date: '2026-12-25', revision: 3, post_type: 'new_in_stock', topic: 'x', state: 'WAITING'}]});
  panel.querySelector('.social-post-back').click(); await tick();
  w.__answers.push({post: post({content_sha256: 'c'.repeat(64)})});
  panel.querySelector('.social-post-item button').click(); await tick();
  const stale = Object.assign(new Error('This post has changed since it was opened. Reload it before deciding.'),
    {status: 409, detail: {code: 'STALE_HASH', message: 'changed'}});
  w.__answers.push(stale);
  panel.querySelector('.social-post-reject').click(); await tick();
  assert.deepEqual(calls.filter(c => c.method === 'POST').at(-1).body, {content_sha256: 'c'.repeat(64), decision: 'REJECTED', note: ''});
  const alert = panel.querySelector('.social-post-message');
  assert.match(alert.textContent, /changed since you opened it, so nothing was recorded/);
  assert.ok(panel.querySelector('.social-post-approve').disabled && panel.querySelector('.social-post-reject').disabled);
  w.__answers.push({post: post({content_sha256: 'd'.repeat(64)})});
  alert.querySelector('button').click(); await tick();
  assert.equal(calls.at(-1).url, `/api/v1/social/posts/${ID}`);
  assert.ok(!panel.querySelector('.social-post-approve').disabled, 'a fresh copy can be decided');
  // Already decided elsewhere.
  w.__answers.push(Object.assign(new Error('already'), {status: 409, detail: {code: 'ALREADY_DECIDED'}}));
  panel.querySelector('.social-post-approve').click(); await tick();
  assert.equal(calls.filter(c => c.method === 'POST').at(-1).body.content_sha256, 'd'.repeat(64));
  assert.match(panel.querySelector('.social-post-message').textContent, /already decided/);
  // Any other failure: the message, and the buttons work again.
  w.__answers.push({post: post()});
  panel.querySelector('.social-post-message button').click(); await tick();
  w.__answers.push(new Error('Drop Rate is busy right now.'));
  panel.querySelector('.social-post-approve').click(); await tick();
  assert.equal(panel.querySelector('.social-post-message').textContent, 'Could not save: Drop Rate is busy right now.');
  assert.ok(!panel.querySelector('.social-post-approve').disabled);

  // Nothing flagged and no sources: said plainly.
  w.__answers.push({posts: [{id: ID, post_date: '2026-12-25', revision: 1, post_type: 'new_in_stock', topic: 'x', state: 'WAITING'}]});
  panel.querySelector('.social-post-back').click(); await tick();
  w.__answers.push({post: post({revision: 1, content: {...post().content, review_reasons: [], evidence: []}})});
  panel.querySelector('.social-post-item button').click(); await tick();
  assert.equal(panel.querySelector('.social-post-reasons h4').textContent, 'Nothing flagged to check');
  assert.equal(panel.querySelector('.social-post-evidence h4').textContent, 'No sources were given');

  // Signed out: cleared and hidden.
  w.dispatchEvent(new w.Event('hub-session-cleared'));
  assert.equal(panel.hidden, true);
  assert.equal(panel.querySelectorAll('li').length, 0);
  assert.equal(panel.querySelector('.social-post-detail').childElementCount, 0);

  // Content-Security-Policy: classes only, never inline styles or HTML.
  assert.doesNotMatch(source, /\.style\b|innerHTML|insertAdjacentHTML|outerHTML|document\.write/);
  // The list and the open post use display:grid, so [hidden] must win over it (seen in a real browser).
  assert.ok(css.includes('.social-posts[hidden],.social-posts [hidden] {display:none!important}'));
  assert.match(css, /\.social-post-actions \{display:grid;grid-template-columns:1fr 1fr/);
  console.log('founder-social-posts: ok');
})().catch(error => { console.error(error); process.exit(1); });
