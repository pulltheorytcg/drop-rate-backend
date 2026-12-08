/* 8 Dec 2026 (live founder check): with the early sheet on, every founder scan in the owner hub failed with
   "No match found". The hub's apiRequest (owner-portal.js) read the event-stream answer as JSON: #1517 had taught
   only app.js to hand a stream to the scanner's reader. This runs the REAL hub scripts (owner.html's own, in order,
   with scanner-flow.js and owner-recognition.js) in jsdom; only the network is a stand-in. */
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {TextDecoder, TextEncoder} = require('node:util');
const base = path.join(__dirname, '../../backend/app/static');
let checks = 0;

const RUN = {run: {id: 'run-1', decision: 'EXACT_CANDIDATE'}, candidates: [{id: 'c1', rank: 1, candidate_snapshot: {name: 'Pikachu', card_number: '58/102'}}]};
const sse = (name, data) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;

function hub() {
  const html = fs.readFileSync(path.join(base, 'owner.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
  const dom = new JSDOM(html, {url: 'https://example.test/owner', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window, ctx = dom.getInternalVMContext();
  w.TextDecoder = TextDecoder; w.TextEncoder = TextEncoder; w.scrollTo = () => {};
  const run = code => vm.runInContext(code, ctx);
  const calls = [];
  w.fetch = async (url, options = {}) => {
    calls.push({url: String(url), headers: options.headers || {}});
    if (String(url) === '/api/v1/recognition/resolve' && (options.headers || {}).Accept === 'text/event-stream') {
      const chunks = [':' + ' '.repeat(40) + '\n\n', sse('free', {card: {name: 'Pikachu', number: '58/102'}, printings: []}), sse('result', RUN)];
      let i = 0;
      const encoder = new TextEncoder();
      return {ok: true, status: 200, headers: {get: name => (name.toLowerCase() === 'content-type' ? 'text/event-stream' : null)},
        body: {getReader: () => ({read: async () => (i < chunks.length ? {done: false, value: encoder.encode(chunks[i++])} : {done: true}),
          cancel() {}})},
        json: async () => { throw new Error('an event stream is not JSON'); }};
    }
    return {ok: true, status: 200, headers: {get: name => (name.toLowerCase() === 'content-type' ? 'application/json' : null)},
      json: async () => JSON.parse(JSON.stringify(RUN))};
  };
  const scripts = [...fs.readFileSync(path.join(base, 'owner.html'), 'utf8').matchAll(/<script src="\/assets\/([^"?]+)/g)].map(m => m[1]);
  for (const name of scripts.slice(0, scripts.indexOf('owner-portal.js') + 1)) {
    let text = fs.readFileSync(path.join(base, name), 'utf8');
    if (name === 'owner-portal.js') text = text.replace(/\ninitialise\(\);\s*$/, '\n').replaceAll('window.location.replace(', 'window.testNavigate(');
    run(text);
  }
  run(fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8'));
  run(fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8'));
  run(`saveSession({access_token:'access-a',refresh_token:'refresh-a',user:{id:'a',email:'a@example.test'}});`);
  return {w, run, calls, close: () => w.close()};
}

(async () => {
  // The hub's real apiRequest hands the stream to the scanner's real reader: "free" first, then the answer.
  {
    const f = hub();
    f.run('window.__events = [];');
    const result = await f.run(`apiRequest('/api/v1/recognition/resolve', {method: 'POST', body: '{}',
      headers: {Accept: 'text/event-stream'}, readStream: window.DropRateScanner.readEventStream,
      onEvent: event => window.__events.push(event.type)}, false)`);
    assert.equal(result.run.id, 'run-1', 'the scan gets its run (live: it got none and said "No match found")');
    assert.equal(result.candidates[0].candidate_snapshot.name, 'Pikachu');
    assert.deepEqual([...f.run('window.__events')], ['free'], 'the early card was handed over first');
    f.close(); checks++;
  }
  // A page says whether it can read a stream; the owner hub's scanner asks for one only then.
  {
    const f = hub();
    assert.equal(f.run('apiRequest.supportsStreams'), true);
    const plain = await f.run(`apiRequest('/api/v1/recognition/resolve', {method: 'POST', body: '{}'}, false)`);
    assert.equal(plain.run.id, 'run-1', 'a plain request is unchanged');
    f.close(); checks++;
  }
  {
    const source = fs.readFileSync(path.join(base, 'owner-recognition.js'), 'utf8');
    assert.match(source, /streams: typeof apiRequest === "function" && apiRequest\.supportsStreams === true/);
    assert.match(fs.readFileSync(path.join(base, 'app.js'), 'utf8'), /apiRequest\.supportsStreams = true/);
    checks++;
  }
  console.log(`Hub scan stream: ${checks} real-apiRequest stream, plain-request and opt-in checks passed.`);
})().catch(error => { console.error(error); process.exit(1); });
