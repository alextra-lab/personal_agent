/**
 * Playwright e2e for the model line of a page on the Artifacts list (FRE-1999 AC-5).
 *
 * Runs against the production bundle (see playwright.config.ts). The backend is mocked with
 * page.route(), in the shape of GET /api/v1/artifacts: each row carries `built_by`, the ordered
 * catalog keys of the models that built the page. An old row has an empty list.
 */

import { test, expect, type Page } from '@playwright/test';

const BACKEND = 'http://localhost:9000';
const ARTIFACTS_HOST = 'https://artifacts.example.com';

function summary(id: string, title: string, builtBy: string[]) {
  return {
    artifact_id: id,
    public_url: `${ARTIFACTS_HOST}/${id}`,
    slug: title.toLowerCase().replace(/\s+/g, '-'),
    title,
    summary: null,
    content_type: 'text/html; charset=utf-8',
    size_bytes: 1024,
    tags: [],
    created_at: new Date().toISOString(),
    can_share_link: false,
    built_by: builtBy,
  };
}

const PAGES = [
  summary('11111111-1111-4111-8111-111111111111', 'Changed page', ['model-a', 'model-b']),
  summary('22222222-2222-4222-8222-222222222222', 'Plain page', ['model-c']),
  summary('33333333-3333-4333-8333-333333333333', 'Old page', []),
];

async function stubList(page: Page) {
  await page.route(/\/api\/v1\/artifacts\?/, (route) => route.fulfill({ json: { items: PAGES } }));
  await page.route(`${BACKEND}/api/v1/share-links`, (route) =>
    route.fulfill({ status: 403, json: { detail: 'forbidden' } }),
  );
  await page.route(/\/api\/v1\/telemetry\//, (route) => route.fulfill({ status: 204, body: '' }));
}

test.describe('The model that built a page (FRE-1999)', () => {
  test.use({ viewport: { width: 390, height: 844 }, serviceWorkers: 'block' });

  test('AC-5: the list shows the models in order, and nothing for an old page', async ({ page }) => {
    await stubList(page);
    await page.goto('/artifacts');

    await expect(page.getByText('Built by model-a, changed by model-b')).toBeVisible();
    await expect(page.getByText('Built by model-c', { exact: true })).toBeVisible();
    await expect(page.getByText(/Built by/)).toHaveCount(2);
    await expect(page.getByText('Old page')).toBeVisible();
  });
});
