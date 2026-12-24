// Records one walkthrough as a 1080x1920 MP4:  node record.mjs <flow> [start-path]
// The page is laid out 360 px wide on a 1080x1920 screen (3x), so the footage is sharp.
import path from 'node:path';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import { openDemo, ORIGIN } from './rig.mjs';
import { startCapture } from './capture.mjs';

const { chromium } = createRequire(import.meta.url)('playwright');
const HERE = path.dirname(fileURLToPath(import.meta.url));
const [flowName, startPath = '/owner'] = process.argv.slice(2);
if (!flowName) { console.error('usage: node record.mjs <flow> [start-path]'); process.exit(3); }
const flow = await import(path.join(HERE, 'flows', `${flowName}.mjs`));
const out = path.join(HERE, 'out');
fs.mkdirSync(out, { recursive: true });

const browser = await chromium.launch();
const { context, page, calls, errors } = await openDemo(browser, {
  deviceScaleFactor: 1, context: { viewport: { width: 1080, height: 1920 } },
});
// Phone layout width for every page of the demo origin (served HTML only; app files untouched).
await context.route(url => url.origin === ORIGIN && !url.pathname.startsWith('/assets/') && !url.pathname.startsWith('/api/') && !url.pathname.startsWith('/demo-media/'), async route => {
  const response = await route.fetch();
  const type = response.headers()['content-type'] || '';
  if (!type.includes('text/html')) return route.fulfill({ response });
  const html = (await response.text()).replace(/<meta name="viewport"[^>]*>/, '<meta name="viewport" content="width=360">');
  return route.fulfill({ response, body: html });
});
// A soft dot where the finger touches, so a viewer can follow the taps.
await context.addInitScript(() => {
  const show = (x, y) => {
    const dot = document.createElement('div');
    dot.style.cssText = `position:fixed;left:${x - 18}px;top:${y - 18}px;width:36px;height:36px;border-radius:50%;`
      + 'background:rgba(20,40,80,.22);border:1.5px solid rgba(20,40,80,.35);pointer-events:none;z-index:2147483647;'
      + 'transition:transform .35s ease-out,opacity .35s ease-out;';
    document.documentElement.appendChild(dot);
    requestAnimationFrame(() => { dot.style.transform = 'scale(1.5)'; dot.style.opacity = '0'; });
    setTimeout(() => dot.remove(), 400);
  };
  addEventListener('pointerdown', event => show(event.clientX, event.clientY), true);
});

await page.goto(ORIGIN + startPath);
await page.waitForTimeout(1200);
const capture = await startCapture(page, path.join(out, `${flowName}-frames`));
context.on('page', other => { if (other !== page) capture.follow(other); });
let failed = null;
try { await flow.run(page, async () => {}); } catch (error) { failed = error; }
const result = await capture.stop(path.join(out, `${flowName}.mp4`));
fs.rmSync(path.join(out, `${flowName}-frames`), { recursive: true, force: true });
await context.close(); await browser.close();
const missed = calls.filter(call => !call.mocked);
console.log(JSON.stringify({ video: `out/${flowName}.mp4`, ...result, missed: missed.map(c => `${c.method} ${c.url}`), errors }, null, 1));
if (failed) { console.error(String(failed)); process.exit(1); }
if (missed.length) process.exit(2);
