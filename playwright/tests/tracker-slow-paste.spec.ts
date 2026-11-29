import { test, expect, chromium } from '@playwright/test';

// Lines where the number is pasted by hand (MSC, Hapag-Lloyd, ...): the tracker says the number is copied, and
// still saves the results page when the search happens more than a minute after the page opened.
// Fake page for that line; nothing goes to the real site. Setup: docker cp browser-extension tms-playwright:/tmp/ext
test('slow manual search on a paste-only line is still saved', async () => {
  test.setTimeout(180000);
  const ctx = await chromium.launchPersistentContext('', {
    channel: 'chromium', viewport: { width: 1600, height: 900 },
    args: ['--disable-extensions-except=/tmp/ext', '--load-extension=/tmp/ext'],
  });
  const page = await ctx.newPage();
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);
  // any line where the number is pasted by hand (no fill-in link, no form the tracker fills)
  const pasteOnly = '#brokerTable td.c-cell a.trk[data-fill="0"]:not([data-scac="EGLV"]):not([data-scac="WHLC"]):not([data-scac="HDMU"])';
  if (await page.locator(pasteOnly).count() === 0) {                 // none on the Daily report: try Completed
    await page.locator('#brokerTabs button', { hasText: 'Completed' }).click();
    await page.waitForTimeout(3000);
  }
  const link = page.locator(pasteOnly).first();
  const num = (await link.getAttribute('data-track', { timeout: 5000 }))!;
  const href = (await link.getAttribute('href'))!;
  console.log('paste-only line:', await link.getAttribute('data-scac'), href);
  await ctx.route(new URL(href).origin + '/**', r => r.fulfill({ contentType: 'text/html', body:
    `<html><body><h1>Cargo Tracking</h1><input id=q><button id=go>Search</button><div id=out></div><script>
      document.getElementById('go').onclick = () => { document.getElementById('out').textContent =
        'B/L No ' + document.getElementById('q').value + ' ' + 'Schedule detail, vessel, ETA. '.repeat(40); };
    </script></body></html>` }));

  const [tab] = await Promise.all([ctx.waitForEvent('page'), link.click()]);
  await expect(tab.locator('#__tms_tracker_note')).toContainText('paste B/L ' + num, { timeout: 10000 });
  console.log('hint:', await tab.locator('#__tms_tracker_note').innerText());
  await tab.waitForTimeout(70000);                                   // the person takes a while
  // the hint names the number, but must not count as the page showing it: nothing sent before the search
  expect(await tab.locator('#__tms_tracker_note').count()).toBe(0);  // hint gone, nothing "saved" shown
  await tab.fill('#q', num);
  await tab.click('#go');
  await expect(tab.locator('#__tms_tracker_note')).toContainText('saved', { timeout: 15000 });
  console.log('after 70 s:', await tab.locator('#__tms_tracker_note').innerText());
  await ctx.close();
});
