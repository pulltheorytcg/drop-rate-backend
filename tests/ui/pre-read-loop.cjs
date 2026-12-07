// Phone test 6 Dec 2026 (iPhone, Safari): 4 pre-read frames for 33 scans. The scanner's own
// preReadTick / preReadAfterCapture / preReadReset run here on a stub scanner with a fake clock,
// through several scans in a row: frames keep going out every ~400 ms while the camera is live,
// whatever the card detector says, slow replies are dropped, a 422 shrinks the strip instead of
// switching the pre-read off, and each capture starts the next card clean.
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8').replace(/\r\n/g, '\n');
let checks = 0;

const constants = ['const PRE_READ_GAP_MS', 'const PRE_READ_EXACT_MIN_CONFIDENCE', 'const PRE_READ_COACH_MS', 'const PRE_READ_TIMEOUT_MS', 'const PRE_READ_MAX_IN_FLIGHT']
  .map(start => { const at = source.indexOf(start); assert.ok(at >= 0, start); return source.slice(at, source.indexOf(';', at) + 1); }).join('\n');
const slice = (start, end) => { const at = source.indexOf(start); return source.slice(at, source.indexOf(end, at)); };
const methods = slice('    preReadTick(present) {', '\n    preReadStrip() {') + '\n'
  + slice('    preReadReset() {', '\n    tick() {');
const make = new Function(`${constants}\nreturn new (class {${methods}})();`);

let clock = 0;
const realNow = Date.now;
Date.now = () => clock;
const flush = async () => { for (let i = 0; i < 4; i++) await new Promise(resolve => setImmediate(resolve)); };

function scanner(reply) {
  const pending = [];
  const s = Object.assign(make(), {
    preReadOn: true, view: 'camera', stream: {}, video: {videoWidth: 1920}, epoch: 1, strips: [],
    active: () => true, find: () => ({classList: {add() {}, remove() {}}, hidden: true, textContent: ''}),
    preReadStrip() { this.strips.push(this.preReadSmall ? 'small' : 'full'); return 'data:image/jpeg;base64,xx'; },
    preReadShow(number) { this.preReadNumber = number; },
    request(url, options) {
      return new Promise((resolve, reject) => {
        const call = {options, resolve, reject};
        options.signal?.addEventListener('abort', () => { const e = new Error('aborted'); e.name = 'AbortError'; reject(e); });
        pending.push(call);
        reply(call);
      });
    },
  });
  return {s, pending};
}

async function run(s, ticks, present = () => true) {
  for (let i = 0; i < ticks; i++) { clock += 420; s.preReadTick(present(i)); await flush(); }
}

(async () => {
  assert.match(constants, /PRE_READ_TIMEOUT_MS = 2500, PRE_READ_ABSENT_TICKS = 3, PRE_READ_SMALL_WIDTH = 800/); checks += 1;

  // Three scans in a row, the detector flickering: every tick past the gap sends a frame.
  {
    const answer = n => ({number: n, snap_distance: 0, confidence: 0.95});
    let card = 'OP01-001';
    const {s} = scanner(call => setImmediate(() => call.resolve(answer(card))));
    const sent = [];
    for (const number of ['OP01-001', 'OP01-002', 'OP01-003']) {
      card = number;
      await run(s, 6, i => i % 2 === 0);                      // present only every other check
      assert.equal(s.preReadNumber, number, `scan ${number}: locked although the detector flickered`);
      const item = {timing: {}};
      s.preReadAfterCapture(item);                              // the photo is taken, number already locked
      const stats = item.timing.preReadStats;
      assert.equal(item.timing.preRead.number, number, 'the lock goes with its own photo');
      sent.push(stats.sent);
      assert.equal(stats.on, true); assert.ok(stats.answered >= 2);
      assert.equal(s.preReadNumber, null, 'the next card starts clean');
    }
    assert.ok(sent.every(count => count >= 5), `a frame about every 420 ms on every scan (${sent})`);
    checks += 1;
  }

  // A reply slower than 2.5 s is dropped and the loop carries on.
  {
    let first = true;
    const {s} = scanner(call => { if (first) { first = false; return; } setImmediate(() => call.resolve({number: null})); });
    await run(s, 10);
    const item = {timing: {}};
    s.preReadAfterCapture(item); s.preReadFinish();
    const stats = item.timing.preReadStats;
    assert.equal(stats.timeouts, 1); assert.ok(stats.sent >= 3, `kept sending after the slow reply (${stats.sent})`);
    checks += 1;
  }

  // A 422 (strip too large) is not a refusal: the pre-read stays on with smaller strips.
  {
    let calls = 0;
    const {s} = scanner(call => setImmediate(() => {
      calls += 1;
      if (calls === 1) { const e = new Error('The number strip could not be read'); e.status = 422; call.reject(e); }
      else call.resolve({number: null});
    }));
    await run(s, 4);
    assert.equal(s.preReadOn, true); assert.ok(s.strips.includes('small'));
    const item = {timing: {}};
    s.preReadAfterCapture(item); s.preReadFinish();
    assert.equal(item.timing.preReadStats.refused, 1);
    checks += 1;
  }

  // A 403 still stops it for the session.
  {
    const {s} = scanner(call => setImmediate(() => { const e = new Error('no'); e.status = 403; call.reject(e); }));
    await run(s, 3);
    assert.equal(s.preReadOn, false);
    checks += 1;
  }

  // A reply for the card before the capture never votes for the next card.
  {
    const {s, pending} = scanner(() => {});
    await run(s, 1);                                            // frame for card A, still waiting
    s.preReadAfterCapture({timing: {}}); s.preReadFinish();     // card A photographed, its grace over
    pending[0].resolve({number: 'OP01-001', snap_distance: 0, confidence: 0.99}); await flush();
    assert.deepEqual(s.preReadVotes, [], 'the late reply is not counted for card B');
    checks += 1;
  }

  // Video review 6 Dec (evening): the shutter pressed after 2-3 s, before any lock. The card keeps
  // being read for 2 s, and a lock reached then goes with that photo; two strips are read at once.
  {
    const answer = {number: 'OP01-077', snap_distance: 0, confidence: 0.95};
    const {s, pending} = scanner(() => {});
    await run(s, 2);
    assert.equal(pending.length, 2, 'a second strip goes out while the first is still being read');
    const item = {timing: {}};
    s.preReadAfterCapture(item);                                // shutter pressed: no lock yet
    assert.equal(item.timing.preRead, undefined);
    pending[0].resolve(answer); pending[1].resolve(answer); await flush();
    assert.equal(item.timing.preRead.number, 'OP01-077', 'the lock reached just after the shutter goes with that photo');
    assert.ok(item.timing.preReadStats.answered >= 2);
    assert.equal(s.preReadNumber, null, 'and the next card starts clean');
    checks += 1;
  }
  // No lock within the grace: the photo still gets its counts, never a lock.
  {
    const {s} = scanner(call => setImmediate(() => call.resolve({number: null, cause: 'UNREADABLE'})));
    await run(s, 3);
    const item = {timing: {}};
    s.preReadAfterCapture(item);
    await run(s, 6);                                            // more than 2 s pass
    assert.equal(item.timing.preRead, undefined); assert.ok(item.timing.preReadStats.sent >= 3);
    assert.equal(item.timing.preReadStats.on, true);
    checks += 1;
  }

  // Overnight 6-7 Dec, step 4: the counts say why no lock formed (22:06: frames answered, 1 lock in 37).
  {
    const replies = [{number: null, cause: 'NOT_VALID_NUMBER'}, {number: 'OP08-118', snap_distance: 0, confidence: 0.7},
      {number: 'OP08-183', snap_distance: 1, confidence: 0.95}, {number: null, cause: 'NO_STRIP_TEXT'},
      {number: 'OP08-118', snap_distance: 0, confidence: 0.95}, {number: null, cause: 'NOT_VALID_NUMBER'}];
    let k = 0;
    const {s} = scanner(call => { const answer = replies[k++ % replies.length]; clock += 300; setImmediate(() => call.resolve(answer)); });
    await run(s, 6);
    const item = {timing: {}};
    s.preReadAfterCapture(item); s.preReadFinish();
    const stats = item.timing.preReadStats;
    assert.equal(stats.numbered, 3, "answers with a valid number");
    assert.equal(stats.exact, 1, 'only one was exact and confident');
    assert.equal(stats.best_agree, 2, 'OP08-118 was read twice');
    assert.deepEqual(stats.causes, {NOT_VALID_NUMBER: 2, NO_STRIP_TEXT: 1});
    assert.deepEqual(stats.numbers, ['OP08-118', 'OP08-183']);
    assert.ok(stats.reply_ms_p50 >= 300 && stats.first_number_ms >= 0 && !('reply_ms' in stats), JSON.stringify(stats));
    assert.equal(item.timing.preRead, undefined, 'no lock: 2 reads agreed but one was not exact');
    checks += 1;
  }
  // Overnight 7 Dec (section D): captured before a lock, the photo's own number band joins the vote.
  {
    const answer = {number: 'OP08-118', snap_distance: 0, confidence: 0.97};
    const {s} = scanner(call => setImmediate(() => call.resolve(answer)));
    s.preReadPhotoStrip = async photo => (photo === 'photo-1' ? 'data:image/jpeg;base64,band' : null);
    await run(s, 1);                                            // one live frame read the number
    assert.equal(s.preReadNumber ?? null, null, 'one read is not a lock');
    const item = {timing: {}};
    s.preReadAfterCapture(item, 'photo-1'); await flush(); await flush();
    assert.equal(item.timing.preRead?.number, 'OP08-118', 'the photo read made the lock, and it goes with that photo');
    assert.equal(item.timing.preReadStats.from_capture, 1);
    const other = {timing: {}};
    s.preReadAfterCapture(other); await flush();                 // no photo given: as before
    assert.equal(other.timing.preReadStats?.from_capture, undefined);
    checks += 1;
  }
  Date.now = realNow;
  console.log(`pre-read loop: ${checks} multi-scan, flicker, timeout, 422, refusal, late-reply and why-no-lock checks passed`);
})().catch(error => { Date.now = realNow; console.error(error); process.exit(1); });
