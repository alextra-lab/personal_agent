/**
 * Playwright e2e for the layout of the artifact viewer (FRE-1794).
 *
 * Runs against the production bundle (see playwright.config.ts). The backend and the artifact host
 * are mocked with page.route(). The photo has the size of an iPhone photo, 3024x4032.
 */

import { test, expect, type Page } from '@playwright/test';

const PUBLIC_URL = 'https://artifacts.example.com/88888888-8888-4888-8888-888888888888';
const BLUE = [0, 0, 255];
const RED = [255, 0, 0];

/** Draw a 3024x4032 JPEG: a blue band at the top, a red band at the bottom, green between them. */
async function makePhoto(page: Page): Promise<Buffer> {
  const base64 = await page.evaluate(() => {
    const canvas = Object.assign(document.createElement('canvas'), { width: 3024, height: 4032 });
    const g = canvas.getContext('2d')!;
    for (const [color, y, height] of [
      ['rgb(0,0,255)', 0, 400],
      ['rgb(0,160,0)', 400, 3232],
      ['rgb(255,0,0)', 3632, 400],
    ] as const) {
      g.fillStyle = color;
      g.fillRect(0, y, 3024, height);
    }
    return canvas.toDataURL('image/jpeg', 0.9).split(',')[1];
  });
  return Buffer.from(base64, 'base64');
}

/** The box, in page pixels, of the pixels of one color in a screenshot of the visible page. */
async function colorBox(page: Page, color: number[]) {
  const shot = (await page.screenshot({ scale: 'css' })).toString('base64');
  return page.evaluate(
    async ([data, rgb]) => {
      const img = new Image();
      img.src = `data:image/png;base64,${data}`;
      await img.decode();
      const canvas = Object.assign(document.createElement('canvas'), {
        width: img.width,
        height: img.height,
      });
      const g = canvas.getContext('2d')!;
      g.drawImage(img, 0, 0);
      const px = g.getImageData(0, 0, img.width, img.height).data;
      const box = { left: Infinity, top: Infinity, right: -1, bottom: -1 };
      for (let i = 0; i < px.length; i += 4) {
        if (rgb.some((v, c) => Math.abs(px[i + c] - v) > 12)) continue;
        const x = (i / 4) % img.width;
        const y = Math.floor(i / 4 / img.width);
        box.left = Math.min(box.left, x);
        box.top = Math.min(box.top, y);
        box.right = Math.max(box.right, x + 1);
        box.bottom = Math.max(box.bottom, y + 1);
      }
      return box;
    },
    [shot, color] as [string, number[]],
  );
}

/** Open the viewer on one upload, from the Artifacts page. */
async function expand(page: Page, contentType: string) {
  await page.route(/\/api\/v1\/artifacts\?/, (route) =>
    route.fulfill({
      json: {
        items: [
          {
            artifact_id: '88888888-8888-4888-8888-888888888888',
            public_url: PUBLIC_URL,
            slug: null,
            title: 'Sample',
            summary: null,
            content_type: contentType,
            size_bytes: 1024,
            tags: [],
            created_at: new Date().toISOString(),
          },
        ],
      },
    }),
  );
  await page.route('http://localhost:9000/api/v1/share-links', (route) =>
    route.fulfill({ status: 403, json: { detail: 'forbidden' } }),
  );
  await page.goto('/artifacts');
  await page.getByRole('button', { name: 'Expand' }).click();
  const viewer = page.getByRole('dialog', { name: 'Sample' });
  await expect(viewer).toBeVisible();
  return viewer;
}

const SIZES = [
  { name: 'phone', viewport: { width: 390, height: 844 } },
  { name: 'desktop', viewport: { width: 1280, height: 800 } },
];

for (const { name, viewport } of SIZES) {
  test.describe(`Artifact viewer, ${name} (FRE-1794)`, () => {
    test.use({ viewport, serviceWorkers: 'block' });

    test('a 3024x4032 photo is fully inside the panel, with its aspect ratio', async ({ page }) => {
      const body = await makePhoto(page);
      await page.route(PUBLIC_URL, (route) => route.fulfill({ contentType: 'image/jpeg', body }));
      const viewer = await expand(page, 'image/jpeg');

      // Both bands are on the screen: nothing of the photo is cropped or scrolled away.
      await expect.poll(async () => (await colorBox(page, RED)).bottom).toBeGreaterThan(0);
      const top = await colorBox(page, BLUE);
      const bottom = await colorBox(page, RED);
      const panel = (await viewer.boundingBox())!;
      expect(top.left).toBeGreaterThanOrEqual(panel.x);
      expect(top.right).toBeLessThanOrEqual(panel.x + panel.width);
      expect(top.top).toBeGreaterThanOrEqual(panel.y);
      expect(bottom.bottom).toBeLessThanOrEqual(panel.y + panel.height);

      const width = top.right - top.left;
      const height = bottom.bottom - top.top;
      expect(width / height).toBeCloseTo(3024 / 4032, 1);
      expect(Math.max(width / panel.width, height / panel.height)).toBeGreaterThan(0.85);
    });

    test('an HTML artifact fills the panel', async ({ page }) => {
      await page.route(PUBLIC_URL, (route) =>
        route.fulfill({ contentType: 'text/html; charset=utf-8', body: '<!doctype html><p>Hello' }),
      );
      const viewer = await expand(page, 'text/html; charset=utf-8');
      await expect(viewer.locator('iframe')).toHaveAttribute('sandbox', 'allow-scripts');
      const frame = (await viewer.locator('iframe').boundingBox())!;
      expect(frame.height).toBeGreaterThan(600);

      // The header with the close button stays on the screen.
      const panel = (await viewer.boundingBox())!;
      expect(panel.y).toBeGreaterThanOrEqual(0);
      expect(panel.y + panel.height).toBeLessThanOrEqual(viewport.height);
      await viewer.getByRole('button', { name: 'Close viewer' }).click();
      await expect(viewer).toHaveCount(0);
    });

    test('a photo that ends at a login page gives a text that points to Open', async ({ page }) => {
      await page.route(PUBLIC_URL, (route) =>
        route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Sign in</title>' }),
      );
      const viewer = await expand(page, 'image/jpeg');
      await expect(viewer.getByRole('alert')).toContainText('Use Open');
      await expect(viewer.locator('img')).toHaveCount(0);
      await expect(viewer.getByRole('link', { name: 'Open standalone' })).toHaveAttribute('href', PUBLIC_URL);
    });
  });
}
