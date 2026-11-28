import { test, expect } from '@playwright/test';

// The Pipeline panel and the view form's Re-run OCR menu on ocr_review.html.
// Read-only: opens both and checks they render, without starting a re-run.

test('pipeline panel shows status and bulk re-run form', async ({ page }) => {
  await page.goto('/ocr_review.html');
  await page.getByRole('button', { name: /Pipeline/ }).click();
  await expect(page.locator('#pipeline-modal')).toBeVisible();
  await expect(page.locator('#pipe-body .pipe-tile').first()).toBeVisible();
  await expect(page.locator('#pipe-body')).toContainText('Worker');
  await expect(page.locator('#bulk-type option')).not.toHaveCount(0);
  await expect(page.locator('#bulk-hint')).toContainText('documents');
  await page.screenshot({ path: 'test-results/pipeline-panel.png', fullPage: false });
});

test('view form offers every OCR type (4 engines + reclassify)', async ({ page }) => {
  await page.goto('/ocr_review.html');
  await page.waitForFunction(() => typeof (window as any).viewDoc === 'function');
  const jobId = await page.evaluate(async () => {
    const r = await fetch('/api/v1/documents?limit=1', { headers: { 'X-API-Key': 'ocr_test_key_123' } });
    return (await r.json()).documents[0].job_id;
  });
  await page.evaluate(id => (window as any).viewDoc(id), jobId);
  await expect(page.locator('#doc-modal')).toBeVisible();
  await page.locator('#rerun-btn').click();
  await expect(page.locator('#rerun-types .dropdown-item')).toHaveCount(5);
  await page.screenshot({ path: 'test-results/rerun-menu.png' });
});

test('stored fields outside the type\'s starting set still show', async ({ page }) => {
  await page.goto('/ocr_review.html');
  await page.waitForFunction(() => typeof (window as any).viewDoc === 'function');
  // A document carrying a field its type does not start with - one a reviewer added, or one
  // a re-run found. Hidden, the next save used to delete it.
  const found = await page.evaluate(async () => {
    const h = { headers: { 'X-API-Key': 'ocr_test_key_123' } };
    const DOC_FIELDS = (0, eval)('DOC_FIELDS');
    const list = await (await fetch('/api/v1/documents?limit=100', h)).json();
    for (const d of list.documents) {
      const full = await (await fetch(`/api/v1/document/${d.job_id}`, h)).json();
      const doc = full.document || full;
      const spec = DOC_FIELDS[doc.document_type];
      if (!Array.isArray(spec)) continue;
      const ids = new Set(spec.map((f: any) => f.id));
      const extra = (full.extracted_fields || []).find((f: any) =>
        f.field_value && f.field_name !== 'notes' && !ids.has('field-' + f.field_name));
      if (extra) return { jobId: d.job_id, field: extra.field_name };
    }
    return null;
  });
  test.skip(!found, 'no document currently carries a field outside its type\'s set');
  await page.evaluate(id => (window as any).viewDoc(id), found!.jobId);
  await expect(page.locator('#doc-modal')).toBeVisible();
  await expect(page.locator(`#field-${found!.field}`)).not.toHaveValue('');
  await page.screenshot({ path: 'test-results/extra-fields.png' });
});

// ---- Review flow: container link, ready order, keyboard navigation, multi-page, checks ----

async function openReview(page) {
  await page.goto('/ocr_review.html');
  await page.waitForFunction(() => typeof (window as any).viewDoc === 'function');
}

test('ready-first order puts linked documents on top, ticked in the Linked column', async ({ page }) => {
  await openReview(page);
  await page.locator('#order-filter').selectOption('ready');
  const firstRow = page.locator('#review-tbody tr').nth(1);
  await expect(firstRow.locator('td').nth(2).locator('.linked-check')).toBeVisible();
  await page.screenshot({ path: 'test-results/ready-order.png' });
});

test('sorting the Linked column puts unlinked documents, with an empty box, first', async ({ page }) => {
  await openReview(page);
  await expect(page.locator('#review-tbody .doc-row').first()).toBeVisible();
  await page.locator('th[data-sort="container_linked"]').click();
  const firstRow = page.locator('#review-tbody .doc-row').first();
  await expect(firstRow.locator('td').nth(2).locator('.unlinked-check')).toBeVisible();
  await page.screenshot({ path: 'test-results/linked-column.png' });
});

test('a linked document shows its container link and an unlink button', async ({ page }) => {
  await openReview(page);
  const jobId = await page.evaluate(async () => {
    const r = await fetch('/api/v1/documents?order=ready&limit=1', { headers: { 'X-API-Key': 'ocr_test_key_123' } });
    return (await r.json()).documents[0].job_id;
  });
  await page.evaluate(id => (window as any).viewDoc(id), jobId);
  await expect(page.locator('#container-link .link-card.linked')).toBeVisible();
  await expect(page.locator('#container-link')).toContainText('Unlink');
  await page.screenshot({ path: 'test-results/container-link.png' });
});

test('Alt+Right opens the next document in the list without saving', async ({ page }) => {
  await openReview(page);
  await expect(page.locator('#review-tbody tr').nth(2)).toBeVisible();
  const ids = await page.evaluate(() => (0, eval)('allDocs').slice(0, 2).map((d: any) => d.job_id));
  await page.evaluate(id => (window as any).viewDoc(id), ids[0]);
  await expect(page.locator('#doc-modal')).toBeVisible();
  await page.keyboard.press('Alt+ArrowRight');
  await expect.poll(() => page.evaluate(() => (0, eval)('currentDoc')?.doc?.job_id)).toBe(ids[1]);
});

test('a page of a multi-page scan shows where it sits', async ({ page }) => {
  await openReview(page);
  await page.evaluate(() => (window as any).viewDoc('038e0f87_p002'));
  await expect(page.locator('#page-nav')).toContainText('Page 2 of 54');
  await expect(page.locator('#page-nav')).toContainText('Whole scan');
});

test('a container number failing its check digit is flagged', async ({ page }) => {
  await openReview(page);
  const jobId = await page.evaluate(async () => {
    const r = await fetch('/api/v1/documents?document_type=pod&limit=1', { headers: { 'X-API-Key': 'ocr_test_key_123' } });
    return (await r.json()).documents[0].job_id;
  });
  await page.evaluate(id => (window as any).viewDoc(id), jobId);
  await expect(page.locator('#field-booking_number')).toBeVisible();
  const input = page.locator('#field-container_number');
  await input.fill('TRLU6708253');
  await expect(input.locator('xpath=..').locator('.field-check')).toContainText('Check digit');
  await input.fill('TRLU6708252');
  await expect(input.locator('xpath=..').locator('.field-check')).toHaveCount(0);
});
