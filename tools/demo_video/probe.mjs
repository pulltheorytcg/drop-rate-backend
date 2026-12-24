// Opens a page with the demo session and reports every /api call and whether a fixture answered it.
import { createRequire } from 'node:module';
const { chromium } = createRequire(import.meta.url)('playwright');
import { openDemo } from './rig.mjs';
const [path = '/owner', shot = 'probe.png', wait = '4000'] = process.argv.slice(2);
const browser = await chromium.launch();
const { page, calls, errors } = await openDemo(browser, { deviceScaleFactor: 1 });
await page.goto('http://127.0.0.1:8765' + path);
await page.waitForTimeout(Number(wait));
await page.screenshot({ path: shot });
for (const c of calls) console.log(c.mocked ? 'OK  ' : 'MISS', c.method, c.url);
for (const e of errors) console.log('ERR ', e);
await browser.close();
