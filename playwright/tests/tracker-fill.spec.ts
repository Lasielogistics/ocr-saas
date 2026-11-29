import { test, expect, chromium } from '@playwright/test';

// Evergreen (ShipmentLink) can't be opened with the number in the address: after a Track click the
// extension picks "Container No.", types the number and presses Submit once; the results page's
// HTML goes to TMS. Fake ShipmentLink pages, nothing is sent to Evergreen.
// Setup: docker cp browser-extension tms-playwright:/tmp/ext
const FORM = `<html><body><form name="frmCargo" method="post" action="/servlet/TDB1_CargoTracking.do">
  <div id="nav-multiple"><input type="radio" id="m_cntr" name="SEL"><input type="text" name="NO">
    <input type="button" value="Submit" onclick="alert('wrong form')"></div>
  <div id="nav-quick"><input type="radio" value="s_bl" id="s_bl" name="SEL" checked>
    <input type="radio" value="s_cntr" id="s_cntr" name="SEL">
    <input type="text" id="NO" name="NO" maxlength="12">
    <input type="button" value="Submit" onclick="document.frmCargo.submit()"></div>
</form></body></html>`;

test('tracker fills ShipmentLink form and sends the results page', async () => {
  test.setTimeout(120000);
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1600, height: 950 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  let posted = '';
  await ctx.route('https://ct.shipmentlink.com/**', async r => {
    if (r.request().method() === 'POST') {
      posted = r.request().postData() || '';
      const sel = new URLSearchParams(posted).get('SEL');
      const no = new URLSearchParams(posted).getAll('NO').filter(Boolean)[0];
      return r.fulfill({ contentType: 'text/html', body: `<html><body><h2>Container Moves</h2><table><tr><td>Container No.</td><td>${no}</td></tr>
        <tr><td>Selected</td><td>${sel}</td></tr></table><p>${'Vessel voyage details and events. '.repeat(30)}</p></body></html>` });
    }
    return r.fulfill({ contentType: 'text/html', body: FORM });
  });

  const page = await ctx.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);
  await expect(page.locator('#trackerLbl')).toHaveText('Tracker on');

  // The table's Track searches by B/L; container search is the drawer's backup button.
  await page.locator('#brokerTable td.c-cell a.trk', { hasText: 'Evergreen' }).first().locator('xpath=ancestor::tr').locator('td').nth(2).click();
  const link = page.locator('#rowDrawer a.trk[data-by="container"]');
  const cntr = await link.getAttribute('data-track');
  console.log('Evergreen container:', cntr);
  const [carrier] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await carrier.waitForLoadState();
  await expect(carrier.locator('h2')).toHaveText('Container Moves', { timeout: 15000 });
  expect(new URLSearchParams(posted).get('SEL')).toBe('s_cntr');
  expect(new URLSearchParams(posted).getAll('NO')).toContain(cntr);
  const note = carrier.locator('#__tms_tracker_note');
  await expect(note).toContainText('saved', { timeout: 20000 });
  console.log('note:', await note.innerText());

  // reloading the results page must not fill/submit again
  posted = '';
  await carrier.goto('https://ct.shipmentlink.com/servlet/TDB1_CargoTracking.do');
  await carrier.waitForTimeout(3000);
  expect(posted).toBe('');
  await ctx.close();
});
