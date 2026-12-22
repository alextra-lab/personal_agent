/**
 * Guards the FRE-1935 security patch of the PWA lock file.
 *
 * `npm audit` does not report the `next` and `undici` advisories (they are not in
 * the global advisory database), so the CI audit passes on vulnerable versions.
 * This test reads the resolved versions from `package-lock.json` instead. Each
 * floor is the first version that holds the fixes. Raise a floor when a newer
 * advisory lands. Stay on the major line named here.
 */

import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, it, expect } from 'vitest';

// vitest runs from the seshat-pwa project root.
const lock = JSON.parse(
  readFileSync(path.resolve(process.cwd(), 'package-lock.json'), 'utf8'),
) as { packages: Record<string, { version?: string }> };

function resolved(name: string): number[] {
  const version = lock.packages[`node_modules/${name}`]?.version;
  expect(version, `${name} is missing from the lock file`).toBeDefined();
  return (version as string).split('.').map(Number);
}

function atLeast(actual: number[], floor: number[]): boolean {
  for (let i = 0; i < floor.length; i += 1) {
    if (actual[i] !== floor[i]) return actual[i] > floor[i];
  }
  return true;
}

describe('FRE-1935 — the lock file resolves the patched versions', () => {
  it.each([
    // name, major line, first fixed version
    ['next', 15, [15, 5, 31]],
    ['undici', 7, [7, 30, 5]],
    ['highlight.js', 11, [11, 13, 0]],
  ] as const)('%s stays on major %i and is at least %j', (name, major, floor) => {
    const actual = resolved(name);
    expect(actual[0]).toBe(major);
    expect(atLeast(actual, [...floor])).toBe(true);
  });
});
