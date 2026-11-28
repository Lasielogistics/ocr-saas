import { test, expect } from '@playwright/test';

// Broker Sheet "Sync now": request -> server's every-minute cron job syncs -> page shows the new time.
test('broker sheet: sync now', async ({ page }) => {
  test.setTimeout(180000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await expect(page.locator('#brokerSynced')).toContainText('last synced', { timeout: 15000 });
  const before = await page.locator('#brokerSynced').innerText();
  console.log('before:', before);
  await page.locator('#syncBtn').click();
  await expect(page.locator('#syncBtn')).toBeDisabled();
  console.log('while:', await page.locator('#brokerSynced').innerText());
  await expect(page.locator('#syncBtn')).toBeEnabled({ timeout: 150000 });
  const after = await page.locator('#brokerSynced').innerText();
  console.log('after:', after);
  expect(after).toContain('last synced');
  expect(after).not.toEqual(before);
  await page.screenshot({ path: 'broker-sync.png' });
  expect(errors).toEqual([]);
});
