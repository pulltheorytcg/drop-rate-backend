// PSA look-up on a scanned slab (static/psa-scan-check.js, 11 Dec 2026): the fields shown with PSA's page link,
// the "unavailable today" and "no such certificate" messages, and a hidden block (tile as before) when switched
// off or not a PSA slab. Text only, never HTML.
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../../backend/app/static/psa-scan-check.js'), 'utf8');
const tick = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise(resolve => setTimeout(resolve, 2)); };
const refusal = (status, message, detail) => Object.assign(new Error(message), {status, detail});

(async () => {
  const dom = new JSDOM('<body></body>', {url: 'https://example.test/owner', runScripts: 'outside-only'});
  const w = dom.window;
  w.eval(source);
  const render = (answer, calls = []) => {
    const box = w.DropRatePsaScanCheck.render({runId: 'run-1', request: async (url, options) => {
      calls.push([url, JSON.parse(options.body)]);
      if (answer instanceof Error) throw answer;
      return answer;
    }});
    w.document.body.append(box);
    return box;
  };

  // OK: the fields, a note and PSA's own page; one call with our run id only.
  {
    const calls = [];
    const box = render({status: 'OK', cert_page_url: 'https://www.psacard.com/cert/12345678',
      fields: [{label: 'Grade', value: 'GEM MT 10'}, {label: 'Card', value: '<b>Pikachu</b>'}]}, calls);
    assert.equal(box.hidden, true, 'hidden until the answer arrives');
    await tick();
    assert.equal(box.hidden, false);
    assert.deepEqual(calls, [['/api/v1/grader-check/psa/scan', {run_id: 'run-1'}]]);
    assert.deepEqual([...box.querySelectorAll('dt')].map(n => n.textContent), ['Grade', 'Card']);
    assert.equal(box.querySelector('b'), null, 'text only');
    assert.match(box.textContent, /<b>Pikachu<\/b>/);
    assert.match(box.textContent, /Check these against your slab\./);
    const link = box.querySelector('a');
    assert.equal(link.href, 'https://www.psacard.com/cert/12345678');
    assert.equal(link.rel, 'noopener noreferrer');
  }

  // A link anywhere but PSA's certificate page is never shown.
  {
    const box = render({status: 'OK', cert_page_url: 'https://evil.example/cert/1', fields: []});
    await tick();
    assert.equal(box.querySelector('a'), null);
  }

  // The day's cap, no such certificate, PSA down: said plainly.
  for (const [status, message] of [[429, 'PSA check unavailable today, try tomorrow.'],
                                   [404, 'PSA has no certificate with that number.'],
                                   [503, 'PSA could not be reached. Try again later.']]) {
    const box = render(refusal(status, message));
    await tick();
    assert.equal(box.hidden, false); assert.equal(box.textContent, message);
  }

  // Switched off or not set up (a refusal with a detail), not a PSA slab, or any other failure: hidden.
  for (const answer of [refusal(404, 'PSA check is not switched on', 'PSA check is not switched on'),
                        refusal(503, 'PSA check is not set up', 'PSA check is not set up'),
                        {status: 'NOT_A_PSA_SLAB'}, new Error('network')]) {
    const box = render(answer);
    await tick();
    assert.equal(box.hidden, true);
    assert.equal(box.textContent, '');
  }

  // No run or no request: nothing is asked.
  assert.equal(w.DropRatePsaScanCheck.render({runId: null, request: async () => { throw new Error('no'); }}).hidden, true);
  console.log('psa scan check: ok');
})().catch(error => { console.error(error); process.exit(1); });
