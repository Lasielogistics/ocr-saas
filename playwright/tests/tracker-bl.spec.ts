import { test, expect, chromium } from '@playwright/test';
import * as fs from 'fs';

// Tracking per container + B/L (MBOL), with fake carrier sites (nothing goes to the real lines).
// Setup: docker cp browser-extension tms-playwright:/tmp/ext; docker cp samples/maersk-MRSU2046178.json tms-playwright:/tmp/mae.json
// Test captures are marked (Maersk JSON has "tms_test": true, fake boxes TESU…): clean up with
//   DELETE FROM carrier_captures WHERE body LIKE '%"tms_test"%' OR body LIKE '%TESU%' (and their container_tracking rows).
async function open() {
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1700, height: 950 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  const page = await ctx.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3500);
  return { ctx, page };
}
const row = (page, text) => page.locator('#brokerTable tbody tr', { hasText: text }).first();

test('rows sharing a container but not a B/L get their own answer', async () => {
  const { ctx, page } = await open();
  // ONE said ONEU0234026 is on booking TS8QU0493300: that row matches, the other two are flagged.
  await expect(row(page, 'ONEYTS8QU0493300').locator('.eta-tag')).toContainText('Arrived 11/21');
  // ONE's B/L searches (2026-11-28) showed the other two rows' B/Ls hold other boxes.
  for (const [bl, real] of [['ONEYSGNGAX303600', 'TRHU6982780'], ['ONEYNBOGP5063700', 'TCNU4914740']]) {
    const tag = row(page, bl).locator('.eta-tag');
    await expect(tag).toHaveText('Not on B/L');
    await expect(tag).toHaveAttribute('title', new RegExp(real));
    console.log(bl, '->', await tag.getAttribute('title'));
  }
  await row(page, 'ONEYSGNGAX303600').locator('xpath=ancestor::table').screenshot({ path: 'tracker-bl-table.png', clip: undefined }).catch(() => {});
  await ctx.close();
});

test('Track B/L at Maersk ties the result to the row', async () => {
  test.setTimeout(120000);
  // Marked ("tms_test") so cleanup removes test captures only, never real ones.
  const sample = JSON.stringify(Object.assign(JSON.parse(fs.readFileSync('/tmp/mae.json', 'utf8')), { tms_test: true }));
  const { ctx, page } = await open();
  let asked = '';
  await ctx.route('https://www.maersk.com/**', r => r.fulfill({ contentType: 'text/html', body:
    `<html><body><div id=out>loading</div><script>
      const n = location.pathname.split('/').pop();
      fetch('https://api.maersk.com/synergy/tracking/' + n + '?operator=MAEU').then(r => r.json())
        .then(d => { document.getElementById('out').textContent = d.containers[0].container_num; });
    </script></body></html>` }));
  await ctx.route('https://api.maersk.com/**', r => { asked = r.request().url(); return r.fulfill({ contentType: 'application/json', body: sample,
    headers: { 'access-control-allow-origin': '*' } }); });
  const r = row(page, 'MAEU280146296');
  const link = r.locator('td.c-cell a.trk');
  await expect(link).toHaveAttribute('href', 'https://www.maersk.com/tracking/280146296');
  const [carrier] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await expect(carrier.locator('#__tms_tracker_note')).toContainText('B/L 280146296', { timeout: 20000 });
  console.log('asked', asked, '| note:', await carrier.locator('#__tms_tracker_note').innerText());
  await carrier.close();
  await page.bringToFront();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(r.locator('.eta-tag')).not.toHaveClass(/unsure/, { timeout: 10000 });
  await expect(r.locator('.eta-tag')).toContainText('Maersk 12/15');
  await ctx.close();
});

test('a B/L that lists another box flags the row', async () => {
  test.setTimeout(120000);
  const { ctx, page } = await open();
  await ctx.route('https://ecomm.one-line.com/one-ecom/**', r => r.fulfill({ contentType: 'text/html', body:
    `<html><body>tracking<script>
      fetch('/api/v2/edh/containers/track-and-trace/search', { method: 'POST' }).then(r => r.json());
    </script></body></html>` }));
  await ctx.route('https://ecomm.one-line.com/api/**', r => r.fulfill({ contentType: 'application/json', body: JSON.stringify({
    status: 200, data: [{ bookingNo: 'SGNGAX303600', containerNo: 'TESU1234567', pod: { code: 'USLAX', locationName: 'LOS ANGELES, CA' },
      place: { locationName: 'SHANGHAI' }, latestEvent: { eventName: 'Loaded on Vessel' },
      vesselVoyage: { vesselName: 'TEST VESSEL', inboundConsortiumVoyage: '001E' },
      cargoEvents: [{ matrixId: 'E089', localPortDate: '2026-12-20T08:00:00.000Z', trigger: 'ESTIMATED' }] }] }) }));
  const r = row(page, 'ONEYSGNGAX303600');
  const link = r.locator('td.c-cell a.trk');
  await expect(link).toHaveAttribute('href', /trakNoParam=SGNGAX303600&trakNoTpCdParam=B$/);
  const [carrier] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await expect(carrier.locator('#__tms_tracker_note')).toContainText('TESU1234567', { timeout: 20000 });
  await carrier.close();
  await page.bringToFront();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  const tag = r.locator('.eta-tag');
  await expect(tag).toHaveText('Not on B/L', { timeout: 10000 });
  console.log('title:', await tag.getAttribute('title'));
  await r.locator('td').nth(2).click();
  await expect(page.locator('#rowDrawer .warn-box')).toContainText('TESU1234567');
  await page.locator('#rowDrawer .offcanvas-body').screenshot({ path: 'tracker-bl-drawer.png' });
  await ctx.close();
});

test('Track B/L at Evergreen fills the B/L search', async () => {
  test.setTimeout(120000);
  const { ctx, page } = await open();
  let posted = '';
  await ctx.route('https://ct.shipmentlink.com/**', async r => {
    if (r.request().method() === 'POST') {
      posted = r.request().postData() || '';
      const no = new URLSearchParams(posted).getAll('NO').filter(Boolean)[0];
      return r.fulfill({ contentType: 'text/html', body: `<html><body><h2>B/L ${no}</h2><p>${'Moves and ETA. '.repeat(60)}</p></body></html>` });
    }
    return r.fulfill({ contentType: 'text/html', body: `<html><body><form name="frmCargo" method="post" action="/servlet/TDB1_CargoTracking.do">
      <div id="nav-quick"><input type="radio" value="s_bl" id="s_bl" name="SEL"><input type="radio" value="s_cntr" id="s_cntr" name="SEL" checked>
      <input type="text" id="NO" name="NO"><input type="button" value="Submit" onclick="document.frmCargo.submit()"></div></form></body></html>` });
  });
  const link = page.locator('#brokerTable td.c-cell a.trk-bl[data-scac="EGLV"]').first();
  const bl = await link.getAttribute('data-bl');
  const [carrier] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await expect(carrier.locator('h2')).toContainText('B/L', { timeout: 15000 });
  expect(new URLSearchParams(posted).get('SEL')).toBe('s_bl');
  expect(new URLSearchParams(posted).getAll('NO')).toContain(bl!.slice(4));
  await expect(carrier.locator('#__tms_tracker_note')).toContainText('saved', { timeout: 20000 });
  console.log('Evergreen B/L', bl, 'searched as', bl!.slice(4));
  await ctx.close();
});
