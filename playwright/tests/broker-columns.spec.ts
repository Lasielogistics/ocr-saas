import { test, expect, Page } from '@playwright/test';

// Broker Sheet: drag a header to move its column; the order is kept per tab (localStorage)
// and "Reset" in the Columns menu puts the sheet's order back. The container stays pinned first.
async function headers(page: Page) {
  return (await page.locator('#brokerTable thead th').allTextContents())
    .map(t => t.replace(/[⋮↑↓]/g, '').trim());
}
async function openCompleted(page: Page) {
  await page.goto('http://192.168.50.100/broker.html');
  await page.locator('#brokerTabs button', { hasText: 'Completed' }).click();
  await expect(page.locator('#brokerTable thead th', { hasText: 'Invoices#' })).toBeVisible();
}

test('broker sheet columns can be reordered by dragging', async ({ page }) => {
  test.setTimeout(120000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.setViewportSize({ width: 1600, height: 950 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await openCompleted(page);

  const before = await headers(page);
  console.log('before:', before.slice(0, 7).join(' | '));
  expect(before[0]).toBe('CONTAINER');
  expect(before.indexOf('SSL')).toBeGreaterThan(before.indexOf('Invoices#'));

  // Drop SSL on the left half of Invoices# -> SSL lands right after the pinned container.
  const ssl = page.locator('#brokerTable thead th', { hasText: /^\W*SSL/ });
  await ssl.dragTo(page.locator('#brokerTable thead th', { hasText: 'Invoices#' }), { targetPosition: { x: 4, y: 8 } });
  let after = await headers(page);
  console.log('after: ', after.slice(0, 7).join(' | '));
  expect(after.slice(0, 3)).toEqual(['CONTAINER', 'SSL', 'Invoices#']);
  // Body cells moved with the header: column 2 now holds shipping lines.
  const ssls = await page.locator('#brokerTable tbody tr td:nth-child(2)').allInnerTexts();
  expect(ssls.slice(0, 20).every(v => /^[A-Z]{2,4}$/.test(v.trim()) || !v.trim())).toBe(true);

  // Drop MBOL on the right half of LFD -> MBOL lands just after LFD.
  const lfd = page.locator('#brokerTable thead th', { hasText: /^\W*LFD/ });
  const box = await lfd.boundingBox();
  await page.locator('#brokerTable thead th', { hasText: /^\W*MBOL/ }).dragTo(lfd, { targetPosition: { x: box!.width - 4, y: 8 } });
  after = await headers(page);
  console.log('after2:', after.slice(0, 10).join(' | '));
  expect(after[after.indexOf('LFD') + 1]).toBe('MBOL');
  const lastName = 'LFD';

  // The container header can't be dragged.
  expect(await page.locator('#brokerTable thead th.pin').getAttribute('draggable')).toBeNull();

  // Kept after a reload; the other tab is untouched.
  await openCompleted(page);
  const kept = await headers(page);
  expect(kept.slice(0, 2)).toEqual(['CONTAINER', 'SSL']);
  expect(kept[kept.indexOf(lastName) + 1]).toBe('MBOL');
  await page.locator('#brokerTabs button', { hasText: 'Daily report' }).click();
  await page.waitForTimeout(2000);
  const daily = await headers(page);
  expect(daily.indexOf('SSL')).toBeGreaterThan(daily.indexOf('TERMINAL'));

  // Columns menu lists the new order; Reset restores the sheet's order.
  await page.locator('#brokerTabs button', { hasText: 'Completed' }).click();
  await page.waitForTimeout(2000);
  await page.locator('#colBtn').click();
  const menu = (await page.locator('#colMenu label').allInnerTexts()).map(t => t.replace(/empty$/, '').trim());
  expect(menu.indexOf('SSL')).toBeLessThan(menu.indexOf('Invoices#'));
  await page.locator('#colReset').click();
  await page.keyboard.press('Escape');
  expect((await headers(page)).join('|')).toBe(before.join('|'));
  expect(errors).toEqual([]);
});
