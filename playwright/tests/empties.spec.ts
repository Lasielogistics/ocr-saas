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

  // One chart: lines down, the 12 terminals across in dispatch's order, sizes under each.
  await expect(page.locator('table.matrix')).toBeVisible({ timeout: 15000 });
  const heads = (await page.locator('table.matrix th.term').allInnerTexts()).map(t => t.split('\n')[0]);
  console.log('terminals:', heads.join(' | '));
  // Dispatch's order, with the terminals that have no data moved to the end.
  expect(heads).toEqual(['APM', 'FMS', 'Everport', 'PCT', 'Pier A', 'TraPac', 'YTI', 'LBCT', 'ITS', 'WBCT', 'TTI', 'Matson']);
  console.log('lines:', (await page.locator('table.matrix tbody th.line').allInnerTexts()).join(', '));
  console.log('cells:', await page.locator('table.matrix .seg span[class^="s-"]').count());
  await expect(page.locator('#daySources')).toBeHidden();
  await page.screenshot({ path: 'empties-day.png', fullPage: true });

  // Click a line: terminals taking it move to the left (green), click again to restore.
  await page.locator('table.matrix tbody th.line', { hasText: 'Evergreen' }).click();
  await expect(page.locator('#eLine')).toHaveValue('EMC');
  const sorted = (await page.locator('table.matrix th.term').allInnerTexts()).map(t => t.split('\n')[0]);
  const flags = await page.locator('table.matrix th.term').evaluateAll(els => els.map(e => e.classList.contains('acc')));
  console.log('Evergreen sorted:', sorted.map((t, i) => t + (flags[i] ? '✓' : '')).join(' | '));
  expect(flags[0]).toBe(true);
  expect(flags.indexOf(false)).toBeGreaterThan(0);
  expect(flags.slice(flags.indexOf(false)).includes(true)).toBe(false);   // all takers first
  await page.screenshot({ path: 'empties-sorted.png' });
  await page.locator('table.matrix tbody th.line', { hasText: 'Evergreen' }).click();
  await expect(page.locator('#eLine')).toHaveValue('');
  expect((await page.locator('table.matrix th.term').allInnerTexts()).map(t => t.split('\n')[0])).toEqual(heads);

  // Filter to one line and one shift.
  await page.selectOption('#eLine', 'ONE');
  await page.selectOption('#eShift', '1st');
  await expect(page.locator('table.matrix tr.hl')).toHaveCount(1);
  console.log('ONE 1st:', (await page.locator('table.matrix tr.hl').innerText()).replace(/\s+/g, ' '));
  await page.screenshot({ path: 'empties-hmm.png' });
  await page.selectOption('#eShift', '');

  // Sources tab: proof for each column.
  await page.locator('[data-tab="sources"]').click();
  await expect(page.locator('#dayCards')).toBeHidden();
  await expect(page.locator('#daySourcesTitle')).toContainText('Sources for');
  await expect(page.locator('#daySources')).toContainText('PDF created by the terminal');
  await page.screenshot({ path: 'empties-sources.png', fullPage: true });

  // Versions modal.
  await page.locator('a', { hasText: 'All versions' }).first().click();
  await expect(page.locator('#verModal')).toBeVisible();
  await expect(page.locator('#verBody .border').first()).toBeVisible();
  await page.locator('#verModal .btn-close').click();

  // APM: the proof link is the schedule image (rendered PDF), shown in the in-page viewer.
  const apm = page.locator('#daySources tr', { hasText: 'Empty receiving' }).first();
  await expect(apm.locator('a', { hasText: 'Screenshot' })).toHaveCount(0);
  await apm.locator('a', { hasText: 'Schedule image' }).click();
  await expect(page.locator('#fileModal img')).toBeVisible();
  await expect.poll(() => page.locator('#fileModal img').evaluate(i => (i as HTMLImageElement).naturalWidth)).toBe(2550);
  console.log('download name:', await page.locator('#fileDownload').getAttribute('download'));
  expect(await page.locator('#fileDownload').getAttribute('download')).toMatch(/_mt\d{4}-A\.png$/);
  await page.screenshot({ path: 'empties-image.png' });
  await page.locator('#fileModal .btn-close').click();
  await expect(page.locator('#fileModal')).toBeHidden();

  // Other terminals keep the page screenshot.
  await page.locator('#daySources tr', { hasText: 'ITS' }).first().locator('a', { hasText: 'Screenshot' }).click();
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
  expect((await page.locator('#evidenceOut thead').innerText()).replace(/\s+/g, ' ')).toContain('APM FMS Everport PCT Pier A TraPac YTI LBCT ITS');
  await expect(page.locator('#evidenceOut')).toContainText('PDF created by the terminal');
  console.log('EVIDENCE:\n' + (await page.locator('#evidenceOut table').innerText()));
  await page.screenshot({ path: 'empties-evidence.png', fullPage: true });

  expect(errors).toEqual([]);
});
