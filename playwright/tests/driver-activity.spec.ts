import { test, expect } from '@playwright/test';

// Suggestion 9579bc78. Needs a driver_* audit row to appear while the page is open;
// run alongside a host-side insert (see the commit that added this).
test('dispatch shows a toast and feed row for a new driver action', async ({ page }) => {
  test.setTimeout(90000);
  const errors: string[] = [];
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', e => errors.push(String(e)));

  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/dispatch.html');
  await page.waitForLoadState('networkidle');

  const toast = page.locator('#actToasts .act-toast').first();
  await expect(toast).toBeVisible({ timeout: 60000 });
  console.log('TOAST:', (await toast.innerText()).replace(/\n/g, ' | '));
  await expect(toast).toHaveClass(/act-alert/);
  const row = page.locator('#activityCard .act-row').first();
  await expect(row).toBeVisible();
  console.log('ROW:', (await row.innerText()).replace(/\n/g, ' | '));
  await page.screenshot({ path: 'test-results/driver-activity.png', fullPage: false });
  console.log('ERRORS:', JSON.stringify(errors.filter(e => !/favicon/.test(e))));
});
