/**
 * Playwright e2e for the notes of a turn (FRE-1953): a text before a tool call stays in its
 * place between the tool steps, live and after a reload. The texts are invented.
 *
 * Set SESHAT_SHOTS_DIR to an absolute path outside the repository to save screenshots of the
 * long turn (phone width, light and dark). Without it the test writes no file.
 */

import { test, expect, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

import { TEST_SESSION, contrastRatio, sendChatMessage, serverSend, stubRest, stubWebSocket } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const SHOTS_DIR = process.env.SESHAT_SHOTS_DIR;

const NOTES = [
  'I will start with the deployment settings, because the error names the proxy.',
  'The proxy settings look right. Next I read the certificate dates.',
  'The certificate ran out on Monday. I will check how the renewal job is set up.',
  'The renewal job has no schedule. I will look at the timer unit for the reason.',
];
const TOOLS = ['read_file', 'read_file', 'run_command', 'read_file', 'run_command'];
const ANSWER =
  'The certificate renewal job never ran, because its timer unit is disabled. Enable the timer and run the renewal once. After that the proxy serves a valid certificate again.';

/** Where each note stands: the number of tool calls that had started before it. */
const TOOLS_BEFORE = [0, 2, 3, 4];

async function frames(page: Page, ws: Parameters<typeof serverSend>[0]): Promise<void> {
  let seq = 0;
  const send = (type: string, data: object) =>
    serverSend(ws, { type, seq: ++seq, session_id: TEST_SESSION, data });
  let started = 0;
  for (let i = 0; i < NOTES.length; i++) {
    send('TEXT_DELTA', { text: NOTES[i] });
    send('TEXT_NOTE', { text: NOTES[i], tools_before: TOOLS_BEFORE[i] });
    send('TEXT_SNAPSHOT', { text: '' });
    while (started < (TOOLS_BEFORE[i + 1] ?? TOOLS.length)) {
      const id = `c${started}`;
      send('TOOL_CALL_START', { tool_name: TOOLS[started], tool_call_id: id });
      send('TOOL_CALL_END', { tool_name: TOOLS[started], tool_call_id: id, result: '' });
      started++;
    }
  }
  send('TEXT_DELTA', { text: ANSWER });
  serverSend(ws, { type: 'DONE', seq: null, session_id: TEST_SESSION, trace_id: 'trace-notes' });
  await page.waitForTimeout(0);
}

const storedHistory = () => [
  { role: 'user', content: 'The proxy shows a certificate error. Why?', timestamp: '2026-12-23T10:00:00+00:00' },
  {
    role: 'assistant',
    content: ANSWER,
    timestamp: '2026-12-23T10:02:00+00:00',
    trace_id: 'trace-notes',
    notes: NOTES.map((text, i) => ({ text, tools_before: TOOLS_BEFORE[i] })),
    turn_summary: {
      phases: [],
      tools: TOOLS.map((name) => ({ name, status: 'completed', error_code: null, error_message: null })),
      terminal_state: 'completed',
    },
  },
];

async function trail(page: Page): Promise<string[]> {
  return page.getByTestId('turn-notes').locator('> *').evaluateAll((els) =>
    els.map((el) =>
      el.getAttribute('data-testid') === 'turn-note'
        ? `note:${el.textContent}`
        : `tools:${Array.from(el.querySelectorAll('[data-testid="note-tool-name"]')).map((n) => n.textContent).join(',')}`,
    ),
  );
}

const EXPECTED_TRAIL = [
  `note:${NOTES[0]}`,
  'tools:read_file,read_file',
  `note:${NOTES[1]}`,
  'tools:run_command',
  `note:${NOTES[2]}`,
  'tools:read_file',
  `note:${NOTES[3]}`,
  'tools:run_command',
];

test.describe('Notes of a turn (FRE-1953)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  for (const scheme of ['light', 'dark'] as const) {
    test(`a long turn keeps its notes in place, live and after a reload (${scheme})`, async ({ page }) => {
      await page.emulateMedia({ colorScheme: scheme });
      await stubRest(page);
      const { wsReady } = await stubWebSocket(page);
      await page.goto(CHAT_URL);
      await page.waitForSelector('[placeholder="Message Seshat..."]');

      await sendChatMessage(page, 'The proxy shows a certificate error. Why?');
      const ws = await wsReady;
      await frames(page, ws);

      // Live: note, tool steps, note, tool steps, answer.
      await expect(page.getByText(ANSWER)).toBeVisible();
      expect(await trail(page)).toEqual(EXPECTED_TRAIL);
      await expect(page.locator('details').filter({ hasText: NOTES[0] })).toHaveCount(0);

      // A note is readable: its text has the contrast of body text against the page.
      const note = page.getByTestId('turn-note').first().locator('p').first();
      const [noteColor, pageBg, answerColor] = await Promise.all([
        note.evaluate((el) => getComputedStyle(el).color),
        page.evaluate(() => getComputedStyle(document.body).backgroundColor),
        page.getByText(ANSWER).evaluate((el) => getComputedStyle(el).color),
      ]);
      expect(contrastRatio(noteColor, pageBg)).toBeGreaterThanOrEqual(4.5);
      expect(noteColor).not.toBe(answerColor); // a little quieter than the answer

      if (SHOTS_DIR) {
        mkdirSync(SHOTS_DIR, { recursive: true, mode: 0o700 });
        await page.screenshot({ path: join(SHOTS_DIR, `long-turn-live-${scheme}.png`), fullPage: false });
      }

      // After a reload and on a second device: the stored message gives the same trail.
      await page.unrouteAll();
      await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) =>
        route.fulfill({ json: storedHistory() }),
      );
      await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}`, (route) =>
        route.fulfill({ status: 404, body: 'not found' }),
      );
      await stubWebSocket(page);
      await page.reload();
      await expect(page.getByText(ANSWER)).toBeVisible();
      expect(await trail(page)).toEqual(EXPECTED_TRAIL);

      if (SHOTS_DIR) {
        await page.screenshot({ path: join(SHOTS_DIR, `long-turn-reload-${scheme}.png`), fullPage: false });
      }
    });
  }
});
