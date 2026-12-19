/**
 * FRE-1883 review: a stale consent PUT must not switch consent back on for the chat request.
 *
 * Toggle on (the PUT is in flight), toggle off, then the first PUT resolves. The module that
 * the chat request reads must still say "off".
 */

import { act, renderHook, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

const mockGetPref = vi.fn();
const mockUpdate = vi.fn();

vi.mock('@/lib/agui-client', () => ({
  getLocationPreference: (...a: unknown[]) => mockGetPref(...a),
  updateLocationPreference: (...a: unknown[]) => mockUpdate(...a),
}));

import { useLocation } from '@/hooks/useLocation';
import { collectTurnPlace, resetTurnPlaceForTests } from '@/lib/turn-place';

beforeEach(() => {
  resetTurnPlaceForTests();
  mockGetPref.mockReset();
  mockUpdate.mockReset();
  mockGetPref.mockResolvedValue({ feature_enabled: true, location_consent_enabled: false });
  const getCurrentPosition = vi.fn((ok: (p: unknown) => void) =>
    ok({ coords: { latitude: 40.7, longitude: -74.0, accuracy: 10 }, timestamp: Date.now() }),
  );
  vi.stubGlobal('navigator', { geolocation: { getCurrentPosition } });
});

describe('useLocation consent transitions', () => {
  it('a stale "on" response after a later "off" leaves consent off for the chat request', async () => {
    const { result } = renderHook(() => useLocation());
    await waitFor(() => expect(result.current.loading).toBe(false));

    let resolveFirst: (v: unknown) => void = () => undefined;
    mockUpdate.mockImplementationOnce(() => new Promise((resolve) => (resolveFirst = resolve)));
    mockUpdate.mockResolvedValueOnce({});

    let first!: Promise<void>;
    act(() => {
      first = result.current.setConsent(true); // generation 1, PUT in flight
    });
    await act(async () => {
      await result.current.setConsent(false); // generation 2
    });
    await act(async () => {
      resolveFirst({});
      await first;
    });

    const readConsent = vi.fn().mockResolvedValue(false);
    const out = await collectTurnPlace(readConsent);
    expect(out.clientPosition).toBeUndefined();
    // The module knows the answer (off): it did not need to ask the server.
    expect(readConsent).not.toHaveBeenCalled();
  });
});
