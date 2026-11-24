import { test, expect } from '@playwright/test';

// Suggestion aad3e345: driver panel beside the map, traffic-light status, one-click follow.
test('drivers map panel lists drivers with lights and follows on click', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  errors.length = 0;   // the post-login dashboard has its own unrelated errors
  await page.goto('http://192.168.50.100/drivers.html');
  await page.waitForLoadState('networkidle');

  const rows = page.locator('#mapList .ml-row');
  await expect(rows.first()).toBeVisible({ timeout: 10000 });
  console.log('PANEL ROWS:', await rows.count());
  for (const r of await rows.all()) console.log('  ', (await r.innerText()).replace(/\n/g, ' | '),
    await r.locator('.light').getAttribute('class'));

  // Panel sits beside the map, not above it.
  const lb = await page.locator('#mapList').boundingBox();
  const mb = await page.locator('#driverMap').boundingBox();
  console.log('panel', lb, 'map', mb);
  expect(lb!.x + lb!.width).toBeLessThanOrEqual(mb!.x + 1);

  // Presence filter narrows the panel too.
  await page.selectOption('#dPresence', 'off');
  console.log('OFFLINE ROWS:', await rows.count());
  await page.selectOption('#dPresence', '');

  // Follow a driver who has a position, if any does.
  const withPos = page.locator('#mapList .ml-row:has(.light-on), #mapList .ml-row:has(.light-stale)').first();
  if (await withPos.count()) {
    await withPos.click();
    await expect(page.locator('#followBar')).toBeVisible();
    await expect(page.locator('#mapList .ml-row.following')).toHaveCount(1);
    console.log('FOLLOWING:', await page.locator('#followName').innerText());
    await page.screenshot({ path: 'driver-follow.png' });
    await page.click('#followBar button');
    await expect(page.locator('#followBar')).toBeHidden();
  } else {
    console.log('No driver has a position in the last 24h; follow not exercised.');
    await page.screenshot({ path: 'driver-follow.png' });
  }
  console.log('ERRORS:', JSON.stringify(errors));
  expect(errors.filter(e => /ReferenceError|TypeError/.test(e))).toEqual([]);
});
