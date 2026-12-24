// Shared demo rig: a phone-sized page, a made-up signed-in session, and /api answered from fixtures/.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const FIXTURES = path.join(HERE, 'fixtures');
export const ORIGIN = 'http://127.0.0.1:8765';
export const DEMO_USER = { id: '00000000-0000-4000-8000-00000000d301', email: 'demo.seller@example.com' };

// fixtures/<METHOD> <path with / as __>.json, e.g. "GET api__v1__owner__overview.json"
function fixtureFor(method, pathname) {
  const name = `${method} ${pathname.replace(/^\//, '').replaceAll('/', '__')}.json`;
  const file = path.join(FIXTURES, name);
  return fs.existsSync(file) ? file : null;
}

async function loadHandlers() {
  const dir = path.join(HERE, 'handlers');
  const found = [];
  for (const name of fs.readdirSync(dir).filter(n => n.endsWith('.mjs')).sort()) {
    const mod = await import(path.join(dir, name));
    // Each handler file exports create(): a fresh set of handlers with its own in-memory state.
    found.push(...(mod.create ? mod.create() : []));
  }
  return found;
}

export async function openDemo(browser, { deviceScaleFactor = 3, handlers = [], context: extra = {} } = {}) {
  handlers = [...handlers, ...(await loadHandlers())];
  const context = await browser.newContext({
    viewport: { width: 360, height: 640 }, deviceScaleFactor, isMobile: true, hasTouch: true,
    locale: 'en-GB', timezoneId: 'Europe/London', serviceWorkers: 'block', ...extra,
  });
  const calls = [], errors = [];
  const session = {
    access_token: 'demo-access-token', refresh_token: 'demo-refresh-token', token_type: 'bearer',
    expires_in: 86400 * 365, expires_at: Math.floor(Date.now() / 1000) + 86400 * 365, user: DEMO_USER,
  };
  await context.addInitScript(value => {
    localStorage.setItem('drop_rate_hub_session_device', JSON.stringify({ saved_at: Date.now(), session: value }));
  }, session);
  // Nothing leaves this machine except card pictures listed in fixtures (added later by allow-list).
  await context.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== ORIGIN) {
      // A handler may stand in for an outside file with a local one ({raw, contentType}); nothing is fetched.
      for (const handler of handlers) {
        const answer = await handler(request, url);
        if (answer?.raw) {
          calls.push({ method: request.method(), url: request.url(), mocked: true });
          return route.fulfill({ status: 200, contentType: answer.contentType, body: answer.raw });
        }
      }
      calls.push({ method: request.method(), url: request.url(), mocked: false });
      return route.abort();
    }
    if (!url.pathname.startsWith('/api/')) return route.continue();
    for (const handler of handlers) {
      const answer = await handler(request, url);
      if (answer !== undefined) {
        calls.push({ method: request.method(), url: url.pathname + url.search, mocked: true });
        // A file (picture, label): {raw: Buffer, contentType}. Anything else is JSON.
        if (answer.raw) return route.fulfill({ status: answer.status || 200, contentType: answer.contentType, body: answer.raw });
        return route.fulfill({ status: answer.status || 200, contentType: 'application/json', body: JSON.stringify(answer.body ?? answer) });
      }
    }
    const file = fixtureFor(request.method(), url.pathname);
    calls.push({ method: request.method(), url: url.pathname + url.search, mocked: Boolean(file) });
    if (file) return route.fulfill({ status: 200, contentType: 'application/json', body: fs.readFileSync(file, 'utf8') });
    return route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Not found' }) });
  });
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(String(error).slice(0, 300)));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text().slice(0, 300)); });
  return { context, page, calls, errors };
}
