/**
 * Tests for the place fields of a chat request (FRE-1883).
 *
 * Criterion 1: every request carries the browser time zone.
 * Criterion 2: with consent on, the request carries a position from a fix younger than
 * ten minutes; with consent off, never; a consent change during a pending read cancels it.
 */

import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

import { sendChatMessage } from '@/lib/agui-client';
import {
  TURN_POSITION_MAX_AGE_MS,
  TURN_POSITION_TIMEOUT_MS,
  collectTurnPlace,
  resetTurnPlaceForTests,
  setLocationConsentKnown,
} from '@/lib/turn-place';

const NOW = new Date('2026-12-19T18:00:00Z').getTime();

function fix(lat: number, lon: number, timestamp = NOW) {
  return { coords: { latitude: lat, longitude: lon, accuracy: 25 }, timestamp };
}

function stubGeolocation(impl: (ok: (p: unknown) => void, err: (e: unknown) => void) => void) {
  const getCurrentPosition = vi.fn(
    (ok: (p: unknown) => void, err: (e: unknown) => void, _options?: PositionOptions) =>
      impl(ok, err),
  );
  vi.stubGlobal('navigator', { geolocation: { getCurrentPosition } });
  return getCurrentPosition;
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  resetTurnPlaceForTests();
  vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(
    () => ({ resolvedOptions: () => ({ timeZone: 'America/New_York' }) }) as Intl.DateTimeFormat,
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('collectTurnPlace', () => {
  it('always sends the browser time zone, and reads no device when consent is off', async () => {
    const read = vi.fn().mockResolvedValue(false);
    const geo = stubGeolocation(() => undefined);

    const out = await collectTurnPlace(read);

    expect(out.clientTimezone).toBe('America/New_York');
    expect(out.clientPosition).toBeUndefined();
    expect(geo).not.toHaveBeenCalled();
  });

  it('never reads the device with consent off', async () => {
    setLocationConsentKnown(false);
    const geo = stubGeolocation((ok) => ok(fix(40.7, -74.0)));

    const out = await collectTurnPlace(vi.fn().mockResolvedValue(true));

    expect(out.clientPosition).toBeUndefined();
    expect(geo).not.toHaveBeenCalled();
  });

  it('asks the server for consent when unknown, and treats a failure as off', async () => {
    const geo = stubGeolocation((ok) => ok(fix(40.7, -74.0)));

    const out = await collectTurnPlace(vi.fn().mockRejectedValue(new Error('offline')));

    expect(out.clientPosition).toBeUndefined();
    expect(geo).not.toHaveBeenCalled();
  });

  it('sends the position with consent on, as JSON with accuracy and capture time', async () => {
    setLocationConsentKnown(true);
    const geo = stubGeolocation((ok) => ok(fix(40.7128, -74.006)));

    const out = await collectTurnPlace(vi.fn());

    expect(JSON.parse(out.clientPosition as string)).toEqual({
      latitude: 40.7128,
      longitude: -74.006,
      accuracy_m: 25,
      captured_at: '2026-12-19T18:00:00.000Z',
    });
    // A cached device position is allowed, so the turn does not wait for the GPS.
    expect(geo.mock.calls[0][2]).toMatchObject({ maximumAge: TURN_POSITION_MAX_AGE_MS });
  });

  it('reuses a fix younger than ten minutes without a second device read', async () => {
    setLocationConsentKnown(true);
    const geo = stubGeolocation((ok) => ok(fix(40.7, -74.0)));

    await collectTurnPlace(vi.fn());
    vi.setSystemTime(NOW + 9 * 60 * 1000);
    const second = await collectTurnPlace(vi.fn());

    expect(geo).toHaveBeenCalledTimes(1);
    expect(second.clientPosition).toBeDefined();
  });

  it('reads the device again once the fix is ten minutes old', async () => {
    setLocationConsentKnown(true);
    const geo = stubGeolocation((ok) => ok(fix(40.7, -74.0)));

    await collectTurnPlace(vi.fn());
    vi.setSystemTime(NOW + 11 * 60 * 1000);
    await collectTurnPlace(vi.fn().mockResolvedValue(true));

    expect(geo).toHaveBeenCalledTimes(2);
  });

  it('goes without a position when the device denies or times out', async () => {
    setLocationConsentKnown(true);
    stubGeolocation((_ok, err) => err({ code: 1 }));

    const out = await collectTurnPlace(vi.fn());

    expect(out.clientTimezone).toBe('America/New_York');
    expect(out.clientPosition).toBeUndefined();
  });

  it('drops a position when consent is withdrawn while the device acquires the fix', async () => {
    setLocationConsentKnown(true);
    let finish: (p: unknown) => void = () => undefined;
    stubGeolocation((ok) => {
      finish = ok;
    });

    const pending = collectTurnPlace(vi.fn());
    setLocationConsentKnown(false); // the generation guard
    finish(fix(40.7, -74.0));
    const out = await pending;

    expect(out.clientPosition).toBeUndefined();
  });

  it('does not wait for a device that never answers (a permission prompt)', async () => {
    setLocationConsentKnown(true);
    stubGeolocation(() => undefined); // never calls back

    const pending = collectTurnPlace(vi.fn());
    await vi.advanceTimersByTimeAsync(TURN_POSITION_TIMEOUT_MS);
    const out = await pending;

    expect(out.clientTimezone).toBe('America/New_York');
    expect(out.clientPosition).toBeUndefined();
  });

  it('keeps a late fix for the next turn', async () => {
    setLocationConsentKnown(true);
    let finish: (p: unknown) => void = () => undefined;
    const geo = stubGeolocation((ok) => {
      finish = ok;
    });

    const first = collectTurnPlace(vi.fn());
    await vi.advanceTimersByTimeAsync(TURN_POSITION_TIMEOUT_MS);
    expect((await first).clientPosition).toBeUndefined();
    finish(fix(40.7, -74.0, Date.now()));
    await vi.advanceTimersByTimeAsync(0);
    const second = await collectTurnPlace(vi.fn());

    expect(second.clientPosition).toBeDefined();
    expect(geo).toHaveBeenCalledTimes(1);
  });

  it('does not wait for a consent read that never answers', async () => {
    stubGeolocation((ok) => ok(fix(40.7, -74.0)));
    const stalled = vi.fn(() => new Promise<boolean>(() => undefined));

    const pending = collectTurnPlace(stalled);
    await vi.advanceTimersByTimeAsync(TURN_POSITION_TIMEOUT_MS);
    const out = await pending;

    expect(out.clientTimezone).toBe('America/New_York');
    expect(out.clientPosition).toBeUndefined();
  });

  it('gives the consent read and the device read one shared deadline', async () => {
    stubGeolocation(() => undefined); // never answers
    const slowConsent = vi.fn(
      () => new Promise<boolean>((resolve) => setTimeout(() => resolve(true), 3_000)),
    );

    let settled = false;
    const pending = collectTurnPlace(slowConsent).then((out) => {
      settled = true;
      return out;
    });
    await vi.advanceTimersByTimeAsync(TURN_POSITION_TIMEOUT_MS);

    // 3 s of consent plus a device that never answers: done at 4 s, not at 3 s + 4 s.
    expect(settled).toBe(true);
    expect((await pending).clientPosition).toBeUndefined();
  });

  it('uses a known consent at once and refreshes an old one in the background', async () => {
    setLocationConsentKnown(true);
    stubGeolocation((ok) => ok(fix(40.7, -74.0)));
    vi.setSystemTime(NOW + 11 * 60 * 1000);
    const stalled = vi.fn(() => new Promise<boolean>(() => undefined));

    const out = await collectTurnPlace(stalled);

    expect(out.clientPosition).toBeDefined(); // no wait for the stalled read
    expect(stalled).toHaveBeenCalledTimes(1);
  });

  it('a late consent "off" from the background refresh stops the next position', async () => {
    setLocationConsentKnown(true);
    stubGeolocation((ok) => ok(fix(40.7, -74.0, NOW + 11 * 60 * 1000)));
    vi.setSystemTime(NOW + 11 * 60 * 1000);

    await collectTurnPlace(vi.fn().mockResolvedValue(false));
    const next = await collectTurnPlace(vi.fn());

    expect(next.clientPosition).toBeUndefined();
  });

  it('drops the cached fix when consent is turned off', async () => {
    setLocationConsentKnown(true);
    stubGeolocation((ok) => ok(fix(40.7, -74.0)));
    await collectTurnPlace(vi.fn());

    setLocationConsentKnown(false);
    const out = await collectTurnPlace(vi.fn());

    expect(out.clientPosition).toBeUndefined();
  });
});

describe('sendChatMessage', () => {
  it('puts client_timezone and client_position in the form body', async () => {
    setLocationConsentKnown(true);
    stubGeolocation((ok) => ok(fix(40.7128, -74.006)));
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200 });
    vi.stubGlobal('fetch', fetchMock);

    await sendChatMessage({ message: 'where am I', sessionId: 's-1' });

    const [url, opts] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/chat\/stream$/);
    const body = new URLSearchParams(String(opts.body));
    expect(body.get('client_timezone')).toBe('America/New_York');
    expect(JSON.parse(body.get('client_position') as string).latitude).toBe(40.7128);
  });

  it('sends the time zone and no position with consent off', async () => {
    setLocationConsentKnown(false);
    stubGeolocation((ok) => ok(fix(40.7128, -74.006)));
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200 });
    vi.stubGlobal('fetch', fetchMock);

    await sendChatMessage({ message: 'hi', sessionId: 's-1' });

    const body = new URLSearchParams(String(fetchMock.mock.calls[0][1].body));
    expect(body.get('client_timezone')).toBe('America/New_York');
    expect(body.has('client_position')).toBe(false);
  });
});
