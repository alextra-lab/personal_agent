/**
 * Where the copy of conversations is on (FRE-2025).
 *
 * On by default on iOS devices (iPhone, iPad, iPod, in the installed app and in Safari). Off by
 * default everywhere else. The person can change it in Settings, for this device. The switch is a flag
 * and holds no text, so it lives in `localStorage`. The copy itself does not.
 */

const KEY = 'seshat.offlineCopy.v1';

/** What `navigator` says, reduced to what the check needs. */
export interface DeviceHints {
  userAgent: string;
  platform: string;
  maxTouchPoints: number;
}

/**
 * Whether this is an iOS device.
 *
 * An iPad with the desktop view reports itself as a Mac (`MacIntel`, and no "iPad" in the user agent).
 * It is told from a Mac by its touch points: a Mac has none.
 */
export function isIosDevice(hints: DeviceHints): boolean {
  if (/iPhone|iPad|iPod/.test(hints.userAgent)) return true;
  return hints.platform === 'MacIntel' && hints.maxTouchPoints > 1;
}

function currentHints(): DeviceHints | null {
  if (typeof navigator === 'undefined') return null;
  return {
    userAgent: navigator.userAgent ?? '',
    platform: navigator.platform ?? '',
    maxTouchPoints: navigator.maxTouchPoints ?? 0,
  };
}

/**
 * Whether this device keeps a copy now.
 *
 * @param hints - The device (default: this browser). Tests pass their own.
 * @returns The choice of the person when there is one, else the default of the platform.
 */
export function copyEnabled(hints: DeviceHints | null = currentHints()): boolean {
  try {
    const stored = window.localStorage.getItem(KEY);
    if (stored === 'on') return true;
    if (stored === 'off') return false;
  } catch {
    // No storage: the default of the platform decides.
  }
  return hints !== null && isIosDevice(hints);
}

/** Save the choice of the person for this device. Deleting the copy is the job of the caller. */
export function setCopyEnabled(on: boolean): void {
  try {
    window.localStorage.setItem(KEY, on ? 'on' : 'off');
  } catch {
    // No storage: the choice is not kept.
  }
}
