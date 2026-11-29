import { test, expect } from '@playwright/test';

// EIR page on the TMS template: tickets / lookups tabs, cards, filters, Get EIR form, one scroller, dark mode.
test('EIR page', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.goto('http://192.168.50.100/eir.html');
  await page.waitForTimeout(3000);
  const nAll = +(await page.locator('#kAll').innerText());
  expect(nAll).toBeGreaterThan(0);
  expect(+(await page.locator('#kYti').innerText())).toBeGreaterThanOrEqual(1);       // YTI ticket 4984554
  await page.screenshot({ path: 'eir-page.png' });
  // YTI card filters the tickets to YTI
  await page.locator('.kpi[data-k="YTI"]').click();
  await expect(page.locator('#rows tr')).toHaveCount(+(await page.locator('#kYti').innerText()));
  await expect(page.locator('#rows')).toContainText('HMMU6089973');
  // YTI moves also keep the pickup slip (CTR PKUP)
  await page.locator('#rows tr', { hasText: 'HMMU6089973' }).getByText('Pickup slip').click();
  await expect(page.locator('#fileModal img')).toBeVisible();
  await expect(page.locator('#fileTitle')).toContainText('CTR-PKUP_HMMU6089973');
  await page.locator('#fileModal .btn-close').click();
  await expect(page.locator('#fileModal')).toBeHidden();
  // ... and its PDF
  await page.locator('#rows tr', { hasText: 'HMMU6089973' }).locator('a[title*="CTR PKUP"][title$="(PDF)"]').click();
  await expect(page.locator('#fileTitle')).toContainText('CTR-PKUP_HMMU6089973');
  await expect(page.locator('#fileTitle')).toContainText('.pdf');
  await page.locator('#fileModal .btn-close').click();
  await expect(page.locator('#fileModal')).toBeHidden();
  // Lookups tab shows terminals
  await page.locator('#tabs button[data-tab="lookups"]').click();
  await expect(page.locator('#lookupsTable')).toBeVisible();
  await expect(page.locator('#reqs')).toContainText('YTI');
  // one scroller: the page itself doesn't scroll
  const pageScrolls = await page.evaluate(() => document.scrollingElement!.scrollHeight > innerHeight + 1);
  expect(pageScrolls).toBe(false);
  // Get EIR form opens
  await page.getByRole('button', { name: 'Get EIR' }).first().click();
  await expect(page.locator('#getModal')).toBeVisible();
  await expect(page.locator('#gTerm option')).toHaveCount(2);
  await page.locator('#getModal .btn-close').click();
  await expect(page.locator('#getModal')).toBeHidden();
  // dark mode
  await page.locator('.theme-btn').click();
  await page.waitForTimeout(400);
  expect(await page.evaluate(() => document.documentElement.getAttribute('data-bs-theme'))).toBe('dark');
  await page.locator('#tabs button[data-tab="tickets"]').click();
  await page.waitForTimeout(700);
  await expect(page.locator('.kpi.on')).toHaveCount(1);              // only the YTI card is lit
  await page.screenshot({ path: 'eir-page-dark.png' });
  await page.locator('.theme-btn').click();
  expect(errors).toEqual([]);
});
