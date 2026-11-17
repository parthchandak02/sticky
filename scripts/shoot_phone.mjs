// Screenshot the phone pages at 390x844, 2x. Called by phone_shots.py with a JSON job.
import { existsSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { createRequire } from 'node:module';
import { homedir } from 'node:os';

function loadPlaywright() {
  for (const base of [process.cwd() + '/', join(homedir(), 'projects/cook/')]) {
    try { return createRequire(base)('playwright'); } catch { /* next */ }
  }
  throw new Error('playwright not found: npm i -D playwright');
}
const { chromium } = loadPlaywright();

async function launch() {
  try { return await chromium.launch(); } catch (err) {
    const roots = [process.env.STICKY_CHROMIUM_DIR, '/opt/ms-playwright', '/opt/pw-browsers'].filter(Boolean);
    for (const r of roots) {
      if (!existsSync(r)) continue;
      for (const d of readdirSync(r).filter((n) => n.startsWith('chromium-')).sort().reverse()) {
        for (const sub of ['chrome-linux64/chrome', 'chrome-linux/chrome']) {
          const exe = join(r, d, sub);
          if (existsSync(exe)) return chromium.launch({ executablePath: exe });
        }
      }
    }
    throw err;
  }
}

const job = JSON.parse(process.argv[2]);
const browser = await launch();
const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true });
const page = await ctx.newPage();
const settle = async () => { await page.evaluate(() => document.fonts.ready); await page.waitForTimeout(250); };
const shot = async (name, full = false) => { await settle(); await page.screenshot({ path: join(job.out, name + '.png'), fullPage: full }); console.log(name); };

// Signed out
await page.goto(job.base + '/m/');
await shot('landing');

// Sign in with the QR link, as a phone would
await page.goto(`${job.base}/m/?k=${job.key}`);
await shot('home');

await page.goto(job.base + '/m/photo');
await shot('photo');
await page.setInputFiles('#file', job.photo);
await page.waitForSelector('#ready:not([hidden])');
await page.fill('#caption', 'Rice terraces');
await page.fill('#from', 'Sam');
await page.dispatchEvent('#from', 'input');
await shot('photo-ready');

await page.goto(job.base + '/m/note');
await page.fill('#text', 'Back by 7, I will grab bread on the way');
await page.dispatchEvent('#text', 'input');
await shot('note');

// The books API belongs to the reader; show its library with demo books when it is not running here.
await page.route('**/api/books', (route) => route.fulfill({
  contentType: 'application/json',
  body: JSON.stringify([
    { id: 'b1', title: 'The Wind in the Willows', pages: 214, page: 96 },
    { id: 'b2', title: 'A Room with a View', pages: 188, page: 0 },
  ]),
}));
await page.goto(job.base + '/m/book');
await page.waitForSelector('#lib .row');
await shot('book');
await page.unroute('**/api/books');
await page.goto(job.base + '/m/book');
await page.waitForTimeout(300);
await shot('book-unavailable');

await page.goto(job.base + '/m/countdowns');
await shot('countdowns');
await page.click('.cd [data-edit]');
await shot('countdowns-edit');

await page.goto(job.base + '/m/settings');
await shot('settings', true);
await page.click('#citychange');
await page.fill('#cityform input[name=q]', 'Porto');
await page.route('**/m/api/geocode*', (route) => route.fulfill({
  contentType: 'application/json',
  body: JSON.stringify([
    { name: 'Porto', region: 'Porto, PT', label: 'Porto, Porto', lat: 41.1496, lon: -8.611 },
    { name: 'Porto Alegre', region: 'Rio Grande do Sul, BR', label: 'Porto Alegre', lat: -30.03, lon: -51.23 },
    { name: 'Porto Velho', region: 'Rondonia, BR', label: 'Porto Velho', lat: -8.76, lon: -63.9 },
  ]),
}));
await page.click('#cityform button');
await page.waitForSelector('[data-g]');
await shot('settings-city');

await browser.close();
