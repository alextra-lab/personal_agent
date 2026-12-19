/**
 * The place of one chat turn (FRE-1883).
 *
 * Every chat request carries the browser's IANA time zone. It is not a position and needs
 * no consent. With location consent on, the request also carries the device position, so
 * Seshat knows where the conversation takes place.
 *
 * A turn must not wait for the GPS. The module keeps the last fix and reuses it while it is
 * less than TURN_POSITION_MAX_AGE_MS old. A new fix is asked for only after that, with a short
 * timeout, and a failure sends no position.
 *
 * The server checks consent too and drops a position when consent is off. This module is the
 * first gate: it never reads the device without consent, and a consent change during a pending
 * read cancels the send (generation guard, as in useLocation).
 */

/** A fix younger than this is reused, so a turn does not wait for the device. */
export const TURN_POSITION_MAX_AGE_MS = 10 * 60 * 1000;

/** How long a turn waits for a new fix before it goes without a position. */
export const TURN_POSITION_TIMEOUT_MS = 4_000;

/** How long the consent answer is trusted before the server is asked again. */
const CONSENT_TTL_MS = 10 * 60 * 1000;

export interface TurnPlaceFields {
  /** Browser IANA time zone. Always present. */
  clientTimezone: string;
  /** JSON `{latitude, longitude, accuracy_m, captured_at}`. Present only with consent on. */
  clientPosition?: string;
}

interface CachedFix {
  latitude: number;
  longitude: number;
  accuracy: number;
  /** Epoch ms of the fix, as the device reports it. */
  timestamp: number;
}

let generation = 0;
let consent: { value: boolean; at: number } | null = null;
let lastFix: CachedFix | null = null;

/** Resolve the browser's IANA timezone, falling back to UTC. */
export function browserTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

/**
 * Tell this module the current consent. Every call is a consent transition: it bumps the
 * generation, so a device read that began before it cannot send its position. Turning consent
 * off also drops the cached fix.
 */
export function setLocationConsentKnown(value: boolean): void {
  generation += 1;
  consent = { value, at: Date.now() };
  if (!value) lastFix = null;
}

/** Reset the module state. For tests. */
export function resetTurnPlaceForTests(): void {
  generation = 0;
  consent = null;
  lastFix = null;
}

function readDevice(): Promise<GeolocationPosition> {
  return new Promise((resolve, reject) => {
    navigator.geolocation.getCurrentPosition(resolve, reject, {
      enableHighAccuracy: false,
      timeout: TURN_POSITION_TIMEOUT_MS,
      // The browser may answer from its own cache too.
      maximumAge: TURN_POSITION_MAX_AGE_MS,
    });
  });
}

function serialize(fix: CachedFix): string {
  return JSON.stringify({
    latitude: fix.latitude,
    longitude: fix.longitude,
    accuracy_m: fix.accuracy,
    captured_at: new Date(fix.timestamp).toISOString(),
  });
}

/**
 * Collect the place fields for one chat request. It never throws and never blocks a turn for
 * longer than TURN_POSITION_TIMEOUT_MS.
 *
 * @param readConsent - Asks the server for the user's location consent. Called when the answer
 *   is not known or is older than ten minutes. A failure counts as consent off.
 */
export async function collectTurnPlace(
  readConsent: () => Promise<boolean>,
): Promise<TurnPlaceFields> {
  const fields: TurnPlaceFields = { clientTimezone: browserTimezone() };
  const started = generation;
  try {
    if (typeof navigator === 'undefined' || !navigator.geolocation) return fields;

    if (consent === null || Date.now() - consent.at > CONSENT_TTL_MS) {
      const value = await readConsent().catch(() => false);
      // A consent change while we asked wins over our answer.
      if (generation !== started) return fields;
      consent = { value, at: Date.now() };
    }
    if (!consent.value) return fields;

    if (lastFix && Date.now() - lastFix.timestamp < TURN_POSITION_MAX_AGE_MS) {
      fields.clientPosition = serialize(lastFix);
      return fields;
    }

    // The Geolocation timeout does not count a permission prompt (iOS can show one again), so
    // the turn has its own timer. A fix that arrives after it fills the cache for the next turn.
    const device = readDevice().then((position) => {
      // Consent was withdrawn (or changed) while the device acquired the fix: keep nothing.
      if (generation !== started) return null;
      lastFix = {
        latitude: position.coords.latitude,
        longitude: position.coords.longitude,
        accuracy: position.coords.accuracy,
        timestamp: position.timestamp,
      };
      return lastFix;
    });
    device.catch(() => undefined);
    let timer: ReturnType<typeof setTimeout> | undefined;
    const giveUp = new Promise<null>((resolve) => {
      timer = setTimeout(() => resolve(null), TURN_POSITION_TIMEOUT_MS);
    });
    const fixed = await Promise.race([device, giveUp]).finally(() => clearTimeout(timer));
    if (fixed && generation === started) fields.clientPosition = serialize(fixed);
  } catch {
    // Denied, timed out or unavailable: the turn goes without a position.
  }
  return fields;
}
