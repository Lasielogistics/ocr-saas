import { test, expect } from '@playwright/test';

// HMM results (read from saved Track & Trace pages) on the Broker Sheet.
test('HMM tracking tags on the Broker Sheet', async ({ page }) => {
  await page.setViewportSize({ width: 1700, height: 950 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3500);
  const row = (bl: string) => page.locator('#brokerTable tbody tr', { hasText: bl }).first();
  const cases: [string, RegExp][] = [
    ['HDMUTSNM41879900', /HMM 12\/16|✓ HMM/],    // HMM HANUL 0028E, ETA 12/16 at APM
    ['HDMUTSNM33153600', /^Arrived 11\/24$/],      // HMM MIR 0023E
    ['HDMUTSNM63141300', /^Arrived 11\/24$/],
  ];
  for (const [bl, want] of cases) {
    const tag = row(bl).locator('.eta-tag');
    await expect(tag).toHaveText(want);
    console.log(bl, '|', await tag.locator('xpath=..').innerText(), '|', (await tag.getAttribute('title'))?.replace(/\n/g, ' / '));
  }
  await row('HDMUTSNM41879900').locator('td').nth(2).click();
  await expect(page.locator('#rowDrawer')).toContainText('HMM HANUL');
  await expect(page.locator('#rowDrawer')).toContainText('APM TERMINALS');
});
