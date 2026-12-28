/**
 * FRE-2025: where the copy is on by default. iOS on, everything else off. An iPad that reports
 * itself as a Mac is told by its touch points.
 */

import { describe, it, expect, beforeEach } from 'vitest';

import { copyEnabled, isIosDevice, setCopyEnabled, type DeviceHints } from '@/lib/copy-policy';

const IPHONE: DeviceHints = {
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148',
  platform: 'iPhone',
  maxTouchPoints: 5,
};
const IPAD_AS_MAC: DeviceHints = {
  userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15',
  platform: 'MacIntel',
  maxTouchPoints: 5,
};
const MAC: DeviceHints = { ...IPAD_AS_MAC, maxTouchPoints: 0 };
const ANDROID: DeviceHints = {
  userAgent: 'Mozilla/5.0 (Linux; Android 15; Pixel) AppleWebKit/537.36 Chrome/130 Mobile Safari/537.36',
  platform: 'Linux armv81',
  maxTouchPoints: 5,
};
const WINDOWS: DeviceHints = { userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130', platform: 'Win32', maxTouchPoints: 0 };

beforeEach(() => localStorage.clear());

describe('isIosDevice', () => {
  it.each([
    ['an iPhone', IPHONE, true],
    ['an iPad that reports itself as a Mac', IPAD_AS_MAC, true],
    ['a Mac with no touch', MAC, false],
    ['an Android phone', ANDROID, false],
    ['a Windows PC', WINDOWS, false],
  ])('%s', (_name, hints, expected) => {
    expect(isIosDevice(hints)).toBe(expected);
  });
});

describe('copyEnabled', () => {
  it('is on by default on iOS devices and off by default on all others', () => {
    expect(copyEnabled(IPHONE)).toBe(true);
    expect(copyEnabled(IPAD_AS_MAC)).toBe(true);
    expect(copyEnabled(MAC)).toBe(false);
    expect(copyEnabled(ANDROID)).toBe(false);
    expect(copyEnabled(WINDOWS)).toBe(false);
  });

  it('follows the choice of the person for this device, both ways', () => {
    setCopyEnabled(false);
    expect(copyEnabled(IPHONE)).toBe(false);
    setCopyEnabled(true);
    expect(copyEnabled(WINDOWS)).toBe(true);
  });

  it('holds no text in localStorage: the flag only', () => {
    setCopyEnabled(true);
    expect(Object.keys(localStorage)).toEqual(['seshat.offlineCopy.v1']);
    expect(localStorage.getItem('seshat.offlineCopy.v1')).toBe('on');
  });
});
