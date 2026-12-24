// Runs one walkthrough and saves every shot:  node run_flow.mjs <flow> <outdir> [start-path]
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import { openDemo, ORIGIN } from './rig.mjs';

const { chromium } = createRequire(import.meta.url)('playwright');
const HERE = path.dirname(fileURLToPath(import.meta.url));
const [flowName, outdir = path.join(HERE, 'out'), startPath = '/owner'] = process.argv.slice(2);
if (!flowName) { console.error('usage: node run_flow.mjs <flow> <outdir> [start-path]'); process.exit(3); }
const flow = await import(path.join(HERE, 'flows', `${flowName}.mjs`));
fs.mkdirSync(outdir, { recursive: true });

const browser = await chromium.launch();
const { page, calls, errors } = await openDemo(browser, { deviceScaleFactor: 1 });
await page.goto(ORIGIN + startPath);
await page.waitForTimeout(1200);
let count = 0, failed = null;
// shot(name) saves the demo page; shot(name, otherPage) saves a tab the app opened.
const shot = async (name, target = page) => {
  const file = path.join(outdir, `${flowName}-${String(++count).padStart(2, '0')}-${name}.png`);
  await target.screenshot({ path: file });
  console.log('SHOT', file);
};
try { await flow.run(page, shot); } catch (error) { failed = error; await shot('FAILED'); }
await browser.close();
const missed = calls.filter(call => !call.mocked);
for (const call of missed) console.log('MISS', call.method, call.url);
for (const error of errors) console.log('ERR ', error);
console.log(`${count} shots, ${calls.length} calls, ${missed.length} missed, ${errors.length} errors`);
if (failed) { console.error(String(failed)); process.exit(1); }
if (missed.length || errors.length) process.exit(2);
