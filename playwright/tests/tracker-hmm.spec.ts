import { test, expect, chromium } from '@playwright/test';

// HMM Track & Trace: the tracker types the B/L (MBOL without HDMU, 12 chars) or the container into
// HMM's boxes and presses "Retrieve"; the page loads results by script (JSON kept). Fake HMM site.
// Setup: docker cp browser-extension tms-playwright:/tmp/ext
const PAGE = `<html><body><div class="box-wrap" id="srchArea">
  <div class="input-item" id="srchBlNoArea"><div class="input"><input type="text" class="upper" name="srchBlNo1" maxlength="12"></div>
    <div class="input"><input type="text" name="srchBlNo2" maxlength="12"></div></div>
  <div class="input-item" id="srchCntrNoArea"><div class="input"><input type="text" class="upper" name="srchCntrNo1" maxlength="11"></div></div>
  <div class="bt-btn-wrap"><button type="button" id="btnRetrieve">Retrieve</button> <button type="button">Reset</button></div>
</div><div id="result"></div>
<script>
document.getElementById('btnRetrieve').onclick = function () {
  const bl = document.querySelector('[name=srchBlNo1]').value, c = document.querySelector('[name=srchCntrNo1]').value;
  fetch('/e-service/general/trackNTrace/selectTracking.do', { method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ bl: bl, cntr: c }) }).then(r => r.json()).then(d => {
      document.getElementById('result').textContent = 'Result for ' + (d.blNo || d.cntrNo) + ' ' + 'vessel and ETA details. '.repeat(30); });
};
</script></body></html>`;

test('HMM: B/L from Track, container from the backup button', async () => {
  test.setTimeout(150000);
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1700, height: 950 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  const asked: any[] = [];
  await ctx.route('https://www.hmm21.com/**', async r => {
    if (r.request().method() === 'POST') {
      const q = JSON.parse(r.request().postData() || '{}');
      asked.push(q);
      return r.fulfill({ contentType: 'application/json', body: JSON.stringify(q.bl ? { blNo: q.bl, vsl: 'HMM TEST' } : { cntrNo: q.cntr, vsl: 'HMM TEST' }) });
    }
    return r.fulfill({ contentType: 'text/html', body: PAGE });
  });
  const page = await ctx.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);

  const link = page.locator('#brokerTable td.c-cell a.trk[data-scac="HDMU"]').first();
  const bl = (await link.getAttribute('data-bl'))!;
  let [tab] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await expect(tab.locator('#result')).toContainText('Result for ' + bl.slice(4), { timeout: 15000 });
  expect(asked[0].bl).toBe(bl.slice(4));
  expect(asked[0].bl.length).toBeLessThanOrEqual(12);
  await expect(tab.locator('#__tms_tracker_note')).toContainText('saved', { timeout: 15000 });
  console.log('HMM B/L', bl, 'typed as', asked[0].bl, '| note:', await tab.locator('#__tms_tracker_note').innerText());
  await tab.close();

  await page.locator('#brokerTable td.c-cell a.trk[data-scac="HDMU"]').first().locator('xpath=ancestor::tr').locator('td').nth(2).click();
  const backup = page.locator('#rowDrawer a.trk[data-by="container"]');
  const cntr = (await backup.getAttribute('data-track'))!;
  [tab] = await Promise.all([ctx.waitForEvent('page'), backup.click()]);
  await expect(tab.locator('#result')).toContainText('Result for ' + cntr, { timeout: 15000 });
  expect(asked[1].cntr).toBe(cntr);
  console.log('HMM container', cntr, 'typed into the container box');
  await ctx.close();
});
