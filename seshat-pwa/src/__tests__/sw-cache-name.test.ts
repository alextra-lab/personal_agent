/**
 * FRE-2025: CACHE_NAME is raised above the value of FRE-2024, so that the installed app drops the old
 * shell. The service worker holds no API and no text.
 */

import { readFileSync } from 'fs';
import path from 'path';
import { describe, it, expect } from 'vitest';

const sw = readFileSync(path.resolve(__dirname, '../../public/sw.js'), 'utf8');

describe('service worker', () => {
  it('raises CACHE_NAME above v94 (FRE-2024)', () => {
    const match = /const CACHE_NAME = 'seshat-v(\d+)-/.exec(sw);
    expect(Number(match?.[1])).toBeGreaterThanOrEqual(95);
  });

  it('raises CACHE_NAME to v100 for the fallback dot (FRE-2048)', () => {
    const match = /const CACHE_NAME = 'seshat-v(\d+)-/.exec(sw);
    expect(Number(match?.[1])).toBeGreaterThanOrEqual(100);
  });

  it('still never touches the API', () => {
    expect(sw).toMatch(/url\.pathname\.startsWith\('\/api\/'\)/);
    expect(sw).toMatch(/url\.pathname\.startsWith\('\/chat'\)/);
  });

  it('keeps only the page of a conversation when asked, never a path of the API', () => {
    expect(sw).toContain("data.type === 'seshat-warm'");
    expect(sw).toContain('/^\\/c\\/[A-Za-z0-9%-]{1,80}$/');
  });
});
