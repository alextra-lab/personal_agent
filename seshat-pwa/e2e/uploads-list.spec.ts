/**
 * Playwright e2e for the uploads list on the Artifacts page (FRE-1788 AC-1 to AC-3).
 *
 * Runs against the production bundle (see playwright.config.ts). The backend is mocked with
 * page.route(), in the shape of GET /api/v1/artifacts in
 * src/personal_agent/service/artifacts_router.py: the `type` query parameter selects agent pages
 * (`artifact`) or uploads (`upload`), and each row carries `can_share_link`.
 */

import { test, expect, type Page } from '@playwright/test';

const BACKEND = 'http://localhost:9000';
const ARTIFACTS_HOST = 'https://artifacts.example.com';

function summary(id: string, title: string, contentType: string, canShare: boolean) {
  return {
    artifact_id: id,
    public_url: `${ARTIFACTS_HOST}/${id}`,
    slug: title.toLowerCase().replace(/\s+/g, '-'),
    title,
    summary: null,
    content_type: contentType,
    size_bytes: 1024,
    tags: [],
    created_at: new Date().toISOString(),
    can_share_link: canShare,
  };
}

const PAGES = [
  summary('11111111-1111-4111-8111-111111111111', 'HTML report', 'text/html; charset=utf-8', true),
  summary('44444444-4444-4444-8444-444444444444', 'Second page', 'text/html; charset=utf-8', false),
];

const UPLOADS = [
  summary('55555555-5555-4555-8555-555555555555', 'Invoice scan', 'application/pdf', true),
  summary('66666666-6666-4666-8666-666666666666', 'Beach photo', 'image/jpeg', true),
  summary('77777777-7777-4777-8777-777777777777', 'Old diagram', 'image/png', false),
];

/** Stub the list endpoint by its `type` parameter, and record each query string. */
async function stubLists(page: Page) {
  const queries: string[] = [];
  await page.route(/\/api\/v1\/artifacts\?/, (route) => {
    const params = new URL(route.request().url()).searchParams;
    queries.push(params.toString());
    const items = params.get('type') === 'upload' ? UPLOADS : PAGES;
    return route.fulfill({ json: { items } });
  });
  // 403: the caller is not a link creator, so only the row flags decide Share.
  await page.route(`${BACKEND}/api/v1/share-links`, (route) =>
    route.fulfill({ status: 403, json: { detail: 'forbidden' } }),
  );
  await page.route(/\/api\/v1\/telemetry\//, (route) => route.fulfill({ status: 204, body: '' }));
  return queries;
}

/** The list row for one title: the smallest div holding the title and its Open link. */
function row(page: Page, title: string) {
  return page
    .locator('main div')
    .filter({ hasText: title })
    .filter({ has: page.getByRole('link', { name: 'Open' }) })
    .last();
}

test.describe('Uploads list on the Artifacts page (FRE-1788)', () => {
  test.use({ viewport: { width: 390, height: 844 }, serviceWorkers: 'block' });

  test('AC-1: the Uploads filter lists a PDF and a JPEG upload', async ({ page }) => {
    const queries = await stubLists(page);
    await page.goto('/artifacts');
    await expect(row(page, 'HTML report')).toBeVisible();

    await page.getByRole('button', { name: 'Uploads' }).click();
    await expect(page.getByRole('button', { name: 'Uploads' })).toHaveAttribute('aria-pressed', 'true');
    await expect(row(page, 'Invoice scan')).toBeVisible();
    await expect(row(page, 'Invoice scan')).toContainText('PDF');
    await expect(row(page, 'Beach photo')).toBeVisible();
    await expect(row(page, 'Beach photo')).toContainText('JPEG');
    await expect(page.getByText('HTML report')).toHaveCount(0);
    expect(queries).toContain('type=upload&k=50');

    // FRE-1794 AC-4: a PDF does not show in the sandboxed viewer, so its row has only Open.
    const pdfRow = row(page, 'Invoice scan');
    await expect(pdfRow.getByRole('link', { name: 'Open' })).toHaveAttribute('href', UPLOADS[0].public_url);
    await expect(pdfRow.getByRole('button', { name: 'Expand' })).toHaveCount(0);

    // An image has both, and opens in the same viewer as a page: the iframe loads its public URL.
    const photoRow = row(page, 'Beach photo');
    await expect(photoRow.getByRole('link', { name: 'Open' })).toHaveAttribute('href', UPLOADS[1].public_url);
    await photoRow.getByRole('button', { name: 'Expand' }).click();
    const viewer = page.getByRole('dialog', { name: 'Beach photo' });
    await expect(viewer.locator('iframe')).toHaveAttribute('src', UPLOADS[1].public_url);
  });

  test('AC-2: in the uploads list, Share follows can_share_link', async ({ page }) => {
    await stubLists(page);
    await page.goto('/artifacts');
    await page.getByRole('button', { name: 'Uploads' }).click();

    await expect(row(page, 'Invoice scan').getByRole('button', { name: 'Share' })).toBeVisible();
    await expect(row(page, 'Beach photo').getByRole('button', { name: 'Share' })).toBeVisible();
    await expect(row(page, 'Old diagram').getByRole('button', { name: 'Expand' })).toBeVisible();
    await expect(row(page, 'Old diagram').getByRole('button', { name: 'Share' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Share' })).toHaveCount(2);

    // Share opens the existing share sheet (FRE-1784) for the upload.
    await row(page, 'Beach photo').getByRole('button', { name: 'Share' }).click();
    await expect(page.getByRole('dialog', { name: 'Share Beach photo' })).toBeVisible();
  });

  test('AC-3: the default list is the pages list, with no uploads', async ({ page }) => {
    const queries = await stubLists(page);
    await page.goto('/artifacts');

    await expect(page.getByRole('button', { name: 'Pages' })).toHaveAttribute('aria-pressed', 'true');
    await expect(row(page, 'HTML report')).toBeVisible();
    await expect(row(page, 'Second page')).toBeVisible();
    for (const upload of UPLOADS) {
      await expect(page.getByText(upload.title)).toHaveCount(0);
    }
    expect(queries).toEqual(['type=artifact&k=50']);

    // Back from Uploads to Pages shows the pages list again.
    await page.getByRole('button', { name: 'Uploads' }).click();
    await expect(row(page, 'Invoice scan')).toBeVisible();
    await page.getByRole('button', { name: 'Pages' }).click();
    await expect(row(page, 'HTML report')).toBeVisible();
    await expect(page.getByText('Invoice scan')).toHaveCount(0);
  });
});
