/* 8 Dec 2026 (live founder check): with the early sheet on, every founder scan in the owner hub failed with
   "No match found": the hub's request function read the event-stream answer as JSON (#1517 had taught only app.js).
   Now ONE shared reader (hub-session.js streamedAnswer) is used by every page that hosts the scanner. This runs the
   REAL request function of EACH such page (the owner hub: owner.html's scripts; the dashboard /app and /founders:
   index.html's), never a faked request(), against: a streamed answer, a plain JSON answer, and a stream the page has
   no reader for (a clear STREAM_UNREADABLE error, never silently parsed as JSON). Only the network is a stand-in. */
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

function network(w) {
  const calls = [];
  w.fetch = async (url, options = {}) => {
    calls.push({url: String(url), headers: options.headers || {}});
    if (String(url) === '/api/v1/recognition/resolve' && (options.headers || {}).Accept === 'text/event-stream') {
      const chunks = [':' + ' '.repeat(40) + '\n\n', sse('free', {card: {name: 'Pikachu', number: '58/102'}, printings: []}), sse('result', RUN)];
      let i = 0;
      const encoder = new TextEncoder();
      return {ok: true, status: 200, headers: {get: name => (name.toLowerCase() === 'content-type' ? 'text/event-stream' : null)},
        body: {getReader: () => ({read: async () => (i < chunks.length ? {done: false, value: encoder.encode(chunks[i++])} : {done: true}),
          cancel() {}}), cancel() {}},
        json: async () => { throw new Error('an event stream is not JSON'); },
        text: async () => chunks.join('')};
    }
    return {ok: true, status: 200, headers: {get: name => (name.toLowerCase() === 'content-type' ? 'application/json' : null)},
      json: async () => JSON.parse(JSON.stringify(RUN)), text: async () => JSON.stringify(RUN)};
  };
  return calls;
}

// The owner hub (/owner): owner.html's own scripts, in order, up to the hub script; then the scanner.
function ownerHub() {
  const html = fs.readFileSync(path.join(base, 'owner.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
  const dom = new JSDOM(html, {url: 'https://example.test/owner', runScripts: 'outside-only', pretendToBeVisual: true});
  const w = dom.window, ctx = dom.getInternalVMContext();
  w.TextDecoder = TextDecoder; w.TextEncoder = TextEncoder; w.scrollTo = () => {};
  const run = code => vm.runInContext(code, ctx);
  const calls = network(w);
  const scripts = [...fs.readFileSync(path.join(base, 'owner.html'), 'utf8').matchAll(/<script src="\/assets\/([^"?]+)/g)].map(m => m[1]);
  for (const name of scripts.slice(0, scripts.indexOf('owner-portal.js') + 1)) {
    let text = fs.readFileSync(path.join(base, name), 'utf8');
    if (name === 'owner-portal.js') text = text.replace(/\ninitialise\(\);\s*$/, '\n').replaceAll('window.location.replace(', 'window.testNavigate(');
    run(text);
  }
  run(fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8'));
  run(fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8'));
  run(`saveSession({access_token:'access-a',refresh_token:'refresh-a',user:{id:'a',email:'a@example.test'}});`);
  return {name: 'owner hub (owner-portal.js)', w, run, calls, close: () => w.close()};
}

// The dashboard (/app, /founders): index.html with hub-session.js and app.js, then the scanner.
function dashboard() {
  const dom = new JSDOM(fs.readFileSync(path.join(base, 'index.html'), 'utf8'), {url: 'https://example.test/', runScripts: 'outside-only'});
  const w = dom.window, ctx = dom.getInternalVMContext();
  w.TextDecoder = TextDecoder; w.TextEncoder = TextEncoder; w.scrollTo = () => {};
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  const run = code => vm.runInContext(code, ctx);
  const calls = network(w);
  run(fs.readFileSync(path.join(base, 'hub-session.js'), 'utf8'));
  run(fs.readFileSync(path.join(base, 'app.js'), 'utf8').replace(/\ninitialise\(\);\s*$/, '\n'));
  run(`state.config = {supabase_url:'https://example.test', supabase_anon_key:'test'}; state.session = {access_token:'test'};`);
  run(fs.readFileSync(path.join(base, 'reference-value-display.js'), 'utf8'));
  run(fs.readFileSync(path.join(base, 'scanner-flow.js'), 'utf8'));
  return {name: 'dashboard (app.js)', w, run, calls, close: () => w.close()};
}

(async () => {
  for (const make of [ownerHub, dashboard]) {
    // A streamed answer: the page's real apiRequest hands it to the scanner's real reader.
    {
      const f = make();
      f.run('window.__events = [];');
      const result = await f.run(`apiRequest('/api/v1/recognition/resolve', {method: 'POST', body: '{}',
        headers: {Accept: 'text/event-stream'}, readStream: window.DropRateScanner.readEventStream,
        onEvent: event => window.__events.push(event.type)}, false)`);
      assert.equal(result.run.id, 'run-1', `${f.name}: the streamed scan gets its run`);
      assert.deepEqual([...f.run('window.__events')], ['free'], `${f.name}: the early card first`);
      f.close(); checks++;
    }
    // A plain JSON answer: unchanged.
    {
      const f = make();
      const plain = await f.run(`apiRequest('/api/v1/recognition/resolve', {method: 'POST', body: '{}'}, false)`);
      assert.equal(plain.run.id, 'run-1', `${f.name}: a plain request is unchanged`);
      assert.equal(f.run('apiRequest.supportsStreams'), true, `${f.name}: says it can read a stream`);
      f.close(); checks++;
    }
    // A stream with no reader: a clear error, never JSON-parsed into an empty answer.
    {
      const f = make();
      await assert.rejects(f.run(`apiRequest('/api/v1/recognition/resolve', {method: 'POST', body: '{}',
        headers: {Accept: 'text/event-stream'}}, false)`), error => error.code === 'STREAM_UNREADABLE', `${f.name}: unreadable stream`);
      f.close(); checks++;
    }
  }
  // Every page that hosts the scanner uses the one shared reader, and no request function reads a stream itself.
  {
    for (const page of ['app.js', 'owner-portal.js']) {
      const source = fs.readFileSync(path.join(base, page), 'utf8');
      assert.match(source, /window\.PullTheoryHubSession\.streamedAnswer\(response, options\)/, page);
      assert.doesNotMatch(source, /options\.readStream\(response/, `${page} keeps no copy of its own`);
    }
    const scannerHosts = fs.readdirSync(base).filter(n => n.endsWith('.js')
      && /new window\.DropRateScanner\.Scanner\(/.test(fs.readFileSync(path.join(base, n), 'utf8')));
    assert.deepEqual(scannerHosts.sort(), ['owner-recognition.js', 'recognition-scanner.js']);
    for (const host of scannerHosts) {
      const source = fs.readFileSync(path.join(base, host), 'utf8');
      assert.ok(!/streams: true/.test(source), `${host}: never asks for a stream without the page saying it can read one`);
    }
    checks++;
  }
  console.log(`Hub scan stream: ${checks} real-request-function checks passed on every scanner page (owner hub, dashboard).`);
})().catch(error => { console.error(error); process.exit(1); });
