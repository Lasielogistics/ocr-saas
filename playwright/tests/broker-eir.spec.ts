import { test, expect } from '@playwright/test';

// Broker Sheet EIR marks: gate-date cells with a saved EIR are green and open it; the
// "Get EIR" button next to a container asks tms-eir for one. /eir/fetch is intercepted so
// the test never queues a real search at APM.
// Needs the APM load-out ticket 5744833 for EITU9205263 (fetched 2026-11-27).
test('broker sheet EIR cells and button', async ({ page }) => {
  test.setTimeout(120000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.setViewportSize({ width: 1600, height: 950 });

  const asked: any[] = [];
  await page.route('**/api/eir/fetch', async route => {
    asked.push(route.request().postDataJSON());
    await route.fulfill({ json: { ok: true, request_id: 0 } });
  });

  await page.goto('http://192.168.50.100/broker.html');
  let row = page.locator('#brokerTable tbody tr', { hasText: 'EITU9205263' });
  for (const tab of ['Daily report', 'Completed']) {
    await page.locator('#brokerTabs button', { hasText: tab }).click();
    await page.waitForTimeout(2500);
    if (await row.count()) break;
  }
  await expect(row.first()).toBeVisible();
  row = row.first();

  // The out-gate date has an EIR: green, tagged, and opens the ticket.
  const cell = row.locator('td.eir-cell').first();
  await expect(cell).toBeVisible();
  await expect(cell.locator('.eir-tag')).toHaveText('EIR');
  console.log('green cells on this tab:', await page.locator('#brokerTable td.eir-cell').count());
  await cell.screenshot({ path: 'broker-eir-cell.png' });
  await cell.click();
  await expect(page.locator('#eirModal img')).toBeVisible();
  await expect(page.locator('#eirTitle')).toContainText('EITU9205263');
  await expect(page.locator('#eirMeta')).toContainText('5744833');
  expect(await page.locator('#eirPdf').getAttribute('download')).toMatch(/^EIR_EITU9205263_load_out_.*\.pdf$/);
  await page.locator('#eirModal .modal-content').screenshot({ path: 'broker-eir-modal.png' });
  await page.locator('#eirModal .btn-close').click();
  await page.waitForTimeout(500);

  // Every APM container has the button inline (or "Fetching" while a lookup waits).
  await expect(row.locator('td.c-cell .eir-btn')).toBeVisible();
  await row.locator('td.c-cell').screenshot({ path: 'broker-eir-busy.png' });
  console.log('this row button:', await row.locator('td.c-cell .eir-btn').innerText());

  // Get EIR sends a lookup for that row's gate dates.
  const btn = page.locator('#brokerTable [data-eir-fetch]:not([disabled])').first();
  const c = await btn.getAttribute('data-eir-fetch');
  await btn.locator('xpath=..').screenshot({ path: 'broker-eir-button.png' });
  await btn.click();
  await expect.poll(() => asked.length).toBeGreaterThan(0);
  console.log('asked:', JSON.stringify(asked));
  expect(asked[0].container).toBe(c);

  // Completed tab: same buttons and green gate dates.
  await page.locator('#brokerTabs button', { hasText: 'Completed' }).click();
  await expect(page.locator('#brokerTable tbody tr', { hasText: 'EGHU9711722' }).first().locator('td.eir-cell')).toHaveCount(3);
  console.log('Completed: green cells', await page.locator('#brokerTable td.eir-cell').count(),
    'buttons', await page.locator('#brokerTable .eir-btn').count());

  expect(errors).toEqual([]);
});
