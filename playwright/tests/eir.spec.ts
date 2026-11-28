import { test, expect } from '@playwright/test';

// EIRs saved by tms-eir: the EIRs page and the container drawer on dispatch.
// Needs the APM load-out ticket 5744833 for EITU9205263 (fetched 2026-11-27).
test('eir page and dispatch drawer', async ({ page }) => {
  test.setTimeout(120000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.setViewportSize({ width: 1500, height: 950 });

  await page.goto('http://192.168.50.100/eir.html');
  const row = page.locator('#rows tr', { hasText: 'EITU9205263' });
  await expect(row).toContainText('5744833');
  await expect(row).toContainText('Load out');
  await expect(row).toContainText('EMCGUP4486');
  console.log('tickets:', await page.locator('#count').innerText());
  await row.locator('a', { hasText: 'Ticket' }).click();
  await expect(page.locator('#fileBody img')).toBeVisible();
  expect(await page.locator('#fileDownload').getAttribute('download')).toMatch(/^EIR_EITU9205263_load_out_2026-11-25_5744833\.png$/);
  await page.screenshot({ path: 'eir-page.png' });
  await page.locator('#fileModal .btn-close').click();

  // Bad container number is refused before anything is queued.
  await page.fill('#gCont', 'NOTACONTAINER');
  await page.locator('#gBtn').click();
  await expect(page.locator('#gMsg')).toContainText("doesn't look like a container");

  // Dispatch: the container drawer lists the EIR and opens it.
  await page.goto('http://192.168.50.100/dispatch.html');
  await page.waitForLoadState('networkidle');
  await page.getByText('EITU9205263', { exact: true }).first().click();
  await expect(page.locator('#cdEir')).toContainText('5744833', { timeout: 15000 });
  await page.locator('#cdEir button', { hasText: 'View' }).first().click();
  await expect(page.locator('#doc-img')).toBeVisible();
  await expect(page.locator('#doc-download')).toHaveText('Download PDF');
  expect(await page.locator('#doc-download').getAttribute('download')).toMatch(/\.pdf$/);
  await page.screenshot({ path: 'eir-dispatch.png' });
  await page.locator('#doc-modal .btn-close').click();
  await expect(page.locator('#doc-download')).toHaveText('Download');

  expect(errors).toEqual([]);
});
