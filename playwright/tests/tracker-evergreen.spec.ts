import { test, expect } from '@playwright/test';

// Evergreen results (read from saved ShipmentLink B/L pages) on the Broker Sheet: ETA while on the
// water, discharge date once off the ship, "No ETA" when ShipmentLink gives none.
test('Evergreen tracking tags on the Broker Sheet', async ({ page }) => {
  await page.setViewportSize({ width: 1700, height: 950 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3500);
  const tag = (bl: string) => page.locator('#brokerTable tbody tr', { hasText: bl }).first().locator('.eta-tag');
  const cases: [string, RegExp][] = [
    ['EGLV141601155674', /Evergreen 12\/2|✓ Evergreen/],   // EVER LOVELY, ETA 12/2
    ['EGLV142603808975', /^Disch 11\/26$/],                 // discharged at Long Beach
    ['EGLV143661953662', /^Disch 11\/22$/],
    ['EGLV142603879040', /^No ETA$/],                       // EVER FRANK: ShipmentLink shows none
  ];
  for (const [bl, want] of cases) {
    await expect(tag(bl)).toHaveText(want);
    console.log(bl, '|', await tag(bl).locator('xpath=..').innerText(), '|', (await tag(bl).getAttribute('title'))?.replace(/\n/g, ' / '));
  }
  await page.locator('#brokerTable tbody tr', { hasText: 'EGLV141601155674' }).first().locator('td').nth(2).click();
  await expect(page.locator('#rowDrawer')).toContainText('EVER LOVELY');
  await page.waitForTimeout(400);
  await page.locator('#rowDrawer .offcanvas-body').screenshot({ path: 'tracker-evergreen-drawer.png' });
});
