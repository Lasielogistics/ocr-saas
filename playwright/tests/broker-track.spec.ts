import { test, expect } from '@playwright/test';

// Broker Sheet "Track" links: each container gets a link to its steamship line's tracking page
// (line from the SSL column, else the MBOL prefix). Carrier sites are intercepted so the test
// never calls them.
test('broker sheet track links', async ({ page, context }) => {
  test.setTimeout(120000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  const opened: string[] = [];
  await context.route(/(one-line|maersk|shipmentlink|msc|hmm21|hapag-lloyd|coscoshipping|zim|wanhai|cma-cgm)\.com/, route => {
    opened.push(route.request().url());
    return route.fulfill({ contentType: 'text/html', body: '<title>carrier</title>' });
  });
  await page.setViewportSize({ width: 1600, height: 950 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);

  // Every Daily report container with a known line has a link.
  const rows = page.locator('#brokerTable tbody tr');
  const n = await rows.count();
  const links = await page.locator('#brokerTable td.c-cell a.trk').count();
  console.log('daily rows', n, 'track links', links);
  expect(links).toBeGreaterThan(n * 0.8);

  // Track searches by the row's B/L (MBOL without its line prefix); ONE opens with it filled in.
  const one = page.locator('#brokerTable tbody tr', { hasText: 'ONEYTS8QU0493300' }).first().locator('td.c-cell a.trk');
  await expect(one).toHaveText('ONE');
  await expect(one).toHaveAttribute('data-by', 'bl');
  expect(await one.getAttribute('href')).toContain('trakNoParam=TS8QU0493300&trakNoTpCdParam=B');
  const evg = page.locator('#brokerTable tbody tr', { hasText: 'EITU9205263' }).first().locator('td.c-cell a.trk');
  await expect(evg).toHaveText('Evergreen');
  await page.locator('#brokerTable tbody tr', { hasText: 'ONEU0234026' }).first().locator('td.c-cell').screenshot({ path: 'broker-track-cell.png' });

  // Clicking opens a new tab at the line and does not open the row drawer.
  const [popup] = await Promise.all([context.waitForEvent('page'), one.click()]);
  await popup.waitForLoadState();
  expect(popup.url()).toContain('one-line.com');
  await expect(page.locator('#toast')).toContainText('B/L TS8QU0493300');
  await expect(page.locator('#rowDrawer')).not.toHaveClass(/show/);
  await popup.close();

  // Evergreen needs pasting: the toast says the number was copied.
  const [p2] = await Promise.all([context.waitForEvent('page'), evg.click()]);
  await expect(page.locator('#toast')).toContainText('copied');
  await p2.close();

  // The row drawer: B/L first, container search as the backup.
  await page.locator('#brokerTable tbody tr', { hasText: 'ONEYTS8QU0493300' }).first().locator('td').nth(2).click();
  await expect(page.locator('#rowDrawer a.trk[data-by="container"]')).toHaveText(/Track container \(backup\)/);
  expect(await page.locator('#rowDrawer a.trk[data-by="container"]').getAttribute('href')).toContain('trakNoParam=ONEU0234026&trakNoTpCdParam=C');
  await expect(page.locator('#rowDrawer a.trk[data-by="bl"]')).toHaveText(/Track B\/L at ONE/);
  console.log('opened', opened.map(u => u.slice(0, 80)).join(' | '));
  expect(errors).toEqual([]);
});
