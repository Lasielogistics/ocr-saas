import { test, expect } from '@playwright/test';

// Suggestion 42686f74: Windows notifications for APM watchlist events, per-category settings.
// Host-side inserts two termpoint_watch_events rows while the page is open:
// an 'info' appointment change (must stay silent under the default 'problems')
// and an 'attention' one (must alert).
test('TERMPoint windows notification settings, test button and category filter', async ({ browser }) => {
  test.setTimeout(150000);
  const context = await browser.newContext({ permissions: ['notifications'] });
  await context.addInitScript(() => {
    const shown: string[] = [];
    (window as any).__shown = shown;
    const Real = (window as any).Notification;
    function Fake(this: any, title: string, opts: any) { shown.push(title + ' :: ' + (opts && opts.body)); return new Real(title, opts); }
    (Fake as any).permission = 'granted';
    (Fake as any).requestPermission = () => Promise.resolve('granted');
    (window as any).Notification = Fake;
  });
  const page = await context.newPage();
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/termpoint.html');
  await page.waitForLoadState('networkidle');
  await page.waitForTimeout(3000);

  await page.click('text=Notification settings');
  const box = page.locator('#winNotify');
  await expect(box).toContainText('on for this computer');
  await expect(page.locator('#wn-appointment')).toHaveValue('problems');
  await expect(page.locator('#wn-available')).toHaveValue('all');
  await expect(page.locator('#wn-other')).toHaveValue('off');
  await box.scrollIntoViewIfNeeded();
  await page.screenshot({ path: 'windows-notify-settings.png' });

  await page.click('text=Send a test notification');
  await expect(page.locator('#tmsNotifyToasts .tms-nt')).toHaveCount(1);
  expect((await page.evaluate(() => (window as any).__shown)).length).toBe(1);
  await page.locator('#tmsNotifyToasts .tms-nt').click();   // dismiss

  console.log('READY_FOR_INSERT');
  await expect.poll(async () => (await page.evaluate(() => (window as any).__shown)).length,
                    { timeout: 75000, intervals: [2000] }).toBe(2);
  await page.waitForTimeout(32000);   // another poll: the info event must still not alert
  const shown = await page.evaluate(() => (window as any).__shown);
  console.log('SHOWN:', JSON.stringify(shown, null, 1));
  expect(shown.length).toBe(2);
  expect(shown[1]).toContain('cancelled by the terminal');
  console.log('ERRORS:', JSON.stringify(errors));
  expect(errors).toEqual([]);
});
