import { test, expect, chromium } from '@playwright/test';

async function signIn(page) {
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(2500);
}

test('install button when the tracker is missing', async ({ page }) => {
  await signIn(page);
  await expect(page.locator('#trackerLbl')).toHaveText('Install tracker');
  await page.locator('#trackerBtn').click();
  const modal = page.locator('#trackerModal');
  await expect(modal).toBeVisible();
  await expect(modal.locator('#trackerOk')).toBeHidden();
  const href = await modal.locator('#trackerZip').getAttribute('href');
  expect(href).toMatch(/^tms-tracker-\d+\.\d+\.\d+\.zip$/);
  await expect(modal.locator('#trackerZip')).toHaveText('Download ' + href);
  const res = await page.request.get('http://192.168.50.100/' + href);
  expect(res.status()).toBe(200);
  expect((await res.body()).subarray(0, 2).toString()).toBe('PK');
  await page.waitForTimeout(400);
  await modal.locator('.modal-content').screenshot({ path: 'tracker-install-modal.png' });
  await page.locator('.topbar, header, .page-head').first().screenshot({ path: 'tracker-install-btn.png' }).catch(() => {});
});

test('shows "Tracker on" when installed', async () => {
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1600, height: 900 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  const page = await ctx.newPage();
  await signIn(page);
  await expect(page.locator('#trackerLbl')).toHaveText('Tracker on');
  await page.locator('#trackerBtn').screenshot({ path: 'tracker-on-btn.png' });
  await page.locator('#trackerBtn').click();
  await expect(page.locator('#trackerOk')).toContainText('is installed');
  await ctx.close();
});
