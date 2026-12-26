/**
 * Playwright e2e for the living outline page at 390 x 844, the size of an iPhone (FRE-2004, stage 2).
 *
 * Runs against the production bundle (see playwright.config.ts). The backend is mocked with page.route(), in
 * the shapes of src/personal_agent/service/outline_router.py. Invented data only.
 *
 * What it proves, which jsdom cannot: no horizontal scroll, touch targets of 44 px or more, two statements side
 * by side on a narrow screen, an action bar and a field that stay on the screen when the keyboard takes room,
 * and no copy of the text in the browser (storage and Cache API).
 */

import { test, expect, type Page, type Route } from '@playwright/test';
import { TEST_SESSION, stubRest, stubWebSocket } from './helpers';

const BACKEND = 'http://localhost:9000';
const OUTLINE_ID = '11111111-1111-4111-8111-111111111111';
const SECRET = 'Plum bread at Exampleton';

interface Entry {
  id: string;
  n: number;
  kind: 'entry' | 'question' | 'contradiction';
  section: string;
  position: number;
  title: string;
  text: string;
  when_text: string;
  when_from: string | null;
  when_to: string | null;
  people: string[];
  places: string[];
  certainty: 'sure' | 'to_check';
  state: 'active' | 'retired' | 'resolved';
  links: number[];
  version: number;
  created_at: string;
  updated_at: string;
}

function entry(n: number, fields: Partial<Entry> = {}): Entry {
  return {
    id: `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`,
    n,
    kind: 'entry',
    section: 'Childhood',
    position: n,
    title: `Entry ${n}`,
    text: '',
    when_text: '',
    when_from: null,
    when_to: null,
    people: [],
    places: [],
    certainty: 'sure',
    state: 'active',
    links: [],
    version: 1,
    created_at: '2026-01-01T10:00:00Z',
    updated_at: '2026-01-01T10:00:00Z',
    ...fields,
  };
}

const LONG = 'A very long invented sentence about the harbour and the bread and the winter that went on and on. '.repeat(4);

function entries(): Entry[] {
  return [
    entry(1, { title: SECRET, text: LONG, when_text: 'about 1987', certainty: 'to_check', people: ['Aunt Ada'] }),
    entry(2, { title: 'A_very_long_unbroken_title_without_any_space_to_test_that_nothing_scrolls_sideways_on_a_phone', section: 'Childhood' }),
    entry(3, { title: 'Left school', section: 'School years', when_from: '1994-01-01', when_to: '1994-12-31' }),
    entry(4, { title: 'We married in June', section: 'Family', text: LONG }),
    entry(5, { title: 'We married in September', section: 'Family', text: LONG }),
    entry(6, { kind: 'contradiction', section: '', title: 'Two dates', text: 'The two dates differ.', links: [4, 5] }),
    entry(7, { kind: 'question', section: '', title: 'Who came?', text: 'Who came to the wedding?' }),
  ];
}

interface Mock {
  list: unknown[];
  whole: { outline: unknown; sections: string[]; entries: Entry[]; possible: { a: number; b: number }[] };
  posts: unknown[];
  staleOnce: boolean;
}

async function stubOutlines(page: Page, enabled = true): Promise<Mock> {
  const all = entries();
  const mock: Mock = {
    list: [
      {
        id: OUTLINE_ID,
        title: 'My life',
        visibility: 'private',
        created_at: '2026-01-01T10:00:00Z',
        updated_at: '2026-01-01T10:00:00Z',
        entries: 5,
        open_questions: 1,
        open_contradictions: 1,
      },
    ],
    whole: {
      outline: {
        id: OUTLINE_ID,
        title: 'My life',
        visibility: 'private',
        created_at: '2026-01-01T10:00:00Z',
        updated_at: '2026-01-01T10:00:00Z',
      },
      sections: ['Childhood', 'School years', 'Family'],
      entries: all,
      possible: [],
    },
    posts: [],
    staleOnce: false,
  };
  await page.route(`${BACKEND}/api/outlines`, (route) => route.fulfill({ json: { enabled, outlines: mock.list } }));
  await page.route(`${BACKEND}/api/outlines/${OUTLINE_ID}`, (route) => route.fulfill({ json: mock.whole }));
  await page.route(`${BACKEND}/api/outlines/${OUTLINE_ID}/changes`, async (route: Route) => {
    const body = route.request().postDataJSON() as { ops: Record<string, unknown>[] };
    mock.posts.push(body);
    const op = body.ops[0];
    const target = mock.whole.entries.find((e) => e.n === op.n);
    if (mock.staleOnce && target) {
      mock.staleOnce = false;
      target.title = 'Their title';
      target.version = 2;
      return route.fulfill({
        json: {
          applied: 0,
          refused: 1,
          results: [
            {
              i: 0,
              op: op.op,
              ok: false,
              code: 'stale_version',
              message: 'The entry changed.',
              current: { n: target.n, v: 2, title: 'Their title', text: 'Saved text.', when: 'about 1990' },
            },
          ],
        },
      });
    }
    if (op.op === 'add') {
      mock.whole.entries.push(entry(20, { title: String(op.title), section: String(op.section) }));
    }
    return route.fulfill({
      json: { applied: 1, refused: 0, results: [{ i: 0, op: op.op, ok: true, n: 20, v: 1, changed: [], line: 'done' }] },
    });
  });
  await page.route(`${BACKEND}/api/outlines/${OUTLINE_ID}/export?format=md`, (route) =>
    route.fulfill({ body: '# My life\n', contentType: 'text/markdown' }),
  );
  return mock;
}

async function noSideways(page: Page): Promise<void> {
  const widths = await page.evaluate(() => ({
    doc: document.documentElement.scrollWidth,
    body: document.body.scrollWidth,
    inner: window.innerWidth,
  }));
  expect(widths.doc).toBeLessThanOrEqual(widths.inner);
  expect(widths.body).toBeLessThanOrEqual(widths.inner);
}

/** The visible controls that are smaller than 44 px in height, or have no room to tap. */
async function smallTargets(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const found: string[] = [];
    const nodes = document.querySelectorAll<HTMLElement>('button, a[href], [role="tab"], input:not([type="checkbox"]), textarea');
    nodes.forEach((el) => {
      const box = el.getBoundingClientRect();
      if (box.width === 0 || box.height === 0) return;
      if (el.closest('[aria-hidden="true"]')) return;
      if (box.height < 43.5 || (el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA' && box.width < 43.5)) {
        found.push(`${el.tagName} "${(el.textContent || el.getAttribute('aria-label') || '').trim().slice(0, 30)}" ${Math.round(box.width)}x${Math.round(box.height)}`);
      }
    });
    return found;
  });
}

test.describe('Outlines at 390 x 844 (FRE-2004)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('the list opens one outline, and neither page scrolls sideways', async ({ page }) => {
    await stubOutlines(page);
    await page.goto('/outlines');
    await expect(page.getByText('My life')).toBeVisible();
    await expect(page.getByText('5 entries · 1 open question · 1 contradiction')).toBeVisible();
    await noSideways(page);
    expect(await smallTargets(page)).toEqual([]);
    await page.getByRole('link', { name: /My life/ }).click();
    await expect(page).toHaveURL(new RegExp(`/outlines/${OUTLINE_ID}$`));
    await expect(page.getByRole('button', { name: /Childhood/ })).toHaveAttribute('aria-expanded', 'true');
    await noSideways(page);
  });

  test('sections open and close, entries show the date and the To check mark, and every target is large', async ({ page }) => {
    await stubOutlines(page);
    await page.goto(`/outlines/${OUTLINE_ID}`);
    await expect(page.getByText(SECRET)).toBeVisible();
    await expect(page.getByText('To check')).toBeVisible();
    await expect(page.getByText('about 1987')).toBeVisible();
    await page.getByRole('button', { name: SECRET }).click();
    await expect(page.getByText('Aunt Ada')).toBeVisible();
    await noSideways(page);
    expect(await smallTargets(page)).toEqual([]);
    const school = page.getByRole('button', { name: /School years/ });
    await expect(page.getByText('Left school')).toBeHidden();
    await school.click();
    await expect(page.getByText('Left school')).toBeVisible();
    await page.getByRole('button', { name: /Childhood/ }).click();
    await expect(page.getByText(SECRET)).toBeHidden();
    await noSideways(page);
  });

  test('two statements of a contradiction stand side by side, inside the screen', async ({ page }) => {
    const mock = await stubOutlines(page);
    await page.goto(`/outlines/${OUTLINE_ID}`);
    await page.getByRole('tab', { name: 'Open (2)' }).click();
    const a = page.getByTestId('side-4');
    const b = page.getByTestId('side-5');
    await expect(a).toBeVisible();
    const boxA = (await a.boundingBox())!;
    const boxB = (await b.boundingBox())!;
    expect(Math.abs(boxA.y - boxB.y)).toBeLessThan(2);
    expect(boxB.x).toBeGreaterThan(boxA.x + boxA.width - 1);
    expect(boxB.x + boxB.width).toBeLessThanOrEqual(390);
    expect(boxA.x).toBeGreaterThanOrEqual(0);
    await noSideways(page);
    expect(await smallTargets(page)).toEqual([]);
    await a.getByRole('button', { name: 'This one is right' }).click();
    await expect.poll(() => mock.posts.length).toBe(1);
    const ops = (mock.posts[0] as { ops: { op: string }[] }).ops;
    expect(ops.map((o) => o.op)).toEqual(['resolve', 'retire']);
  });

  test('a possible contradiction shows both statements side by side and two large answers', async ({ page }) => {
    const mock = await stubOutlines(page);
    mock.whole.entries.push(
      entry(8, { title: 'Moved to Brookfield in 1988', section: 'Family', text: LONG }),
      entry(9, { title: 'Moved to Brookfield in 1990', section: 'Family', text: LONG }),
    );
    mock.whole.possible = [{ a: 8, b: 9 }];
    await page.goto(`/outlines/${OUTLINE_ID}`);
    await page.getByRole('tab', { name: 'Open (3)' }).click();
    const card = page.getByTestId('possible-8-9');
    await expect(card).toBeVisible();
    const boxA = (await card.getByTestId('side-8').boundingBox())!;
    const boxB = (await card.getByTestId('side-9').boundingBox())!;
    expect(Math.abs(boxA.y - boxB.y)).toBeLessThan(2);
    expect(boxB.x + boxB.width).toBeLessThanOrEqual(390);
    await noSideways(page);
    expect(await smallTargets(page)).toEqual([]);
    await card.getByRole('button', { name: 'Both can be true' }).click();
    await expect.poll(() => mock.posts.length).toBe(1);
    const op = (mock.posts[0] as { ops: Record<string, unknown>[] }).ops[0];
    expect([op.op, op.a, op.b, op.note]).toEqual(['contradict', 8, 9, 'Both can be true.']);
  });

  test('the editor keeps its fields and its action bar on the screen when the keyboard takes room', async ({ page }) => {
    await stubOutlines(page);
    await page.goto(`/outlines/${OUTLINE_ID}`);
    await page.getByRole('button', { name: 'Add entry' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add an entry' });
    await expect(dialog).toBeVisible();
    await noSideways(page);
    expect(await smallTargets(page)).toEqual([]);
    // A keyboard of about 336 px takes the room: the screen is 508 px high.
    await page.setViewportSize({ width: 390, height: 508 });
    const last = dialog.getByLabel('Places');
    await last.focus();
    await page.waitForTimeout(500);
    const field = (await last.boundingBox())!;
    expect(field.y).toBeGreaterThanOrEqual(0);
    expect(field.y + field.height).toBeLessThanOrEqual(508);
    const save = (await dialog.getByRole('button', { name: 'Save' }).boundingBox())!;
    expect(save.y + save.height).toBeLessThanOrEqual(508);
    expect(field.y + field.height).toBeLessThanOrEqual(save.y);
    await noSideways(page);
  });

  test('a stale version shows both texts side by side and lets the person choose', async ({ page }) => {
    const mock = await stubOutlines(page);
    await page.goto(`/outlines/${OUTLINE_ID}`);
    await page.getByRole('button', { name: SECRET }).click();
    await page.getByTestId('entry-1').getByRole('button', { name: 'Edit' }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit the entry' });
    await dialog.getByLabel('Title').fill('My own title');
    mock.staleOnce = true;
    await dialog.getByRole('button', { name: 'Save' }).click();
    const mine = page.getByTestId('conflict-mine');
    const saved = page.getByTestId('conflict-saved');
    await expect(mine).toContainText('My own title');
    await expect(saved).toContainText('Their title');
    const boxMine = (await mine.boundingBox())!;
    const boxSaved = (await saved.boundingBox())!;
    expect(Math.abs(boxMine.y - boxSaved.y)).toBeLessThan(2);
    expect(boxSaved.x).toBeGreaterThan(boxMine.x);
    expect(boxSaved.x + boxSaved.width).toBeLessThanOrEqual(390);
    await expect(page.getByRole('button', { name: 'Keep mine' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Use the saved one' })).toBeVisible();
    await noSideways(page);
  });

  test('the export is a file download', async ({ page }) => {
    await stubOutlines(page);
    await page.goto(`/outlines/${OUTLINE_ID}`);
    const download = page.waitForEvent('download');
    await page.getByRole('button', { name: 'Export' }).click();
    expect((await download).suggestedFilename()).toBe('My-life.md');
  });

  test('an entry with markup shows as text: no element, no script, no dialog', async ({ page }) => {
    const mock = await stubOutlines(page);
    const hostile = '<img src=x onerror="window.__outlineHit = 1"> and <script>window.__outlineHit = 2</script>';
    mock.whole.entries = [entry(1, { title: hostile, text: `${hostile}\n# not a heading`, section: 'Childhood' })];
    const dialogs: string[] = [];
    page.on('dialog', (dialog) => {
      dialogs.push(dialog.message());
      void dialog.dismiss();
    });
    await page.goto(`/outlines/${OUTLINE_ID}`);
    await page.getByRole('button', { name: /<img src=x/ }).click();
    const panel = page.getByTestId('entry-1');
    await expect(panel).toContainText('<img src=x onerror="window.__outlineHit = 1">');
    await expect(panel).toContainText('# not a heading');
    expect(await page.locator('main img, main script, [data-testid="entry-1"] h1').count()).toBe(0);
    expect(await page.evaluate(() => (window as unknown as { __outlineHit?: number }).__outlineHit)).toBeUndefined();
    expect(dialogs).toEqual([]);
  });

  test('the browser keeps no copy of the text: no storage, no cache entry', async ({ page }) => {
    await stubOutlines(page);
    await page.goto(`/outlines/${OUTLINE_ID}`);
    await page.getByRole('button', { name: SECRET }).click();
    await page.getByRole('button', { name: 'Add entry' }).click();
    await page.getByRole('dialog').getByLabel('Title').fill('A private line');
    const kept = await page.evaluate(async () => {
      const storage = JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage });
      const urls: string[] = [];
      for (const name of await caches.keys()) {
        const cache = await caches.open(name);
        for (const request of await cache.keys()) urls.push(request.url);
      }
      return { storage, urls };
    });
    expect(kept.storage).not.toContain('Plum');
    expect(kept.storage).not.toContain('private line');
    expect(kept.urls.filter((u) => u.includes('/api/outlines'))).toEqual([]);
  });
});

test.describe('The Outlines link of the drawer (FRE-2004)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('shows when the server says outlines are on, and not when they are off', async ({ page }) => {
    await stubRest(page);
    await stubWebSocket(page);
    await page.route(`${BACKEND}/api/v1/sessions?*`, (route) => route.fulfill({ json: [] }));
    await stubOutlines(page, true);
    await page.goto(`/c/${TEST_SESSION}`);
    await page.getByLabel('Open session list').click();
    await expect(page.getByRole('link', { name: /Outlines/ })).toBeVisible();
    await page.unroute(`${BACKEND}/api/outlines`);
    await page.route(`${BACKEND}/api/outlines`, (route) => route.fulfill({ json: { enabled: false, outlines: [] } }));
    await page.reload();
    await page.getByLabel('Open session list').click();
    await expect(page.getByRole('link', { name: /Outlines/ })).toHaveCount(0);
  });
});
