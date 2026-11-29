import { test, expect, chromium } from '@playwright/test';

// Lines without a fill-in link (e.g. HMM): Track copies the number before opening the tab, so the
// copy works on https (the clipboard refuses text once the new tab has focus). The TMS address is
// treated as secure here so the https path (navigator.clipboard) is the one tested.
test('Track copies the B/L for lines that need pasting', async () => {
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1600, height: 900 },
    args: ['--unsafely-treat-insecure-origin-as-secure=http://192.168.50.100'],
  });
  await ctx.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: 'http://192.168.50.100' });
  await ctx.route('https://www.hmm21.com/**', r => r.fulfill({ contentType: 'text/html', body: '<html><body>HMM</body></html>' }));
  const page = await ctx.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);
  expect(await page.evaluate(() => window.isSecureContext)).toBe(true);
  const link = page.locator('#brokerTable td.c-cell a.trk[data-scac="HDMU"]').first();
  const num = (await link.getAttribute('data-track'))!;
  const [tab] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await expect(page.locator('#toast')).toContainText(num + ' copied', { timeout: 5000 });
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(num);
  console.log('HMM', await link.getAttribute('data-by'), num, '| toast:', await page.locator('#toast').innerText());
  await tab.close();
  await ctx.close();
});
