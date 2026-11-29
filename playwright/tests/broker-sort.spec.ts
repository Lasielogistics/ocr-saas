import { test, expect, Page } from '@playwright/test';

// Broker Sheet: sorting by a column shows "Sorted by … ✕ Sheet order"; that button (or a third
// click on the header) puts the rows back in the Google sheet's order.
async function firstCol(page: Page, n = 15) {
  return (await page.locator('#brokerTable tbody tr td:first-child .cnum').allTextContents()).slice(0, n);
}

test('broker sheet sort goes back to sheet order', async ({ page }) => {
  test.setTimeout(120000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.setViewportSize({ width: 1600, height: 950 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.locator('#brokerTabs button', { hasText: 'Completed' }).click();
  await expect(page.locator('#brokerTable thead th', { hasText: 'Invoices#' })).toBeVisible();
  await page.waitForTimeout(1500);

  const reset = page.locator('#sortReset');
  await expect(reset).toBeHidden();
  const original = await firstCol(page);

  const th = page.locator('#brokerTable thead th', { hasText: 'Invoices#' });
  await th.click();
  await th.click();                                   // descending
  await expect(reset).toBeVisible();
  await expect(reset).toContainText('Invoices#');
  await expect(reset).toContainText('↓');
  const sorted = await firstCol(page);
  expect(sorted).not.toEqual(original);
  await reset.screenshot({ path: 'broker-sort-reset.png' });

  await reset.click();
  await expect(reset).toBeHidden();
  expect(await firstCol(page)).toEqual(original);

  // Third click on the header does the same.
  await th.click(); await th.click(); await th.click();
  await expect(reset).toBeHidden();
  expect(await firstCol(page)).toEqual(original);
  expect(errors).toEqual([]);
});
