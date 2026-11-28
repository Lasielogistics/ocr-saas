import { test, expect } from '@playwright/test';

// Suggestion c60e9236. Needs a termpoint_watch_events 'ready' row inserted while the pages
// are open (host-side). Two tabs are open to prove the event alerts exactly once.
test('container-available alert shows once across tabs, on any page', async ({ context }) => {
  test.setTimeout(120000);
  const page = await context.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);

  const errors: string[] = [];
  const tabA = page;                       // after login this is dashboard.html (no auth.js)
  await tabA.goto('http://192.168.50.100/dashboard.html');
  const tabB = await context.newPage();
  await tabB.goto('http://192.168.50.100/drivers.html');
  for (const t of [tabA, tabB]) t.on('pageerror', e => errors.push(String(e)));
  await tabA.waitForTimeout(4000);
  console.log('cursor after first poll:', await tabA.evaluate(() => localStorage.getItem('tmsNotify.cursor')));
  console.log('READY_FOR_INSERT');

  const toast = (t: any) => t.locator('#tmsNotifyToasts .tms-nt');
  await expect.poll(async () => (await toast(tabA).count()) + (await toast(tabB).count()),
                    { timeout: 75000, intervals: [2000] }).toBe(1);
  await tabA.waitForTimeout(35000);        // one more poll cycle: still exactly one
  const a = await toast(tabA).count(), b = await toast(tabB).count();
  console.log('toasts A/B:', a, b);
  expect(a + b).toBe(1);
  const shown = a ? tabA : tabB;
  console.log('TOAST:', (await toast(shown).first().innerText()).replace(/\n/g, ' | '));
  await shown.screenshot({ path: 'terminal-alert.png' });
  console.log('ERRORS:', JSON.stringify(errors));
  expect(errors).toEqual([]);
});
