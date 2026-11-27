import { test, expect } from '@playwright/test';

// Suggestion 87d36abf: empty receiving schedules + dispute evidence (ui/empties.html).
// Needs at least one capture pass from tms-empties for today.
test('empty receiving page: grids, line filter, versions, evidence', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);

  await page.goto('http://192.168.50.100/empties.html');
  await page.waitForLoadState('networkidle');
  errors.length = 0;
  await page.setViewportSize({ width: 1500, height: 1000 });

  // A grid per empty-receiving terminal, with coloured cells.
  await expect(page.locator('table.grid')).toHaveCount(3, { timeout: 15000 });
  console.log('cells:', await page.locator('table.grid td[class^="s-"]').count());
  await expect(page.locator('.card-header', { hasText: 'TTI' })).toHaveCount(1);
  await expect(page.locator('.card-header', { hasText: 'APM Terminals Pier 400' }).first()).toContainText('PDF created by the terminal');
  await page.screenshot({ path: 'empties-day.png', fullPage: true });

  // Filter to one line: quick answer appears, other lines dim.
  await page.selectOption('#eLine', 'HMM');
  await expect(page.locator('#quickCard')).toBeVisible();
  console.log('QUICK:', (await page.locator('#quickCard').innerText()).replace(/\n/g, ' | '));
  expect(await page.locator('tr.hl').count()).toBeGreaterThan(0);
  await page.screenshot({ path: 'empties-hmm.png' });

  // Versions modal.
  await page.locator('a', { hasText: 'All versions' }).first().click();
  await expect(page.locator('#verModal')).toBeVisible();
  await expect(page.locator('#verBody .border').first()).toBeVisible();
  await page.locator('#verModal .btn-close').click();

  // APM: the proof link is the schedule image (rendered PDF), shown in the in-page viewer.
  const apm = page.locator('.card', { has: page.locator('.card-header', { hasText: 'APM Terminals Pier 400' }) }).first();
  await expect(apm.locator('.src-meta a', { hasText: 'Screenshot' })).toHaveCount(0);
  await apm.locator('.src-meta a', { hasText: 'Schedule image' }).click();
  await expect(page.locator('#fileModal img')).toBeVisible();
  await expect.poll(() => page.locator('#fileModal img').evaluate(i => (i as HTMLImageElement).naturalWidth)).toBe(2550);
  console.log('download name:', await page.locator('#fileDownload').getAttribute('download'));
  expect(await page.locator('#fileDownload').getAttribute('download')).toMatch(/_mt\d{4}-A\.png$/);
  await page.screenshot({ path: 'empties-image.png' });
  await page.locator('#fileModal .btn-close').click();
  await expect(page.locator('#fileModal')).toBeHidden();

  // Other terminals keep the page screenshot.
  await page.locator('.card', { has: page.locator('.card-header', { hasText: 'ITS Long Beach' }) }).first()
    .locator('.src-meta a', { hasText: 'Screenshot' }).click();
  await expect(page.locator('#fileModal img')).toBeVisible();
  await page.locator('#fileModal .btn-close').click();

  // Dispute evidence.
  await page.locator('[data-tab="evidence"]').click();
  await page.selectOption('#vLine', 'HMM');
  await page.selectOption('#vSize', '40HC');
  const t = await page.inputValue('#vTo');
  const d = new Date(t + 'T12:00:00'); d.setDate(d.getDate() - 2);
  await page.fill('#vFrom', d.toISOString().slice(0, 10));
  await page.fill('#vContainer', 'TEST1234567');
  await page.locator('button', { hasText: 'Show evidence' }).click();
  await expect(page.locator('#evidenceOut table tbody tr')).toHaveCount(3);
  await expect(page.locator('#evidenceOut')).toContainText('PDF created by the terminal');
  console.log('EVIDENCE:\n' + (await page.locator('#evidenceOut table').innerText()));
  await page.screenshot({ path: 'empties-evidence.png', fullPage: true });

  expect(errors).toEqual([]);
});
