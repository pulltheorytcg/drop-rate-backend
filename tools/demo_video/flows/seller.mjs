// Maya puts a card on sale, posts a sold card and checks the money. Real taps on the real screens.
const pause = (page, ms) => page.waitForTimeout(ms);

// Brings something into the middle of the screen the way a thumb would, then waits for it to settle.
async function show(page, target, { block = 'center', rest = 500 } = {}) {
  await target.waitFor({ state: 'visible', timeout: 15000 });
  await target.evaluate((node, where) => node.scrollIntoView({ behavior: 'smooth', block: where }), block);
  await pause(page, 700 + rest);
}
async function tap(page, target, options) {
  await show(page, target, options);
  await target.tap();
}

export async function run(page, shot) {
  // 1. The Sell area, For sale tab.
  await tap(page, page.locator('[data-drui-bar="sell"]'));
  await page.locator('.owner-dispatch-item').first().waitFor({ timeout: 15000 });
  await pause(page, 900);
  await tap(page, page.locator('[data-drui-sell-tab="selling"]'), { rest: 200 });
  await pause(page, 1200);
  await shot('for-sale');

  // 2. Choose the Charizard from the collection.
  // "Open collection" rather than "Choose an item to sell": that button adds a dark panel whose heading cannot be read.
  await tap(page, page.locator('[data-owner-jump="inventory"]:visible', { hasText: 'Open collection' }).first(), { rest: 300 });
  const tile = page.locator('#owner-inventory-grid .owner-inventory-card').filter({ hasText: 'Charizard ex' });
  await tile.waitFor({ timeout: 15000 });
  await pause(page, 1200);
  await shot('choose-a-card');
  await show(page, tile, { rest: 900 });
  await shot('charizard');
  await tile.locator('.owner-card-open-overlay').tap();
  const itemPage = page.locator('dialog.owner-item-dialog[open]');
  const sellButton = itemPage.locator('.owner-item-sell-open');
  await sellButton.waitFor({ timeout: 15000 });
  await pause(page, 1500);
  await shot('card-page');
  await show(page, sellButton, { rest: 600 });
  await shot('card-page-sell');
  await sellButton.tap();

  // 3. Set the price and list it.
  const sheet = page.locator('dialog.owner-sell-sheet[open]');
  const price = sheet.locator('[data-sell-price]');
  await price.waitFor({ timeout: 15000 });
  await pause(page, 1300);
  await price.tap();
  await price.fill('');
  await pause(page, 300);
  await price.pressSequentially('145.00', { delay: 170 });
  await pause(page, 900);
  await shot('price');
  await tap(page, sheet.locator('.owner-sell-sheet-actions button.is-primary'), { block: 'nearest', rest: 100 });
  await sheet.getByText(/On sale at £145\.00/).first().waitFor({ timeout: 15000 });
  await pause(page, 1800);
  await shot('on-sale');
  await sheet.locator('.owner-sell-sheet-close').tap();
  await sheet.waitFor({ state: 'hidden' });
  await pause(page, 1200);
  await shot('card-page-on-sale');
  await itemPage.getByRole('button', { name: 'Close item details' }).tap();
  await itemPage.waitFor({ state: 'hidden' });
  await show(page, tile, { rest: 1300 });
  await shot('collection-on-sale');

  // 4. The paid order: get its label.
  await tap(page, page.locator('[data-drui-bar="sell"]'));
  const order = page.locator('.owner-dispatch-item').filter({ hasText: 'Pikachu VMAX' });
  await order.waitFor({ timeout: 15000 });
  await pause(page, 1600);
  await shot('order-to-post');
  const label = order.locator('.owner-label-button');
  await label.tap();
  await pause(page, 1000);
  await shot('getting-label');
  const print = order.locator('.owner-label-button', { hasText: 'Print label' });
  await print.waitFor({ timeout: 15000 });
  await pause(page, 1900);
  await shot('print-label');

  // 5. Print it. The app opens the label in its own tab.
  const [labelTab] = await Promise.all([page.waitForEvent('popup'), print.tap()]);
  await labelTab.waitForURL(/^blob:/, { timeout: 15000 });
  // The browser's own picture viewer: fit the label to the screen, as a phone does.
  await labelTab.evaluate(() => {
    const meta = document.createElement('meta'); meta.name = 'viewport'; meta.content = 'width=device-width,initial-scale=1';
    document.head.append(meta);
    document.body.style.cssText = 'margin:0;height:100vh;display:grid;place-items:center;background:#fff';
    document.querySelector('img').style.cssText = 'width:100vw;height:auto;margin:0';
  });
  await labelTab.waitForTimeout(2800);
  await shot('label', labelTab);
  await labelTab.close();
  await page.bringToFront();
  await pause(page, 1500);
  await shot('label-opened');

  // 6. Refresh: the order is now marked as posted.
  await tap(page, page.locator('#owner-dispatch-refresh'));
  await order.getByText('Posted', { exact: true }).first().waitFor({ timeout: 15000 });
  await pause(page, 1800);
  await shot('posted');
  await show(page, order, { block: 'end', rest: 1500 });
  await shot('posted-details');

  // 7. The money: the next payout under the orders, then the Payouts tab.
  const payoutDetails = page.locator('button:visible, a:visible').filter({ hasText: 'Payout details' }).first();
  await show(page, payoutDetails, { rest: 1800 });
  await shot('next-payout');
  await payoutDetails.tap();
  await page.locator('#owner-payout-automatic').waitFor({ state: 'attached', timeout: 15000 });
  await pause(page, 2200);
  await shot('payouts');
  await show(page, page.locator('#owner-payout-automatic'), { rest: 1500 });
  await shot('payouts-automatic');
  await tap(page, page.getByText('See how each sale was worked out').first(), { rest: 700 });
  await pause(page, 2200);
  await shot('sale-breakdowns');
  const sale = page.locator('details:visible', { hasText: 'View breakdown' }).nth(1);
  await tap(page, sale.locator('summary'), { rest: 300 });
  await pause(page, 500);
  await show(page, sale, { rest: 1800 });
  await shot('how-the-sale-was-worked-out');
}
