/**
 * FRE-2004, stage 2: the text of an outline is never stored in the browser.
 *
 * - No outline source writes to localStorage, sessionStorage, IndexedDB or the Cache API.
 * - The service worker lets every `/api/` request pass, so it never caches an outline answer.
 * - The pages of the outline hold no text of an outline in their HTML, because they render on the client.
 */

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

const __dirname = dirname(fileURLToPath(import.meta.url));
const SRC = resolve(__dirname, '..');

const OUTLINE_SOURCES = [
  'lib/outlines.ts',
  'hooks/useKeyboardInset.ts',
  'components/OutlinesView.tsx',
  'components/OutlineView.tsx',
  'components/OutlineEntryEditor.tsx',
  'components/OutlineHistory.tsx',
  'components/OutlinesNavLink.tsx',
  'app/outlines/page.tsx',
  'app/outlines/[outlineId]/page.tsx',
];

const STORAGE = /\b(localStorage|sessionStorage|indexedDB|caches\s*\.|document\.cookie|navigator\.storage)\b/;

/** The code of a file, without its comments (a comment may name what the code must not use). */
function code(file: string): string {
  return readFileSync(resolve(SRC, file), 'utf-8')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '');
}

describe('no local copy of an outline', () => {
  it.each(OUTLINE_SOURCES)('%s does not use browser storage', (file) => {
    expect(code(file)).not.toMatch(STORAGE);
  });

  it('the guard itself finds what it looks for', () => {
    expect('localStorage.setItem("a", b)').toMatch(STORAGE);
    expect('await caches.open("x")').toMatch(STORAGE);
  });

  it('the service worker does not touch /api/, where the outline answers come from', () => {
    const sw = readFileSync(resolve(SRC, '..', 'public', 'sw.js'), 'utf-8');
    expect(sw).toMatch(/url\.pathname\.startsWith\('\/api\/'\)\s*\)\s*\{\s*return;/);
  });

  it('every outline request is no-store', () => {
    const source = readFileSync(resolve(SRC, 'lib/outlines.ts'), 'utf-8');
    expect((source.match(/fetch\(/g) ?? []).length).toBe((source.match(/cache: 'no-store'/g) ?? []).length);
  });
});
