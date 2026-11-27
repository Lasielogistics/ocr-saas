import { test, expect } from '@playwright/test';

// Suggestion bea9cea0: screenshots on suggestions (picker, paste, view, remove).
// Creates a throwaway suggestion titled "PW-TEST screenshots" and removes it (soft) at the end.
// The API never hard-deletes, so purge PW-TEST rows and their files from the DB by hand if needed.
const TINY_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAFklEQVR4nGM4YWNDEmIY1TCqYfhqAACrxkAQIqaBzAAAAABJRU5ErkJggg==', 'base64');

test('attach, view and remove screenshots on a suggestion', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('dialog', d => d.accept());
  await page.goto('http://192.168.50.100/login.html');
  await page.waitForLoadState('networkidle');
  await page.click('#login-btn');
  await page.waitForTimeout(3000);

  await page.goto('http://192.168.50.100/suggestions.html');
  await page.waitForLoadState('networkidle');
  errors.length = 0;

  const id = await page.evaluate(async () => {
    const s = await (window as any).apiFetch('/suggestions', {
      method: 'POST', body: JSON.stringify({ title: 'PW-TEST screenshots', priority: 'low' }) });
    await (window as any).load();
    return s.id as string;
  });
  const row = page.locator(`tr[data-id="${id}"]`);
  await expect(row).toBeVisible();

  // 1. File picker, small PNG.
  const chooser = page.waitForEvent('filechooser');
  await row.locator('.shot-add').click();
  await (await chooser).setFiles({ name: 'tiny.png', mimeType: 'image/png', buffer: TINY_PNG });
  await expect(row.locator('.shot img')).toHaveCount(1, { timeout: 10000 });

  // 2. Paste a big noisy screenshot (~3 MB PNG) into the details box: must be shrunk under nginx's 1 MB.
  await row.locator('[data-field="details"]').focus();
  const bigSize = await page.evaluate(async () => {
    const c = document.createElement('canvas'); c.width = 1920; c.height = 1080;
    const ctx = c.getContext('2d')!; const img = ctx.createImageData(c.width, c.height);
    for (let i = 0; i < img.data.length; i++) img.data[i] = (i % 4 === 3) ? 255 : (Math.random() * 255) | 0;
    ctx.putImageData(img, 0, 0);
    const blob: Blob = await new Promise(r => c.toBlob(b => r(b!), 'image/png'));
    const dt = new DataTransfer();
    dt.items.add(new File([blob], 'image.png', { type: 'image/png' }));
    document.activeElement!.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
    return blob.size;
  });
  console.log('pasted PNG bytes:', bigSize);
  await expect(row.locator('.shot img')).toHaveCount(2, { timeout: 20000 });
  await expect(row.locator('.shot.busy')).toHaveCount(0);

  // Thumbnails actually load.
  await expect.poll(() => row.locator('.shot img').evaluateAll(
    els => els.every(e => (e as HTMLImageElement).complete && (e as HTMLImageElement).naturalWidth > 0)), { timeout: 10000 }).toBe(true);

  // Survives a reload (stored server-side), sizes under the limit.
  const atts = await page.evaluate(async (sid) => {
    const d = await (window as any).apiFetch('/suggestions');
    return d.suggestions.find((s: any) => s.id === sid).attachments;
  }, id);
  console.log('stored:', atts.map((a: any) => `${a.name} ${a.content_type} ${a.file_size}`));
  expect(atts).toHaveLength(2);
  expect(atts[1].file_size).toBeLessThan(1024 * 1024);

  // 3. Viewer.
  await row.locator('.shot').first().click();
  await expect(page.locator('#shotModal')).toBeVisible();
  await expect(page.locator('#shotCaption')).toContainText('PW-TEST screenshots');
  await page.screenshot({ path: 'suggestion-shot-modal.png' });
  await page.locator('#shotModal .btn-close').click();
  await expect(page.locator('#shotModal')).toBeHidden();

  // 4. Remove one.
  await row.locator('.shot').first().hover();
  await row.locator('.shot .x').first().click();
  await expect(row.locator('.shot img')).toHaveCount(1);
  await page.reload(); await page.waitForLoadState('networkidle');
  await expect(page.locator(`tr[data-id="${id}"] .shot img`)).toHaveCount(1);
  await page.locator(`tr[data-id="${id}"]`).scrollIntoViewIfNeeded();
  await page.screenshot({ path: 'suggestion-shot-row.png' });

  await page.evaluate(async (sid) => (window as any).apiFetch('/suggestions/' + sid, { method: 'DELETE' }), id);
  expect(errors).toEqual([]);
});
