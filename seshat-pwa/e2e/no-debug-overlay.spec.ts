/**
 * Playwright e2e test for the removal of the FRE-1269 safe-area diagnostic
 * overlay (FRE-1274). Both of its old triggers, `?debug=safearea` and five
 * taps on the header title, must now do nothing. The overlay also used to
 * set inline `overflow` and `height` styles on <html> and <body> while its
 * keyboard-pan toggle was on. Those styles must stay unset.
 */

import { test, expect, type Page } from '@playwright/test';
import { TEST_SESSION, stubRest, stubWebSocket } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;

/** The overlay and its keyboard-pan toggle must be absent, and <html>/<body> must carry no inline style. */
async function expectNoDiagnosticUi(page: Page): Promise<void> {
  await expect(page.getByTestId('safe-area-debug-overlay')).toHaveCount(0);
  await expect(page.getByTestId('safe-area-keyboard-fix-toggle')).toHaveCount(0);
  const inlineStyles = await page.evaluate(() => [
    document.documentElement.getAttribute('style'),
    document.body.getAttribute('style'),
  ]);
  expect(inlineStyles).toEqual([null, null]);
}

test.describe('safe-area diagnostic overlay is gone (FRE-1274)', () => {
  test('?debug=safearea shows nothing', async ({ page }) => {
    await stubRest(page);
    await stubWebSocket(page);
    await page.goto(`${CHAT_URL}?debug=safearea`);
    await page.getByTestId('header-title').waitFor();

    await expectNoDiagnosticUi(page);
  });

  test('five taps on the header title show nothing', async ({ page }) => {
    await stubRest(page);
    await stubWebSocket(page);
    await page.goto(CHAT_URL);

    const title = page.getByTestId('header-title');
    await title.waitFor();
    for (let i = 0; i < 5; i++) {
      await title.click();
    }

    await expectNoDiagnosticUi(page);
  });
});
