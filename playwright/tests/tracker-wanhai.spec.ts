import { test, expect, chromium } from '@playwright/test';

// Wan Hai: the tracker fills the cargo_track_v2 query form (B/L by default, Container for the backup),
// presses "Query", and keeps the results in the same tab (the form targets a new tab, which Chrome
// blocks when a script submits it). Fake Wan Hai pages; nothing goes to wanhai.com.
// Setup: docker cp browser-extension tms-playwright:/tmp/ext
const FORM = `<html><body><form id="cargoTrackV2Bean" name="cargoTrackV2Bean" method="post"
  action="/views/cargo_track_v2/tracking_query.xhtml" target="_blank">
  <input type="hidden" name="cargoTrackV2Bean" value="cargoTrackV2Bean">
  <table><tr><td><select name="q_type"><option value="BK">Book No. / BL no.</option><option value="CT">Container No.</option></select></td>
  <td><input id="q_ref_no1" type="text" name="q_ref_no1" maxlength="18"></td><td><input type="text" name="q_ref_no2"></td></tr></table>
  <input type="submit" name="j_idt45" value="Query"> <input type="reset" value="Reset">
</form></body></html>`;

async function open() {
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1700, height: 950 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  const posts: string[] = [];
  await ctx.route('https://www.wanhai.com/**', async r => {
    const url = r.request().url();
    if (url.includes('tracking_data_page_by_bl_redirect.xhtml')) {     // "B/L Data" (works after a search)
      const no = new URL(url).searchParams.get('ref_no');
      return r.fulfill({ contentType: 'text/html', body: `<html><body><div>Tracking Information Content [By B/L No.]</div>
        <table><tr><td>BL no.</td><td>${no}</td></tr></table><table><tr><td>Vessel Name</td><td>WAN HAI A19</td><td>Voyage</td><td>E009</td></tr></table>
        <table><tr><td>Port of Discharging</td><td>LOS ANGELES, CA (US)</td><td>WAN HAI A19 / E009</td><td>Estimated Arrival Date</td><td>2026/12/20</td></tr></table>
        <table><tr><td></td><td>Ctnr No.</td><td>Current Status</td><td>Status Date</td></tr><tr><td>1</td><td>TESU7654321</td><td>DRY</td><td>Laden Ctnr Loaded On Board Vessel</td><td>2026/11/30 10:00</td></tr></table>
        <p>${'The information is for reference only. '.repeat(15)}</p><p>Privacy Policy</p></body></html>` });
    }
    if (url.includes('tracking_data_list.xhtml')) {                      // results list
      const no = new URL(url).searchParams.get('no');
      return r.fulfill({ contentType: 'text/html', body: `<html><body><h2>Tracking Information List</h2><table><tr><td>BL no.</td><td>Vessel Name</td></tr>
        <tr><td>${no}</td><td>WAN HAI A19</td><td><a href="#">Booking Data</a> <a href="#">B/L Data</a></td></tr></table>
        <p>${'Suggestion : After O/B date, please refer to B/L data. '.repeat(10)}</p></body></html>` });
    }
    if (r.request().method() === 'POST') {
      const body = r.request().postData() || '';
      posts.push(body);
      const q = new URLSearchParams(body);
      // (a script hop, not a 302: Playwright doesn't intercept the request a faked redirect leads to)
      if (q.get('q_type') === 'BK') return r.fulfill({ contentType: 'text/html', body: `<html><body><script>location.replace(
        '/views/cargo_track_v2/tracking_data_list.xhtml?file_num=1&no=${q.get('q_ref_no1')}')</script></body></html>` });
      return r.fulfill({ contentType: 'text/html', body: `<html><body><h2>Tracking result</h2><table><tr><td>${q.get('q_ref_no1')}</td>
        <td>${q.get('q_type')}</td></tr></table><p>${'Vessel / voyage / ETA details. '.repeat(30)}</p></body></html>` });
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
  return { ctx, page, posts };
}

test('Wan Hai B/L: form filled, then the B/L Data page opened in the same tab', async () => {
  test.setTimeout(120000);
  const { ctx, page, posts } = await open();
  const link = page.locator('#brokerTable td.c-cell a.trk[data-scac="WHLC"]').first();
  await expect(link).toHaveAttribute('href', 'https://www.wanhai.com/views/cargo_track_v2/tracking_query.xhtml');
  await expect(link).toHaveAttribute('data-by', 'bl');
  const bl = (await link.getAttribute('data-bl'))!;
  const [tab] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  const tabs = ctx.pages().length;
  await expect(tab.locator('#__tms_tracker_note')).toContainText('ETA 12/20 saved', { timeout: 30000 });   // date only, no "12:00 AM"
  expect(tab.url()).toContain('tracking_data_page_by_bl_redirect.xhtml?ref_no=' + bl.slice(4));
  expect(ctx.pages().length).toBe(tabs);                     // all in the same tab
  const q = new URLSearchParams(posts[0]);
  expect(q.get('q_type')).toBe('BK');
  expect(q.get('q_ref_no1')).toBe(bl.slice(4));
  expect(q.get('j_idt45')).toBe('Query');
  console.log('B/L', bl, '->', await tab.locator('#__tms_tracker_note').innerText());
  // reloading the list must not open the details again
  await tab.goto('https://www.wanhai.com/views/cargo_track_v2/tracking_data_list.xhtml?file_num=1&no=' + bl.slice(4));
  await tab.waitForTimeout(4000);
  expect(tab.url()).toContain('tracking_data_list.xhtml');
  await ctx.close();
});

test('Wan Hai container backup picks "Container No."', async () => {
  test.setTimeout(120000);
  const { ctx, page, posts } = await open();
  await page.locator('#brokerTable td.c-cell a.trk[data-scac="WHLC"]').first().locator('xpath=ancestor::tr').locator('td').nth(2).click();
  const backup = page.locator('#rowDrawer a.trk[data-by="container"]');
  const cntr = (await backup.getAttribute('data-track'))!;
  const [tab] = await Promise.all([ctx.waitForEvent('page'), backup.click()]);
  await expect(tab.locator('h2')).toHaveText('Tracking result', { timeout: 15000 });
  const q = new URLSearchParams(posts[0]);
  expect(q.get('q_type')).toBe('CT');
  expect(q.get('q_ref_no1')).toBe(cntr);
  console.log('Wan Hai container', cntr, 'searched as', q.get('q_type'));
  await ctx.close();
});
