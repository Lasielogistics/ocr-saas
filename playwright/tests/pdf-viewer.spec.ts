import { test, expect } from '@playwright/test';

// The PDF preview renders to a canvas with a pdf.js text layer over it so the document stays
// selectable. The canvas now sits inside a .pdf-canvas-wrap so zone boxes can be positioned
// against the page rather than the scroll container - this guards that the text layer moved
// with it and is still populated.

test('PDF viewer renders a canvas with a selectable text layer', async ({ page }) => {
  await page.goto('/ocr_review.html');
  await page.waitForSelector('#review-tbody tr.doc-row', { timeout: 20000 });

  await page.evaluate(() => {
    const btn = document.querySelector(
      '#review-tbody tr.doc-row button[title="View PDF"]') as HTMLButtonElement;
    if (!btn) throw new Error('View PDF button not found');
    btn.click();
  });

  await expect(page.locator('#pdf-modal')).toBeVisible();
  const canvas = page.locator('#pdf-canvas-standalone');
  await expect(canvas).toBeVisible();
  expect(Number(await canvas.getAttribute('width'))).toBeGreaterThan(0);

  // The text layer must live inside the wrapper, aligned to the page rather than the pane.
  const wrap = page.locator('#pdf-canvas-container-standalone .pdf-canvas-wrap');
  await expect(wrap).toBeVisible();
  await expect(wrap.locator('.text-layer')).toHaveCount(1);
  await expect
    .poll(() => wrap.locator('.text-layer span').count(), { timeout: 15000 })
    .toBeGreaterThan(0);

  // The canvas must not be shrunk by its flex parent, or the overlay would drift from the page.
  const geom = await wrap.evaluate(el => {
    const c = el.querySelector('canvas') as HTMLCanvasElement;
    return { rect: el.getBoundingClientRect().width, bitmap: c.width };
  });
  expect(Math.abs(geom.rect - geom.bitmap)).toBeLessThan(1);
});
