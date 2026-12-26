/**
 * Playwright e2e for the Private / Group control and the fixed mark (FRE-674).
 *
 * Real layout, so the checks that jsdom cannot make live here: the 44 px targets, a header that
 * keeps its height, and a composer that does not move when the control shows (390x844).
 */

import { test, expect, type Page } from '@playwright/test';
import { TEST_SESSION, stubRest, stubWebSocket } from './helpers';

const BACKEND = 'http://localhost:9000';
const CHAT_URL = `/c/${TEST_SESSION}`;
const HINT =
  "Every signed-in user can find what Seshat remembers from this conversation. The conversation itself stays in your list only.";

test.use({ viewport: { width: 390, height: 844 } });

async function existingSession(page: Page, visibility?: string): Promise<void> {
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}`, (route) =>
    route.fulfill({
      json: {
        session_id: TEST_SESSION,
        created_at: '2026-12-01T10:00:00Z',
        last_active_at: '2026-12-01T10:00:00Z',
        mode: 'NORMAL',
        channel: null,
        message_count: 2,
        turn_count: 1,
        title: 'Earlier talk',
        ...(visibility === undefined ? {} : { visibility }),
      },
    }),
  );
}

/** Capture the form bodies of /chat/stream; the answer is 200. */
async function captureChat(page: Page): Promise<URLSearchParams[]> {
  const bodies: URLSearchParams[] = [];
  await page.route(`${BACKEND}/chat/stream`, (route) => {
    bodies.push(new URLSearchParams(route.request().postData() ?? ''));
    return route.fulfill({ status: 200, body: '' });
  });
  return bodies;
}

async function box(page: Page, selector: string) {
  const b = await page.locator(selector).first().boundingBox();
  expect(b).not.toBeNull();
  return b!;
}

test.describe('FRE-674 — the control of a new conversation', () => {
  test('shows Private selected, 44 px targets, and one line only for Group', async ({ page }) => {
    await stubRest(page);
    await stubWebSocket(page);
    await page.goto(CHAT_URL);

    const group = page.getByRole('radio', { name: 'Group' });
    const priv = page.getByRole('radio', { name: 'Private' });
    await expect(priv).toHaveAttribute('aria-checked', 'true');
    await expect(page.getByTestId('visibility-hint')).toHaveText('');
    for (const radio of [priv, group]) {
      const b = await radio.boundingBox();
      expect(b!.height).toBeGreaterThanOrEqual(44);
      expect(b!.width).toBeGreaterThanOrEqual(44);
    }

    await group.click();
    await expect(page.getByTestId('visibility-hint')).toHaveText(HINT);
    await expect(group).toHaveAttribute('aria-checked', 'true');
    // The hint fits the screen: nothing scrolls sideways.
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
  });

  test('does not push the composer and keeps the height of the header', async ({ page }) => {
    // The same page with an existing conversation (no control) is the reference.
    await stubRest(page);
    await existingSession(page, 'private');
    await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await expect(page.getByTestId('visibility-mark')).toBeVisible();
    const refComposer = await box(page, '[data-testid="composer-container"]');
    const refHeader = await box(page, 'header');

    const fresh = await page.context().newPage();
    await fresh.setViewportSize({ width: 390, height: 844 });
    await stubRest(fresh);
    await stubWebSocket(fresh);
    await fresh.goto(CHAT_URL);
    await expect(fresh.getByRole('radiogroup')).toBeVisible();
    const withControl = await box(fresh, '[data-testid="composer-container"]');
    const header = await box(fresh, 'header');
    expect(withControl.y).toBeCloseTo(refComposer.y, 0);
    expect(withControl.height).toBeCloseTo(refComposer.height, 0);
    expect(header.height).toBeCloseTo(refHeader.height, 0);

    // Group chosen (the hint shows): the composer still stays where it was.
    await fresh.getByRole('radio', { name: 'Group' }).click();
    const withHint = await box(fresh, '[data-testid="composer-container"]');
    expect(withHint.y).toBeCloseTo(refComposer.y, 0);
    // The control sits above the composer, inside the message area.
    const controlBox = await box(fresh, '[data-testid="visibility-control"]');
    expect(controlBox.y + controlBox.height).toBeLessThanOrEqual(withHint.y);

    // The first message: the header keeps its height and shows the mark.
    await captureChat(fresh);
    await fresh.fill('[placeholder="Message Seshat..."]', 'hello');
    await fresh.click('[aria-label="Send message"]');
    await expect(fresh.getByRole('radiogroup')).toHaveCount(0);
    await expect(fresh.getByRole('img', { name: 'Group conversation' })).toBeVisible();
    const after = await box(fresh, 'header');
    expect(after.height).toBeCloseTo(refHeader.height, 0);
  });

  test('the first /chat/stream carries the value', async ({ page }) => {
    await stubRest(page);
    await stubWebSocket(page);
    const bodies = await captureChat(page);
    await page.goto(CHAT_URL);
    await page.getByRole('radio', { name: 'Group' }).click();
    await page.fill('[placeholder="Message Seshat..."]', 'first');
    await page.click('[aria-label="Send message"]');
    await expect.poll(() => bodies.length).toBe(1);
    expect(bodies[0]!.get('visibility')).toBe('group');
  });
});

test.describe('FRE-674 — the fixed mark', () => {
  test('shows Group from the session, after a reload, and no control', async ({ page }) => {
    await stubRest(page);
    await existingSession(page, 'group');
    await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await expect(page.getByRole('img', { name: 'Group conversation' })).toBeVisible();
    await page.reload();
    await expect(page.getByRole('img', { name: 'Group conversation' })).toBeVisible();
    await expect(page.getByRole('radiogroup')).toHaveCount(0);
  });

  test('an old conversation shows Private', async ({ page }) => {
    await stubRest(page);
    await existingSession(page, undefined);
    await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await expect(page.getByRole('img', { name: 'Private conversation' })).toBeVisible();
    await expect(page.getByRole('radiogroup')).toHaveCount(0);
  });
});

test.describe('FRE-674 — a refused send', () => {
  test('shows one clear line with the stored value and gives the text back', async ({ page }) => {
    await stubRest(page);
    await stubWebSocket(page);
    // The other device created the conversation as Group while this page showed the control.
    let refused = false;
    await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}`, (route) =>
      refused
        ? route.fulfill({
            json: { session_id: TEST_SESSION, visibility: 'group', turn_count: 1, message_count: 2 },
          })
        : route.fulfill({ status: 404, body: 'not found' }),
    );
    await page.route(`${BACKEND}/chat/stream`, (route) => {
      refused = true;
      return route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'conversation_visibility_fixed' }),
      });
    });
    await page.goto(CHAT_URL);
    await page.fill('[placeholder="Message Seshat..."]', 'my words');
    await page.click('[aria-label="Send message"]');
    await expect(page.getByTestId('visibility-refusal')).toHaveText(
      'This conversation is already Group. The value is fixed after the first message. Your message was not sent.',
    );
    await expect(page.locator('[placeholder="Message Seshat..."]')).toHaveValue('my words');
  });
});

test.describe('FRE-674 — the conversation list', () => {
  test('shows the group sign for Group only', async ({ page }) => {
    await stubRest(page);
    await stubWebSocket(page);
    await page.route(`${BACKEND}/api/v1/sessions?*`, (route) =>
      route.fulfill({
        json: [
          { session_id: 'g1', title: 'Shared plan', visibility: 'group', turn_count: 2, message_count: 4, mode: 'NORMAL', channel: null, created_at: '2026-12-01T10:00:00Z', last_active_at: '2026-12-01T10:00:00Z' },
          { session_id: 'p1', title: 'My notes', visibility: 'private', turn_count: 1, message_count: 2, mode: 'NORMAL', channel: null, created_at: '2026-12-01T10:00:00Z', last_active_at: '2026-12-01T10:00:00Z' },
        ],
      }),
    );
    await page.goto(CHAT_URL);
    await page.getByLabel('Open session list').click();
    await expect(page.getByRole('button', { name: /Shared plan/ })).toBeVisible();
    await expect(page.getByTestId('session-group-sign')).toHaveCount(1);
    await expect(
      page.getByRole('button', { name: /Shared plan/ }).getByTestId('session-group-sign'),
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: /My notes/ }).getByTestId('session-group-sign'),
    ).toHaveCount(0);
  });
});
