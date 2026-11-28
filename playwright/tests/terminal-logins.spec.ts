import { test, expect } from '@playwright/test';

// Terminal logins page (ui/terminal_logins.html). Uses a made-up Pier Trucker login, so the
// sign-in test must come back as a clean failure; everything is removed at the end.
test('terminal logins: save, never echo the password, test sign-in, remove', async ({ page }) => {
  test.setTimeout(180000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  const FAKE_PW = 'pw-test-' + Date.now();
  const bodies: string[] = [];
  page.on('response', async r => { if (r.url().includes('/api/terminal-logins')) bodies.push(await r.text().catch(() => '')); });

  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/terminal_logins.html');
  await page.setViewportSize({ width: 1500, height: 900 });
  await expect(page.locator('#rows tr')).toHaveCount(7);
  await expect(page.locator('#keyWarn')).toBeHidden();
  console.log('sites:', (await page.locator('#rows .site-name').allInnerTexts()).join(' | '));

  // Add a login for Pier Trucker.
  const pt = page.locator('#rows tr', { hasText: 'Pier Trucker' });
  await pt.locator('button', { hasText: 'Add login' }).click();
  await expect(page.locator('#fUser')).toHaveValue('');          // browser didn't autofill the TMS login
  await page.fill('#fUser', 'pw-test@example.com');
  await page.fill('#fPass', FAKE_PW);
  await page.locator('#pwBtn').click();
  await expect(page.locator('#fPass')).toHaveAttribute('type', 'text');
  await page.locator('#saveBtn').click();
  await expect(page.locator('#editModal')).toBeHidden();
  await expect(pt).toContainText('pw-test@example.com');
  await expect(pt).toContainText('Not tried yet');

  // Change keeps the password when left blank.
  await pt.locator('button', { hasText: 'Change' }).click();
  await expect(page.locator('#fPass')).toHaveValue('');
  await expect(page.locator('#pwHint')).toContainText('Leave blank');
  await page.fill('#fNotes', 'PW-TEST');
  await page.locator('#saveBtn').click();
  await expect(pt).toContainText('PW-TEST');

  // An "other" site.
  await page.locator('button', { hasText: 'Add another site' }).click();
  await page.fill('#fLabel', 'PW Test Site');
  await page.fill('#fUrl', 'https://example.com/login');
  await page.fill('#fUser', 'someone');
  await page.fill('#fPass', FAKE_PW);
  await page.locator('#saveBtn').click();
  const other = page.locator('#rows tr', { hasText: 'PW Test Site' });
  await expect(other).toBeVisible();
  await expect(other.locator('button', { hasText: 'Test sign-in' })).toHaveCount(0);

  // Test sign-in: the service picks it up within ~30 s and Pier Trucker rejects the fake account.
  await pt.locator('button', { hasText: 'Test sign-in' }).click();
  await expect(pt).toContainText('Signing in');
  await expect(pt.locator('.res-bad, .res-ok')).toBeVisible({ timeout: 150000 });
  console.log('result:', (await pt.locator('td').nth(4).innerText()).replace(/\s+/g, ' '));
  await expect(pt.locator('.res-bad')).toBeVisible();
  await page.screenshot({ path: 'terminal-logins.png', fullPage: true });

  // Clean up.
  page.on('dialog', d => d.accept());
  await pt.locator('button', { hasText: 'Remove' }).click();
  await expect(pt).toContainText('Not saved');
  await other.locator('button', { hasText: 'Remove' }).click();
  await expect(page.locator('#rows tr', { hasText: 'PW Test Site' })).toHaveCount(0);

  expect(bodies.join('\n')).not.toContain(FAKE_PW);
  expect(errors).toEqual([]);
});
