import { test, expect } from '@playwright/test';

// Broker Sheet layout: the page fills the window and never scrolls itself; the table area is the only
// scroller (both directions) at every screen size. Text size pulldown replaces compact/comfortable.
for (const [w, h] of [[1366, 768], [1920, 1080], [2560, 1440], [1024, 700]]) {
  test(`one scroller at ${w}x${h}`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: h });
    await page.goto('http://192.168.50.100/login.html');
    await page.waitForLoadState('networkidle');
    await page.click('#login-btn');
    await page.waitForTimeout(3000);
    await page.goto('http://192.168.50.100/broker.html');
    await page.waitForTimeout(3500);
    const m = await page.evaluate(() => {
      const se = document.scrollingElement!, wrap = document.getElementById('tableWrap')!;
      const r = wrap.getBoundingClientRect();
      return {
        pageScrollsY: se.scrollHeight > se.clientHeight + 1, pageScrollsX: se.scrollWidth > se.clientWidth + 1,
        bodyOverflow: getComputedStyle(document.body).overflow,
        wrapH: Math.round(r.height), wrapBottom: Math.round(r.bottom), winH: innerHeight,
        wrapScrollsY: wrap.scrollHeight > wrap.clientHeight, wrapScrollsX: wrap.scrollWidth > wrap.clientWidth,
        footVisible: document.querySelector('.foot')!.getBoundingClientRect().bottom <= innerHeight + 1,
        font: getComputedStyle(document.getElementById('brokerTable')!).fontSize,
      };
    });
    console.log(`${w}x${h}`, JSON.stringify(m));
    await page.screenshot({ path: `broker-layout-${w}.png` });
    expect(m.bodyOverflow).toBe('hidden');
    expect(m.footVisible).toBe(true);                 // whole card fits: nothing below needs page scrolling
    expect(m.wrapH).toBeGreaterThan(h * 0.35);        // the table keeps a good share of the window
    expect(m.wrapScrollsY).toBe(true);                // rows scroll inside the table area
  });
}

test('text size pulldown', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.goto('http://192.168.50.100/broker.html');
  await page.waitForTimeout(3000);
  await expect(page.locator('#densBtn')).toHaveCount(0);
  const size = () => page.evaluate(() => getComputedStyle(document.getElementById('brokerTable')!).fontSize);
  const sizes: Record<string, string> = {};
  for (const v of ['s', 'm', 'l', 'xl', 'auto']) { await page.selectOption('#textSize', v); sizes[v] = await size(); }
  console.log('text sizes', JSON.stringify(sizes));
  expect(sizes).toMatchObject({ s: '12px', m: '14px', l: '16px', xl: '19px' });
  await page.selectOption('#textSize', 'l');
  await page.reload();
  await page.waitForTimeout(3000);
  expect(await page.locator('#textSize').inputValue()).toBe('l');     // remembered
  expect(await size()).toBe('16px');
  await page.locator('.toolbar').screenshot({ path: 'broker-toolbar.png' });
  await page.selectOption('#textSize', 'auto');
});
