import { test, expect } from '@playwright/test';

// Template table tools on the EIR page: click a header to sort (asc / desc / original), drag a header to
// move its column; both remembered; re-applied when the page reloads its rows.
test('EIR page: sort and move columns', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);
  await page.evaluate(() => { for (const k of Object.keys(localStorage)) if (k.startsWith('eir-')) localStorage.removeItem(k); });
  await page.goto('http://192.168.50.100/eir.html');
  await page.waitForTimeout(3000);
  const heads = () => page.locator('#ticketsTable thead th').evaluateAll(ths => ths.map(t => (t.textContent || '').replace(/[⋮↑↓]/g, '').trim()));
  const col = async (name: string) => (await heads()).indexOf(name);
  const cells = async (name: string) => { const i = await col(name);
    return page.locator('#rows tr').evaluateAll((trs, i) => trs.map(tr => (tr as HTMLTableRowElement).cells[i]?.textContent?.trim() || ''), i); };
  const original = await cells('Ticket');

  // sort by Ticket: ascending, then descending, then back to the original order
  const th = (name: string) => page.locator('#ticketsTable thead th', { hasText: name }).first();
  await th('Ticket').click();
  let t = (await cells('Ticket')).map(Number);
  expect(t).toEqual([...t].sort((a, b) => a - b));
  await expect(page.locator('#sortReset')).toContainText('Sorted by Ticket');
  await th('Ticket').click();
  t = (await cells('Ticket')).map(Number);
  expect(t).toEqual([...t].sort((a, b) => b - a));
  // dates sort as dates (Arrived, newest first on the second click)
  await th('Arrived').click(); await th('Arrived').click();
  const arr = await cells('Arrived');
  const toTime = (s: string) => { const m = s.match(/(\d+)\/(\d+)\/(\d+) (\d+):(\d+)/)!; return new Date(2000 + +m[3], +m[1] - 1, +m[2], +m[4], +m[5]).getTime(); };
  const times = arr.filter(Boolean).map(toTime);
  expect(times).toEqual([...times].sort((a, b) => b - a));
  await th('Arrived').click();                                    // third click: original order
  expect(await cells('Ticket')).toEqual(original);
  await expect(page.locator('#sortReset')).toBeHidden();

  // drag Ticket before Move
  const before = await heads();
  await th('Ticket').dragTo(th('Move'), { targetPosition: { x: 4, y: 10 } });
  await page.waitForTimeout(300);
  const after = await heads();
  console.log('columns:', after.join(' | '));
  expect(after.indexOf('Ticket')).toBe(after.indexOf('Move') - 1);
  expect(after[0]).toBe('Container');                              // pinned stays first
  // rows follow the header: the Ticket column still holds ticket numbers
  expect((await cells('Ticket')).every(v => /^\d+$/.test(v))).toBe(true);

  // sort Seal, then a data refresh (filter change reloads the rows) keeps order + sort
  await th('Ticket').click();
  await page.selectOption('#fMove', 'load_out');
  await page.waitForTimeout(2000);
  expect((await heads()).indexOf('Ticket')).toBe(after.indexOf('Ticket'));
  t = (await cells('Ticket')).map(Number);
  expect(t).toEqual([...t].sort((a, b) => a - b));
  await page.selectOption('#fMove', '');
  await page.waitForTimeout(1500);

  // remembered after a reload
  await page.reload(); await page.waitForTimeout(3000);
  expect(await heads()).toEqual(after.map(h => h));
  await expect(page.locator('#sortReset')).toContainText('Sorted by Ticket');
  // lookups table sorts too
  await page.locator('#tabs button[data-tab="lookups"]').click();
  await page.locator('#lookupsTable thead th', { hasText: 'Status' }).click();
  await expect(page.locator('#lookupsTable thead th', { hasText: 'Status' })).toContainText('↑');
  await page.screenshot({ path: 'table-tools.png' });
  await page.evaluate(() => { for (const k of Object.keys(localStorage)) if (k.startsWith('eir-tickets') || k.startsWith('eir-lookups')) localStorage.removeItem(k); });
});
