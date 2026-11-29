import { test, expect, chromium } from '@playwright/test';

// Results drawn inside an inner frame of the line's page (COSCO): the tracker runs in same-site frames
// too, so the frame's page and the JSON it loads are saved. Fake COSCO site.
// Setup: docker cp browser-extension tms-playwright:/tmp/ext
test('results inside an inner frame are saved', async () => {
  test.setTimeout(150000);
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1600, height: 900 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  await ctx.route('https://elines.coscoshipping.com/**', r => {
    const url = r.request().url();
    if (url.includes('/api/track')) {
      const no = new URL(url).searchParams.get('no');
      return r.fulfill({ contentType: 'application/json', body: JSON.stringify({ blNo: no, cntr: 'FFAU5758887', tms_test: true }) });
    }
    if (url.includes('/frame/result')) {
      const no = new URL(url).searchParams.get('no');
      return r.fulfill({ contentType: 'text/html', body: `<html><body><div id=r>loading</div><script>
        fetch('/api/track?no=${no}').then(r => r.json()).then(d => { document.getElementById('r').textContent =
          'B/L No ' + d.blNo + ' container ' + d.cntr + ' ' + 'Full chain, schedule detail, ATA. '.repeat(30); });
      </script></body></html>` });
    }
    return r.fulfill({ contentType: 'text/html', body: `<html><body><h1>Cargo Tracking</h1><p>${'Welcome to use the full chain cargo tracking service. '.repeat(12)}</p>
      <input id=q><button id=go>Search</button><div id=out></div><script>
      document.getElementById('go').onclick = () => { document.getElementById('out').innerHTML =
        '<iframe style="width:900px;height:400px" src="/frame/result?no=' + document.getElementById('q').value + '"></iframe>'; };
    </script></body></html>` });
  });
  const page = await ctx.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);
  const link = page.locator('#brokerTable td.c-cell a.trk[data-scac="COSU"]').first();
  const num = (await link.getAttribute('data-track'))!;
  const [tab] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await tab.waitForTimeout(1500);
  await tab.fill('#q', num);
  await tab.click('#go');
  const frame = tab.frameLocator('iframe');
  await expect(frame.locator('#r')).toContainText('B/L No ' + num, { timeout: 10000 });
  // the note shows on the page itself, not inside the frame
  await expect(tab.locator('#__tms_tracker_note')).toContainText('saved', { timeout: 15000 });
  expect(await frame.locator('#__tms_tracker_note').count()).toBe(0);
  console.log('page note:', await tab.locator('#__tms_tracker_note').innerText());
  await ctx.close();
});
