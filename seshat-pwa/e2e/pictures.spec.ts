/**
 * Playwright e2e for the pictures under an answer, at 390 x 844, the size of an iPhone (FRE-2006).
 *
 * Runs against the production bundle (see playwright.config.ts). The backend is mocked with page.route(),
 * in the shapes of src/personal_agent/service/pictures_router.py. Invented data only. The pictures are
 * generated in the test (solid colours with stripes), so no file is checked in.
 *
 * What it proves, which jsdom cannot: the row fits the screen with no horizontal page scroll, in light and
 * dark; a tap opens the picture large; a swipe with the pointer goes to the next one; the touch targets are
 * 44 px or more; a place that has no picture shows a box with title and link, not a broken image; no image
 * has a foreign address; the page makes no request to any host but the gateway.
 *
 * SHOT_DIR (optional) names the folder for the screenshots.
 */

import { deflateSync } from 'node:zlib';
import { mkdirSync } from 'node:fs';
import { test, expect, type Page } from '@playwright/test';
import { TEST_SESSION, stubWebSocket } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const TRACE = '0123456789abcdef0123456789abcdef';
const SHOT_DIR = process.env.SHOT_DIR ?? 'test-results/pictures';

function crc32(buf: Buffer): number {
  let c = ~0;
  for (const byte of buf) {
    c ^= byte;
    for (let k = 0; k < 8; k++) c = (c >>> 1) ^ (0xedb88320 & -(c & 1));
  }
  return ~c >>> 0;
}

function chunk(type: string, data: Buffer): Buffer {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body));
  return Buffer.concat([length, body, crc]);
}

/** A PNG of horizontal stripes in two colours. Enough to tell the pictures apart on a screenshot. */
function png(width: number, height: number, a: [number, number, number], b: [number, number, number]): Buffer {
  const rows: Buffer[] = [];
  for (let y = 0; y < height; y++) {
    const colour = Math.floor(y / 20) % 2 === 0 ? a : b;
    const row = Buffer.alloc(1 + width * 3);
    for (let x = 0; x < width; x++) {
      const shade = x % 40 < 20 ? 0 : 25;
      row[1 + x * 3] = Math.min(255, colour[0] + shade);
      row[2 + x * 3] = Math.min(255, colour[1] + shade);
      row[3 + x * 3] = Math.min(255, colour[2] + shade);
    }
    rows.push(row);
  }
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width, 0);
  header.writeUInt32BE(height, 4);
  header[8] = 8;
  header[9] = 2;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', header),
    chunk('IDAT', deflateSync(Buffer.concat(rows))),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

interface Place {
  id: string;
  position: number;
  subject: string;
  title: string;
  site: string;
  link: string;
  status: 'ok' | 'failed' | 'expired';
  width: number | null;
  height: number | null;
}

const COLOURS: [number, number, number][][] = [
  [[200, 60, 60], [240, 140, 90]],
  [[40, 120, 200], [120, 190, 240]],
  [[40, 150, 90], [150, 210, 120]],
  [[150, 80, 180], [210, 150, 230]],
];

function place(n: number, fields: Partial<Place> = {}): Place {
  return {
    id: `00000000-0000-4000-8000-00000000000${n}`,
    position: n,
    subject: `Subject ${n}`,
    title: `Example landmark number ${n}, seen from the river at dusk`,
    site: `site${n}.example.test`,
    link: `https://site${n}.example.test/page`,
    status: 'ok',
    width: 400,
    height: 300,
    ...fields,
  };
}

async function stubConversation(page: Page, places: Place[], missing: string[] = []): Promise<string[]> {
  const requested: string[] = [];
  page.on('request', (req) => requested.push(req.url()));
  const now = new Date().toISOString();
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) =>
    route.fulfill({
      json: [
        { role: 'user', content: 'Show me the Eiffel Tower, Notre-Dame and the Louvre.', timestamp: now },
        {
          role: 'assistant',
          content: 'Here they are, in the order you named them: the tower, the cathedral, the museum.',
          timestamp: now,
          trace_id: TRACE,
          turn_summary: {
            phases: [],
            tools: [{ name: 'show_pictures', status: 'completed' }],
            terminal_state: 'completed',
          },
        },
      ],
    }),
  );
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}`, (route) =>
    route.fulfill({ status: 404, body: 'not found' }),
  );
  await page.route(`${BACKEND}/chat/stream`, (route) => route.fulfill({ status: 200, body: '' }));
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/pictures*`, (route) =>
    route.fulfill({ json: places }),
  );
  await page.route(`${BACKEND}/api/v1/pictures/*`, (route) => {
    const id = route.request().url().split('/').pop() ?? '';
    const n = Number(id.slice(-1));
    if (missing.includes(id)) return route.fulfill({ status: 404, body: 'not found' });
    const [a, b] = COLOURS[(n - 1) % COLOURS.length];
    return route.fulfill({ status: 200, contentType: 'image/webp', body: png(400, 300, a, b) });
  });
  return requested;
}

async function noHorizontalScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
}

test.describe('Pictures under an answer (FRE-2006)', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });

  for (const scheme of ['light', 'dark'] as const) {
    test(`a labeled row, a tap, a swipe and a link in ${scheme} mode`, async ({ page }) => {
      mkdirSync(SHOT_DIR, { recursive: true });
      await page.emulateMedia({ colorScheme: scheme });
      const requested = await stubConversation(page, [
        place(1),
        place(2),
        place(3, { status: 'failed', width: null, height: null }),
        place(4),
      ]);
      await stubWebSocket(page);
      await page.goto(CHAT_URL);

      const row = page.getByTestId('message-pictures');
      await row.waitFor();
      await expect(page.getByTestId('picture-place')).toHaveCount(4);
      await expect(row.locator('img')).toHaveCount(3);

      // Title, site and a link under each place, in the order named.
      const first = page.getByTestId('picture-place').first();
      await expect(first).toContainText('Example landmark number 1');
      await expect(first).toContainText('site1.example.test');
      await expect(first.getByRole('link', { name: 'Open page' })).toHaveAttribute('href', 'https://site1.example.test/page');
      await expect(first.getByRole('link', { name: 'Open page' })).toHaveAttribute('rel', 'noopener noreferrer');

      // The place with no picture is a box with its title and link, not a broken image.
      const failed = page.getByTestId('picture-place').nth(2);
      await expect(failed.getByTestId('picture-placeholder')).toContainText('Picture not available');
      await expect(failed).toContainText('Example landmark number 3');
      await expect(failed.getByRole('link', { name: 'Open page' })).toBeVisible();

      // Every image is an object URL, and the page contacted only the gateway and itself.
      const sources = await row.locator('img').evaluateAll((imgs) => imgs.map((i) => (i as HTMLImageElement).src));
      expect(sources.every((s) => s.startsWith('blob:'))).toBe(true);
      const origins = new Set(requested.filter((u) => !u.startsWith('blob:') && !u.startsWith('data:')).map((u) => new URL(u).origin));
      for (const origin of origins) expect(['http://localhost:9000', page.url().split('/c/')[0]]).toContain(origin);
      expect(requested.some((u) => u.includes('example.test'))).toBe(false);

      await noHorizontalScroll(page);
      await row.scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${SHOT_DIR}/row-${scheme}.png` });

      // A tap opens the picture large (44 px targets).
      await first.getByRole('button', { name: /open picture/i }).tap();
      const box = page.getByTestId('picture-lightbox');
      await expect(box).toBeVisible();
      await expect(box).toContainText('1 / 3');
      for (const name of [/close picture/i, /next picture/i]) {
        const b = await box.getByRole('button', { name }).boundingBox();
        expect(b!.width).toBeGreaterThanOrEqual(44);
        expect(b!.height).toBeGreaterThanOrEqual(44);
      }
      const large = await page.getByTestId('picture-large').boundingBox();
      expect(large!.width).toBeGreaterThan(300);
      await page.screenshot({ path: `${SHOT_DIR}/large-${scheme}.png` });

      // A swipe with the pointer goes to the next picture and back. The failed place is skipped.
      const area = page.getByTestId('picture-swipe-area');
      const a = (await area.boundingBox())!;
      const y = a.y + a.height / 2;
      await page.mouse.move(a.x + 300, y);
      await page.mouse.down();
      await page.mouse.move(a.x + 200, y, { steps: 5 });
      await page.mouse.move(a.x + 80, y, { steps: 5 });
      await page.mouse.up();
      await expect(box).toContainText('2 / 3');
      await page.mouse.move(a.x + 80, y);
      await page.mouse.down();
      await page.mouse.move(a.x + 320, y, { steps: 8 });
      await page.mouse.up();
      await expect(box).toContainText('1 / 3');
      await page.getByRole('button', { name: /next picture/i }).click();
      await page.getByRole('button', { name: /next picture/i }).click();
      await expect(box).toContainText('Example landmark number 4');
      await expect(box.getByRole('link', { name: 'Open page' })).toHaveAttribute('href', 'https://site4.example.test/page');
      await page.screenshot({ path: `${SHOT_DIR}/swipe-${scheme}.png` });

      await page.getByRole('button', { name: /close picture/i }).click();
      await expect(box).toHaveCount(0);
      await noHorizontalScroll(page);
    });
  }

  test('a picture that the server no longer holds leaves its place with title and link', async ({ page }) => {
    mkdirSync(SHOT_DIR, { recursive: true });
    const places = [place(1), place(2)];
    await stubConversation(page, places, [places[0].id]);
    await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await page.getByTestId('message-pictures').waitFor();
    const first = page.getByTestId('picture-place').first();
    await expect(first.getByTestId('picture-placeholder')).toContainText('Picture not available');
    await expect(first).toContainText('Example landmark number 1');
    await expect(first.getByRole('link', { name: 'Open page' })).toBeVisible();
    await expect(page.getByTestId('message-pictures').locator('img')).toHaveCount(1);
  });

  test('after the retention the answer shows one line and nothing of the search result', async ({ page }) => {
    await stubConversation(page, [
      place(1, { status: 'expired', title: '', site: '', link: '', subject: '', width: null, height: null }),
    ]);
    await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await expect(page.getByTestId('pictures-expired')).toHaveText('Pictures expired. Ask again to see them.');
    await expect(page.getByTestId('message-pictures')).toHaveCount(0);
    await noHorizontalScroll(page);
  });

  test('another user sees the answer with no row of pictures', async ({ page }) => {
    await stubConversation(page, []);
    await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await page.getByText('Here they are, in the order you named them', { exact: false }).waitFor();
    await expect(page.getByTestId('message-pictures')).toHaveCount(0);
  });
});
