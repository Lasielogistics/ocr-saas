import { test, expect, Page, APIRequestContext } from '@playwright/test';

// Zone OCR: draw a box on the document, have that region read into the field, and have the
// rectangle remembered as a template for the document type.
//
// ocr_review.html is one of the older pages and does not use auth.js - it talks to the OCR
// API with a static X-API-Key, so these tests can go straight to the page.

const API_KEY = 'ocr_test_key_123';

// An APM gate ticket whose container number is legible and known: HAMU4702801.
// Zone templates are keyed on the issuer, not the document type - one transaction type
// arrives on several different forms, so the type was the wrong thing to hang a box off.
const SEED_JOB = '9708d109-667';
const SEED_LOCATION = 'apm';
// A drawn box is saved as a template sample. Tests that draw save under their own throwaway
// location, never the real 'apm' one: every run used to add a sample to the live APM template
// and drag its box off the real position. Each such test removes its location when it ends
// (one location per test, because the tests in this file run in parallel).
async function forgetZone(request: APIRequestContext, location: string) {
  await request.delete(`/api/v1/zones/${location}/container_number`, { headers: { 'X-API-Key': API_KEY } });
}
// Where that container number actually sits on the page, as page fractions.
const CONTAINER_RECT = { x: 0.4204, y: 0.2835, w: 0.2245, h: 0.0736 };

async function openDoc(page: Page, jobId: string) {
  await page.goto('/ocr_review.html');
  await page.waitForFunction(() => typeof (window as any).viewDoc === 'function');
  await page.evaluate(id => (window as any).viewDoc(id), jobId);
  await expect(page.locator('#doc-modal')).toBeVisible();
  await expect(page.locator('#pdf-canvas-container .pdf-canvas-wrap')).toBeVisible();
}

/** Wait until the preview has stopped moving.
 *  Coordinates are derived from where the page is on screen, so measuring during the modal's
 *  fade - or while a panel is still loading and resizing - silently shifts the whole box. */
async function stableBox(page: Page) {
  const wrap = page.locator('#pdf-canvas-container .pdf-canvas-wrap');
  let last = -1;
  for (let i = 0; i < 40; i++) {
    const b = (await wrap.boundingBox())!;
    if (Math.abs(b.y - last) < 0.5) return b;
    last = b.y;
    await page.waitForTimeout(100);
  }
  return (await wrap.boundingBox())!;
}

/** Drag a normalized rectangle across the page preview. */
async function drawBox(page: Page, field: string, r: typeof CONTAINER_RECT) {
  const b = await stableBox(page);
  await page.locator(`button.btn-zone[data-field="${field}"]`).click();
  await page.mouse.move(b.x + b.width * r.x, b.y + b.height * r.y);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width * (r.x + r.w), b.y + b.height * (r.y + r.h), { steps: 12 });
  await page.mouse.up();
}

test('page loads without console errors', async ({ page }) => {
  const errors: string[] = [];
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', e => errors.push(String(e)));

  await page.goto('/ocr_review.html');
  await page.waitForSelector('#review-tbody tr.doc-row', { timeout: 20000 });
  expect(errors).toEqual([]);
});

test('drawing a box reads the region into the field and saves a template', async ({ page, request }) => {
  const TEST_LOCATION = 'playwright_test_draw';
  try {
  await openDoc(page, SEED_JOB);
  await page.fill('#cls-location', TEST_LOCATION);
  await page.locator('#cls-location').dispatchEvent('change');
  await page.waitForTimeout(1500);   // let the zone pass for the new location settle

  // The canvas must not be shrunk by its flex parent, or every coordinate derived from the
  // rendered size would be wrong.
  const geom = await page.locator('#pdf-canvas-container .pdf-canvas-wrap').evaluate(el => {
    const c = el.querySelector('canvas') as HTMLCanvasElement;
    return { rect: el.getBoundingClientRect().width, bitmap: c.width };
  });
  expect(Math.abs(geom.rect - geom.bitmap)).toBeLessThan(1);

  const responded = page.waitForResponse(
    r => r.url().includes('/ocr-region') && r.request().method() === 'POST');
  await drawBox(page, 'container_number', CONTAINER_RECT);

  const body = await (await responded).json();
  expect(body.value).toBe('HAMU4702801');
  expect(body.template_saved).toBe(true);

  await expect(page.locator('#field-container_number')).toHaveValue('HAMU4702801');
  await expect(page.locator('#conf-container_number')).not.toHaveText('-');

  const drawn = page.locator('.zone-overlay .zone-box[data-field="container_number"]');
  await expect(drawn).toBeVisible();

  // Percentage positioning means a zoom must not move the box at all.
  const before = await drawn.evaluate(el => (el as HTMLElement).style.left);
  await page.locator('.pdf-panel button[title="Zoom in"]').click();
  await page.waitForTimeout(800);
  await expect(drawn).toBeVisible();
  expect(await drawn.evaluate(el => (el as HTMLElement).style.left)).toBe(before);

  // The template is now queryable for the whole document type.
  const zones = await page.evaluate(async k => {
    const r = await fetch(`/api/v1/zones/${k.loc}`, { headers: { 'X-API-Key': k.key } });
    return r.json();
  }, { key: API_KEY, loc: TEST_LOCATION });
  expect(zones.zones.map((z: any) => z.field_name)).toContain('container_number');
  } finally { await forgetZone(request, TEST_LOCATION); }
});

test('the zones toggle shows every saved zone with a legend', async ({ page }) => {
  await openDoc(page, SEED_JOB);
  await page.fill('#cls-location', SEED_LOCATION);
  await page.waitForTimeout(2000); // let the initial apply-zones settle

  await page.click('#zone-toggle-btn');
  await expect(page.locator('#zone-legend')).toBeVisible();
  expect(await page.locator('.zone-overlay .zone-box').count()).toBeGreaterThan(0);
  // Colour-coded rather than all red once the toggle is on.
  await expect(page.locator('.zone-overlay .zone-box .zone-tag').first()).toBeVisible();
});

test('a typed value survives a document type change', async ({ page }) => {
  await openDoc(page, SEED_JOB);
  await page.fill('#cls-location', 'flexivan');

  const input = page.locator('#field-container_number');
  await input.fill('TYPEDBYHAND1');

  // Both types have container_number, so the value should carry across.
  await page.fill('#cls-location', SEED_LOCATION);
  await page.waitForTimeout(2500);

  await expect(page.locator('#field-container_number')).toHaveValue('TYPEDBYHAND1');
});

test('setting the issuer regenerates the boxes from its template', async ({ page, request }) => {
  const TEST_LOCATION = 'playwright_test_issuer';
  try {
  // Seed the template from the known-good document.
  await openDoc(page, SEED_JOB);
  await page.fill('#cls-location', TEST_LOCATION);
  await page.locator('#cls-location').dispatchEvent('change');
  await page.waitForTimeout(1500);   // let the zone pass for the new location settle
  const drawn = page.waitForResponse(r => r.url().includes('/ocr-region'));
  await drawBox(page, 'container_number', CONTAINER_RECT);
  await drawn;

  // Clearing the issuer stops any zone applying; setting it again is the flow where a
  // reviewer corrects a misclassified form, and it must fire the zone pass.
  await openDoc(page, SEED_JOB);
  await page.fill('#cls-location', '');
  await expect(page.locator('#field-container_number')).toHaveCount(1);

  const applied = page.waitForResponse(
    r => r.url().includes('/apply-zones') && r.request().method() === 'POST');
  await page.fill('#cls-location', TEST_LOCATION);
  const body = await (await applied).json();

  expect(Object.keys(body.results)).toContain('container_number');
  expect(body.results.container_number.value).toBe('HAMU4702801');
  await expect(page.locator('#field-container_number')).toHaveValue('HAMU4702801');
  } finally { await forgetZone(request, TEST_LOCATION); }
});

test('a document with a known issuer auto-applies on open', async ({ page }) => {
  // 1f88fa4f-1a1 is classified as total_terminals, so viewDoc applies that issuer's template
  // with no interaction at all.
  const applied = page.waitForResponse(
    r => r.url().includes('/apply-zones') && r.request().method() === 'POST', { timeout: 60000 });
  await openDoc(page, '1f88fa4f-1a1');

  const body = await (await applied).json();
  expect(body.location).toBe('total_terminals');
  expect(Object.keys(body.results).length).toBeGreaterThan(0);
  await expect(page.locator('.zone-overlay .zone-box').first()).toBeVisible();
});

// --- Classification: the training loop for document type ---

test('classification panel fills from the classifier and shows its reasoning', async ({ page }) => {
  await openDoc(page, SEED_JOB);

  // 9708d109-667 is an APM container EIR OUT; the classifier should recognise the form.
  await expect.poll(() => page.locator('#cls-location').inputValue(), { timeout: 20000 })
    .toBe('apm');
  await expect(page.locator('#cls-equipment')).toHaveValue('container');
  await expect(page.locator('#cls-direction')).toHaveValue('out');
  await expect(page.locator('#cls-doc_class')).toHaveValue('eir');

  // It has to be able to say why, not just assert.
  await expect(page.locator('#cls-suggestion')).toContainText(/matched from \d+ similar/);
  await expect(page.locator('#cls-confidence')).not.toHaveText('-');
});

test('a chassis document is not given a cargo state', async ({ page }) => {
  // A bare chassis has no empty/full, so the field is cleared and locked.
  await openDoc(page, '32b45be5-05b');
  await expect.poll(() => page.locator('#cls-equipment').inputValue(), { timeout: 20000 })
    .toBe('chassis');
  await expect(page.locator('#cls-load_state')).toHaveValue('');
  await expect(page.locator('#cls-load_state')).toBeDisabled();
});

test('business documents get a free-text description', async ({ page }) => {
  await openDoc(page, SEED_JOB);
  await expect.poll(() => page.locator('#cls-doc_class').inputValue(), { timeout: 20000 })
    .not.toBe('');

  await expect(page.locator('#cls-custom-row')).toBeHidden();
  await page.selectOption('#cls-doc_class', 'business_other');
  await expect(page.locator('#cls-custom-row')).toBeVisible();
  await expect(page.locator('#cls-custom_label')).toBeEditable();
});

test('a long edit panel scrolls instead of stretching the modal', async ({ page }) => {
  // The two panes are grid columns, but an auto-sized row grows to fit whichever is taller.
  // The edit panel used to stretch the split past its height, which made the modal taller
  // and shoved the preview upward - silently offsetting every coordinate derived from it.
  // The panel must scroll inside its column instead.
  await openDoc(page, SEED_JOB);
  await expect.poll(() => page.locator('#cls-location').inputValue(), { timeout: 20000 })
    .not.toBe('');
  await page.waitForTimeout(600);

  const m = await page.locator('.doc-modal-split').evaluate(el => {
    const edit = el.querySelector('.edit-panel') as HTMLElement;
    return {
      splitGrew: el.scrollHeight - el.clientHeight,
      editScrolls: edit.scrollHeight > edit.clientHeight,
      editFitsColumn: edit.clientHeight <= el.clientHeight + 1,
    };
  });

  expect(m.splitGrew).toBeLessThanOrEqual(1);   // the split must not outgrow its own height
  expect(m.editFitsColumn).toBe(true);          // the panel is bounded by its column
  expect(m.editScrolls).toBe(true);             // and overflows internally, as intended
});

test('an unclassified document offers every field, each with a draw box', async ({ page }) => {
  // "unknown" is the largest bucket in the corpus. It used to render a single Notes box,
  // so there was nothing to draw a template on for most of the backlog.
  await openDoc(page, SEED_JOB);
  await page.selectOption('#edit-document-type', 'unknown');

  const inputs = page.locator('#dynamic-fields-container input[data-field], '
                            + '#dynamic-fields-container textarea[data-field]');
  const buttons = page.locator('#dynamic-fields-container button.btn-zone');
  await expect.poll(() => inputs.count()).toBeGreaterThan(20);

  // Every field must be drawable, or a template cannot cover the whole form.
  expect(await buttons.count()).toBe(await inputs.count());
  for (const f of ['container_number', 'chassis_number', 'terminal', 'date', 'time', 'notes']) {
    await expect(page.locator(`button.btn-zone[data-field="${f}"]`)).toHaveCount(1);
  }
});

test('a field can be added to a document that does not list it', async ({ page }) => {
  await openDoc(page, SEED_JOB);
  await page.fill('#cls-location', 'flexivan');
  await expect(page.locator('#field-fuel_type')).toHaveCount(0);

  await page.locator('#field-container_number').fill('KEEPTHIS123');
  await page.selectOption('#add-field-select', 'field-fuel_type');
  await page.click('#add-field-select ~ button');

  await expect(page.locator('#field-fuel_type')).toHaveCount(1);
  await expect(page.locator('button.btn-zone[data-field="fuel_type"]')).toHaveCount(1);
  // Rebuilding the form must not discard what was already typed.
  await expect(page.locator('#field-container_number')).toHaveValue('KEEPTHIS123');
});

// --- The human review loop: invent a field, save progress, then confirm as source of truth ---

test('a reviewer can invent a field the vocabulary does not have', async ({ page }) => {
  await openDoc(page, SEED_JOB);
  await expect(page.locator('#custom-field-name')).toBeVisible();

  await page.fill('#custom-field-name', 'Pier Pass Paid');
  await page.fill('#custom-field-value', 'yes');
  await page.locator('#custom-field-value ~ button').click();

  // Named freely, but stored under a safe slug.
  const input = page.locator('#field-pier_pass_paid');
  await expect(input).toHaveCount(1);
  await expect(input).toHaveValue('yes');
  // It is a real field, so it gets a draw box like any other.
  await expect(page.locator('button.btn-zone[data-field="pier_pass_paid"]')).toHaveCount(1);
});

test('saving as complete requires typing the word', async ({ page }) => {
  await openDoc(page, SEED_JOB);
  await page.click('button.btn-save:has-text("Save as Complete")');

  const dialog = page.locator('#complete-modal');
  await expect(dialog).toBeVisible();
  const confirm = page.locator('#complete-confirm-btn');

  // Marking a source of truth raises invoices for EIRs, so it must not be one stray click.
  await expect(confirm).toBeDisabled();
  await page.fill('#complete-confirm-input', 'yes');
  await expect(confirm).toBeDisabled();
  await page.fill('#complete-confirm-input', 'complete');
  await expect(confirm).toBeEnabled();

  await page.click('#complete-modal button:has-text("Cancel")');
  await expect(dialog).toBeHidden();
});
