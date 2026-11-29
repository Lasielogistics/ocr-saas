import { test, expect, chromium } from '@playwright/test';
import * as fs from 'fs';

// TMS Tracker extension end to end, with a fake Maersk site (nothing is sent to maersk.com):
// sign in to TMS -> Broker Sheet "Track" -> the line's page loads its tracking JSON -> the
// extension forwards it to TMS -> the Broker Sheet shows Maersk's ETA next to the sheet's.
// Setup (outside the test): docker cp browser-extension tms-playwright:/tmp/ext;
// docker cp samples/maersk-MRSU2046178.json tms-playwright:/tmp/mae.json
test('tracker extension sends Maersk ETA to TMS', async () => {
  test.setTimeout(120000);
  // Marked ("tms_test") so cleanup removes test captures only, never real ones.
  const sample = JSON.stringify(Object.assign(JSON.parse(fs.readFileSync('/tmp/mae.json', 'utf8')), { tms_test: true }));
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium',
    viewport: { width: 1600, height: 950 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  await ctx.route('https://www.maersk.com/**', r => r.fulfill({ contentType: 'text/html', body:
    `<html><body><h1>Shipment tracking</h1><div id=out>loading</div><script>
      fetch('https://api.maersk.com/synergy/tracking/MRSU2046178?operator=MAEU')
        .then(r => r.json()).then(d => { document.getElementById('out').textContent = d.containers[0].container_num; });
    </script></body></html>` }));
  await ctx.route('https://api.maersk.com/**', r => r.fulfill({ contentType: 'application/json', body: sample,
    headers: { 'access-control-allow-origin': '*' } }));

  const page = await ctx.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);
  expect(await page.evaluate(() => document.documentElement.dataset.tmsTracker)).toBeTruthy();   // extension present

  const row = page.locator('#brokerTable tbody tr', { hasText: 'MRSU2046178' }).first();
  await expect(row.locator('td.c-cell a.trk')).toHaveText('Maersk');
  await expect(row.locator('td.c-cell a.trk')).toHaveAttribute('data-by', 'bl');       // table Track = B/L search
  await row.locator('td').nth(2).click();                                            // container search: drawer backup
  const backup = page.locator('#rowDrawer a.trk[data-by="container"]');
  const [carrier] = await Promise.all([ctx.waitForEvent('page'), backup.click()]);
  await carrier.waitForLoadState();
  const note = carrier.locator('#__tms_tracker_note');
  await expect(note).toContainText('saved', { timeout: 20000 });
  console.log('note on carrier page:', await note.innerText());
  await carrier.close();
  await page.keyboard.press('Escape');

  // Back on the Broker Sheet: Maersk's ETA (12/15) next to the sheet's ETA, details in the drawer.
  await page.bringToFront();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  const tag = row.locator('.eta-tag');
  await expect(tag).toContainText('Maersk', { timeout: 10000 });
  console.log('ETA cell:', await tag.locator('xpath=..').innerText(), '| tag title:', (await tag.getAttribute('title'))?.replace(/\n/g, ' / '));
  await tag.locator('xpath=..').screenshot({ path: 'tracker-eta-cell.png' }).catch(() => {});   // table may redraw (background refresh)
  await row.locator('td').nth(2).click();
  await expect(page.locator('#rowDrawer')).toContainText('GEORG MAERSK');
  await page.locator('#rowDrawer .offcanvas-body').screenshot({ path: 'tracker-drawer.png' });
  await ctx.close();
});
