import { test, expect, Page } from '@playwright/test';

// delivery_orders.html: the list, the side-by-side review, and the upload's duplicate check.
// Uses the Golden Bridge booking GBI-2607389 already uploaded and read; nothing here confirms
// it or changes its fields.

const API_KEY = 'ocr_test_key_123';

async function sampleOrder(page: Page) {
  await page.goto('/delivery_orders.html');
  return page.evaluate(async key => {
    const r = await fetch('/api/v1/delivery-orders', { headers: { 'X-API-Key': key } });
    const { orders } = await r.json();
    return orders.find((o: any) => o.filename.startsWith('Booking_Confirmation_-_GBI-2607389')
                                   && o.status === 'review') || null;
  }, API_KEY);
}

test('list shows the read order', async ({ page }) => {
  const order = await sampleOrder(page);
  test.skip(!order, 'the GBI-2607389 sample is not uploaded or not awaiting review');
  const row = page.locator(`#orders-body tr[onclick*="${order.id}"]`);
  await expect(row).toContainText('GOLDEN BRIDGE INTERNATIONAL INC');
  await expect(row).toContainText('BKG 6469269511');
  await expect(row).toContainText('Needs review');
  await expect(row.locator('.type-chip')).toHaveText('export');
  await page.screenshot({ path: 'test-results/delivery-orders-list.png' });
});

test('review shows the document beside what was read', async ({ page }) => {
  const order = await sampleOrder(page);
  test.skip(!order, 'the GBI-2607389 sample is not uploaded or not awaiting review');
  await page.locator(`#orders-body tr[onclick*="${order.id}"]`).click();
  await expect(page.locator('#do-modal')).toBeVisible();
  await expect(page.locator('#preview canvas')).toHaveCount(1);

  const expected: Record<string, string> = {
    customer: 'GOLDEN BRIDGE INTERNATIONAL INC',
    customer_contact: 'Rebecca Jiang',
    booking_number: '6469269511',
    house_bill: 'GBI-2607389',
    steamship_line: '*COSCO AGENCIES LOS ANGELES',
    vessel_voyage: 'CSCL BOHAI SEA 080W',
    equipment: '40HC X 1',
    port_cutoff: '11-19-2026 16:00',
    doc_cutoff: '11-18-2026 14:00',
    earliest_return_date: '11-13-2026 00:00',
    // The cargo pick-up box is blank on this booking, beside a full empty pick-up box.
    delivery_location: '',
    notes: '',
  };
  for (const [key, value] of Object.entries(expected)) {
    await expect(page.locator(`#f-${key}`), key).toHaveValue(value);
  }
  await expect(page.locator('#f-pickup_location')).toHaveValue(/^PACIFIC CONTAINER TERMINAL \(W182\)/);
  await expect(page.locator('#f-return_location')).toHaveValue(/^PACIFIC CONTAINER TERMINAL \(W182\)/);
  await expect(page.locator('#ot-export')).toBeChecked();
  await expect(page.locator('#lbl-pickup_location')).toHaveText('Empty pick up');
  await expect(page.locator('.pair', { hasText: 'PORT OF DISCHARGE' })).toBeVisible();
  await page.screenshot({ path: 'test-results/delivery-orders-review.png' });

  // Switching the type relabels the stops; editing marks the field.
  await page.locator('label[for="ot-import"]').click();
  await expect(page.locator('#lbl-pickup_location')).toHaveText('Pick up at (terminal)');
  await page.locator('#f-booking_number').fill('6469269512');
  await expect(page.locator('.field-wrap[data-key="booking_number"]')).toHaveClass(/edited/);

  // A container that fails its check digit is flagged before it can be confirmed.
  await page.getByRole('button', { name: 'Add container' }).click();
  const number = page.locator('#containers-box input[data-k="container_number"]').first();
  await number.fill('TGHU1234560');
  await number.press('Tab');
  await expect(page.locator('#containers-box')).toContainText('Check digit fails');
  await number.fill('MSCU1234566');   // valid
  await number.press('Tab');
  await expect(page.locator('#containers-box')).not.toContainText('Check digit fails');

  // A click on an unmatched value fills the last field used.
  await page.locator('#f-reference_number').click();
  await page.locator('.pair', { hasText: 'MOVE TYPE' }).click();
  await expect(page.locator('#f-reference_number')).toHaveValue('CY/CY');
  await page.screenshot({ path: 'test-results/delivery-orders-edited.png' });

  // Closing with edits asks first; dismissing keeps the modal open, and nothing was saved.
  page.once('dialog', d => d.dismiss());
  await page.locator('#do-modal .btn-close').click();
  await expect(page.locator('#do-modal')).toBeVisible();
  const stored = await page.evaluate(async ([key, id]) =>
    (await (await fetch(`/api/v1/delivery-orders/${id}`, { headers: { 'X-API-Key': key } })).json()).fields,
    [API_KEY, order.id]);
  expect(stored.booking_number).toBe('6469269511');
  expect(stored.containers).toEqual([]);
});

test('confirm needs a customer', async ({ page }) => {
  const order = await sampleOrder(page);
  test.skip(!order, 'the GBI-2607389 sample is not uploaded or not awaiting review');
  await page.locator(`#orders-body tr[onclick*="${order.id}"]`).click();
  await page.locator('#f-customer').fill('');
  await page.locator('#confirm-btn').click();
  await expect(page.locator('#save-msg')).toHaveText('Enter the customer before confirming');
});

test('uploading the same file again opens the existing order', async ({ page }) => {
  const order = await sampleOrder(page);
  test.skip(!order, 'the GBI-2607389 sample is not uploaded or not awaiting review');
  const bytes = await page.evaluate(async ([key, id]) => {
    const r = await fetch(`/api/v1/delivery-orders/${id}/file`, { headers: { 'X-API-Key': key } });
    return Array.from(new Uint8Array(await r.arrayBuffer()));
  }, [API_KEY, order.id]);
  await page.locator('#file-input').setInputFiles({
    name: 'resent.pdf', mimeType: 'application/pdf', buffer: Buffer.from(bytes),
  });
  await expect(page.locator('#upload-log')).toContainText('resent.pdf was already uploaded');
  await page.locator('#upload-log a', { hasText: 'Open it' }).click();
  await expect(page.locator('#f-house_bill')).toHaveValue('GBI-2607389');
});
