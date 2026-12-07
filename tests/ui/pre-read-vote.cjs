// Plan 25 (6 Dec 2026): the live pre-read locks on 2 matching reads only when every one was an
// exact library number (snap_distance 0); a snapped or near read still needs 3 of the last 5.
// The scanner's own preReadTick runs here on a stub scanner; only the server's answers are fixtures.
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8').replace(/\r\n/g, '\n');
let checks = 0;

const constants = ['const PRE_READ_GAP_MS', 'const PRE_READ_EXACT_MIN_CONFIDENCE', 'const PRE_READ_COACH_MS', 'const PRE_READ_TIMEOUT_MS', 'const PRE_READ_MAX_IN_FLIGHT'].map(start => {
  const at = source.indexOf(start);
  return source.slice(at, source.indexOf(';', at) + 1);
}).join('\n');
const start = source.indexOf('    preReadTick(present) {');
const method = source.slice(start, source.indexOf('\n    preReadStrip() {', start));
const make = new Function(`${constants}\nreturn new (class {${method}})();`);
assert.match(constants, /PRE_READ_AGREE_EXACT = 2/); checks += 1;
assert.match(constants, /PRE_READ_COACH_MS = 3000, PRE_READ_HOLD_MS = 6000/); checks += 1;

function scanner(answers) {
  const shown = [];
  const s = Object.assign(make(), {
    preReadOn: true, view: 'camera', stream: {}, video: {videoWidth: 1920}, epoch: 1,
    active: () => true, preReadStrip: () => 'data:image/jpeg;base64,xx',
    preReadShow(number) { this.preReadNumber = number; shown.push(number); },
    preReadReset() {},
    request: async () => answers.shift(),
  });
  return {s, shown};
}

async function run(answers) {
  const {s, shown} = scanner([...answers]);
  for (let i = 0; i < answers.length; i += 1) {
    s.preReadAt = 0;                         // ignore the 400 ms pacing in the test
    s.preReadTick(true);
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));
  }
  return {s, shown};
}

(async () => {
  const exact = {number: 'OP01-080', snap_distance: 0, confidence: 0.95};
  const unsure = {number: 'OP01-080', snap_distance: 0, confidence: 0.70};   // exact number, reader not sure
  const unrated = {number: 'OP01-080', snap_distance: 0};                     // an older reader: no confidence
  const near = {number: 'OP01-080', snap_distance: 1};
  const none = {number: null, cause: 'NOT_VALID_NUMBER'};

  let {s, shown} = await run([exact, exact]);
  assert.deepEqual(shown, ['OP01-080']); checks += 1;
  assert.equal(s.preReadLock.agree, 2); assert.equal(s.preReadLock.exact, true);
  assert.equal(s.preReadLock.frames, 2); assert.equal(s.preReadLock.number, 'OP01-080'); checks += 1;

  ({s, shown} = await run([exact, near]));                 // one snapped read: 2 is not enough
  assert.deepEqual(shown, []); checks += 1;
  ({s, shown} = await run([exact, near, none, exact]));    // 3 agree: locks, marked not exact
  assert.deepEqual(shown, ['OP01-080']); assert.equal(s.preReadLock.exact, false);
  assert.equal(s.preReadLock.agree, 3); assert.equal(s.preReadLock.frames, 4); checks += 1;

  ({s, shown} = await run([exact, none, {number: 'OP01-081', snap_distance: 0, confidence: 0.95}]));   // two different numbers
  assert.deepEqual(shown, []); checks += 1;
  ({s, shown} = await run([{number: 'OP01-080'}, {number: 'OP01-080'}]));             // no distance: not exact
  assert.deepEqual(shown, []); checks += 1;
  ({s, shown} = await run([exact, none, none, none, none, exact]));                   // first read left the window
  assert.deepEqual(shown, []); checks += 1;

  ({s, shown} = await run([exact, unsure]));               // 6 Dec: an unsure read never makes a 2-read lock
  assert.deepEqual(shown, []); checks += 1;
  ({s, shown} = await run([unrated, unrated]));
  assert.deepEqual(shown, []); checks += 1;
  ({s, shown} = await run([exact, unsure, unsure]));       // 3 agree: locks, marked not exact
  assert.deepEqual(shown, ['OP01-080']); assert.equal(s.preReadLock.exact, false); assert.equal(s.preReadLock.agree, 3); checks += 1;

  // The lock goes with the photo's client timing, and only when the guide is green for that number.
  const recognise = source.slice(source.indexOf('    async recognise(photo'), source.indexOf('return new Promise', source.indexOf('    async recognise(photo')));
  assert.match(recognise, /this\.preReadAfterCapture\(item, photo\);/); checks += 1;
  assert.match(source, /if \(lock && !timing\.sent\) timing\.preRead = \{\.\.\.lock\};/);   // only the photo's own lock
  assert.match(source, /if \(t\.preRead\) body\.pre_read = t\.preRead;/); checks += 1;
  console.log(`pre-read vote: ${checks} checks passed`);
})().catch(error => { console.error(error); process.exit(1); });
