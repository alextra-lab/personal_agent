/**
 * A mermaid fence renders to a real SVG in the production bundle (FRE-1809).
 *
 * The unit tests stub `mermaid`. This test loads the real library with its real DOMPurify
 * dependency in Chromium, so a bump of DOMPurify that breaks mermaid fails here.
 */
import { test, expect } from '@playwright/test';
import { TEST_SESSION, sendChatMessage, serverSend, stubRest, stubWebSocket } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;

test('a mermaid fence renders an SVG with its node labels', async ({ page }) => {
  await stubRest(page);
  const { wsReady } = await stubWebSocket(page);
  await page.goto(CHAT_URL);
  await page.waitForSelector('[placeholder="Message Seshat..."]');
  await sendChatMessage(page, 'draw a diagram');
  const ws = await wsReady;

  serverSend(ws, {
    type: 'TEXT_DELTA',
    session_id: TEST_SESSION,
    seq: 1,
    data: { text: '```mermaid\nflowchart TD\n  A[Alpha node] --> B[Beta node]\n```' },
  });
  serverSend(ws, { type: 'DONE', session_id: TEST_SESSION, trace_id: 'trace-mmd-render', seq: 2, data: {} });

  const diagram = page.locator('svg', { hasText: 'Alpha node' });
  await expect(diagram).toBeVisible({ timeout: 15_000 });
  await expect(diagram).toContainText('Beta node');
});
