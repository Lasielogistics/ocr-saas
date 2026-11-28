import { test, expect } from '@playwright/test';

// Runs against the ITS service in mock mode (ITS_MOCK=1). It adds and removes one TSTU test
// container and sends nothing to ITS.
const BASE = process.env.BASE_URL || 'http://192.168.50.100';
const CONTAINER = 'TSTU0000022';

test.describe('ITS Terminal page', () => {

  test.beforeEach(async ({ page, request }) => {
    const health = await (await request.get(BASE + '/its/health')).json();
    test.skip(!health.mock, 'the ITS service is live; this test only runs on mocked data');
    // The page needs no sign-in of its own to draw; keep auth.js from sending it to the login page
    await page.route('**/auth.js*', route => route.fulfill({ contentType: 'application/javascript', body: 'function authHeaders() { return {}; }' }));
    await page.goto(BASE + '/its.html');
  });

  test.afterEach(async ({ request }) => {
    await request.delete(BASE + '/its/watchlist/' + CONTAINER);
  });

  test('shows mock mode and the watchlist', async ({ page }) => {
    await expect(page.locator('#modeBadge')).toHaveText('MOCK DATA');
    await expect(page.locator('#notice')).toContainText('mocked data');
    await expect(page.locator('#tabBtnWatch')).toHaveClass(/active/);
  });

  test('a watched container gets a status, last free day and an update', async ({ page }) => {
    await page.fill('#addContainers', CONTAINER);
    await page.getByRole('button', { name: 'Watch', exact: true }).click();
    const row = page.locator('#watchTable tr', { hasText: CONTAINER });
    await expect(row).toBeVisible({ timeout: 10000 });
    await expect(row.locator('.chip').first()).toHaveText('Available', { timeout: 45000 });
    await expect(row).toContainText('tomorrow');
    await expect(page.locator('#eventList')).toContainText('Last free day is tomorrow');
    await page.screenshot({ path: 'test-results/its-watchlist.png', fullPage: true });
  });

  test('gate tab lists moves and truck visits', async ({ page }) => {
    await page.click('#tabBtnGate');
    await page.click('#checkBtn');
    await expect(page.locator('#gateTable table')).toBeVisible({ timeout: 15000 });
    await expect(page.locator('#visitTable')).toContainText('D7301460');
    await expect(page.locator('#gateTable')).toContainText('FULL-OUT');
    await page.screenshot({ path: 'test-results/its-gate.png', fullPage: true });
  });
});
