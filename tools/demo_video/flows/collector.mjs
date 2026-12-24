// The collector walkthrough: Maya looks at the collection, finds Umbreon ex 161/131, adds it, and sees the new total.
// Real taps and typing at a human pace on a page already opened by openDemo (start path /owner).
const TARGET = 'c:00000000-0000-4000-8000-0000000c0006';

export async function run(page, shot) {
  const wait = ms => page.waitForTimeout(ms);
  const bar = name => page.locator(`[data-drui-bar="${name}"]`).tap();
  // Every picture that is on screen inside `scope` has arrived and is a real picture.
  const pictures = (scope, atLeast = 1) => page.waitForFunction(([selector, least]) => {
    const seen = [...document.querySelectorAll(`${selector} img`)].filter(img => {
      const box = img.getBoundingClientRect();
      return box.width && box.height && box.bottom > 0 && box.top < innerHeight;
    });
    return seen.length >= least && seen.every(img => img.complete && img.naturalWidth > 0);
  }, [scope, atLeast], { timeout: 15000 });
  // A slow, even scroll, like a thumb.
  const scroll = (distance, ms = 900) => page.evaluate(([by, time]) => new Promise(done => {
    const from = scrollY, start = performance.now();
    const step = now => {
      const part = Math.min(1, (now - start) / time), eased = part < .5 ? 2 * part * part : 1 - 2 * (1 - part) ** 2;
      scrollTo({ top: from + by * eased, behavior: 'instant' });
      part < 1 ? requestAnimationFrame(step) : done();
    };
    requestAnimationFrame(step);
  }), [distance, ms]);
  const text = (selector, value) => page.waitForFunction(([target, wanted]) =>
    document.querySelector(target)?.textContent.trim() === wanted, [selector, value], { timeout: 15000 });

  // 1. The collection: totals, then recently added.
  await text('#owner-total-inventory', '7');
  await text('#owner-market-value', '£1,874.00');
  await page.locator('#owner-overview-latest .owner-latest-card').nth(3).waitFor();
  await pictures('#owner-overview-latest');
  await wait(1600);
  await shot('home-7-cards');
  await scroll(300);
  await pictures('#owner-overview-latest', 3);
  await wait(1300);
  await shot('home-recently-added');

  // 2. All seven cards.
  await page.locator('#owner-view-overview .owner-latest-panel [data-owner-jump="inventory"]').tap();
  await page.locator('#owner-inventory-grid .owner-inventory-card').nth(6).waitFor();
  await pictures('#owner-inventory-grid', 2);
  await wait(1300);
  await shot('collection-list');
  await scroll(620, 1300);
  await pictures('#owner-inventory-grid', 2);
  await wait(900);
  await shot('collection-list-more');

  // 3. Search for "umbreon".
  await bar('search');
  const field = page.locator('#owner-view-search input[type="search"]');
  await field.waitFor();
  await wait(900);
  await shot('search-empty');
  await field.tap();
  await wait(350);
  await field.pressSequentially('umbreon', { delay: 130 });
  const tile = page.locator(`#owner-view-search [data-product-key="${TARGET}"]`).first();
  await tile.waitFor();
  await pictures('#owner-view-search', 2);
  await wait(900);
  await shot('search-umbreon');
  // Far enough to show each result's name and price.
  await scroll(235, 800);
  await wait(1300);
  await shot('search-umbreon-prices');

  // 4. Umbreon ex 161/131: picture and market price.
  await tile.tap();
  const sheet = page.locator('.dr-browse-sheet');
  await sheet.locator('.dr-browse-detail-value').waitFor();
  await pictures('.dr-browse-sheet .dr-browse-detail-image');
  await wait(2000);
  await shot('card-umbreon-ex');

  // 5. Say it is Near Mint, then add it.
  await sheet.locator('.dr-browse-copy-details summary').tap();
  await wait(700);
  const condition = sheet.getByLabel('Condition', { exact: true });
  await condition.scrollIntoViewIfNeeded();
  await condition.selectOption({ label: 'Near Mint' });
  await wait(900);
  await shot('card-near-mint');
  await sheet.locator('[data-add="true"]').tap();
  await page.locator('[data-added-action="view"]').waitFor();
  await wait(1700);
  await shot('added');
  await page.getByRole('button', { name: 'Close Added to your collection' }).tap();
  await page.locator('[data-added-action="view"]').waitFor({ state: 'hidden' });
  await wait(400);

  // 6. Eight cards and a higher total.
  await bar('collection');
  await text('#owner-total-inventory', '8');
  await text('#owner-market-value', '£2,694.00');
  await page.evaluate(() => scrollTo({ top: 0, behavior: 'instant' }));
  await pictures('#owner-overview-latest');
  await wait(1900);
  await shot('home-8-cards');
  await page.locator('#owner-view-overview .owner-latest-panel [data-owner-jump="inventory"]').tap();
  await page.locator('#owner-inventory-grid .owner-inventory-card').nth(7).waitFor();
  await page.evaluate(() => scrollTo({ top: 0, behavior: 'instant' }));
  await pictures('#owner-inventory-grid', 2);
  await wait(1900);
  await shot('collection-8-cards');
  // The recorder's last frame is the last repaint, so end on a small movement or the final screen is cut short.
  await scroll(110, 1100);
  await wait(600);
}
