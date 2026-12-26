/**
 * The facts of one conversation (FRE-2011): the checks of its answers, as the server holds them.
 *
 * `enabled` is false until the first answer, and stays false when the server answers 404 (the switch is
 * off): then nothing of the facts check shows. A refresh comes from the `fact_check` event of the stream.
 * While a check runs, the hook asks again every few seconds, as a fallback for a missed event.
 */

'use client';

import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';

import { FactsApiError, getSessionFacts } from '@/lib/facts';
import type { FactCheck } from '@/lib/facts';

/** How often the hook asks again while a check runs, in milliseconds. */
const RUNNING_POLL_MS = 4_000;

export interface SessionFactsApi {
  sessionId: string;
  /** True once the server answered, with the switch on. */
  enabled: boolean;
  checks: FactCheck[];
  /** The text of the server when the limit of the day paused the checks. */
  paused: string | null;
  /** Ask the server again. */
  refresh: () => void;
}

/** Null outside a conversation: then no facts UI shows. */
export const FactsContext = createContext<SessionFactsApi | null>(null);

export function useFacts(): SessionFactsApi | null {
  return useContext(FactsContext);
}

/**
 * `api` is null until the server answered with the switch on. `refresh` always exists, so that the stream can
 * call it for the first `fact_check` event, before any answer came.
 */
export function useSessionFacts(sessionId: string | undefined): {
  api: SessionFactsApi | null;
  refresh: () => void;
} {
  const [state, setState] = useState<{ sessionId: string; checks: FactCheck[]; paused: string | null } | null>(null);
  const [tick, setTick] = useState(0);
  // A session with a 404 is off. The next refresh for the same session does not ask again.
  const offFor = useRef<string | null>(null);

  const refresh = useCallback(() => setTick((n) => n + 1), []);

  useEffect(() => {
    if (!sessionId || offFor.current === sessionId) return;
    let cancelled = false;
    getSessionFacts(sessionId)
      .then((facts) => {
        if (!cancelled) setState({ sessionId, checks: facts.checks, paused: facts.paused });
      })
      .catch((err: unknown) => {
        if (err instanceof FactsApiError && err.status === 404) offFor.current = sessionId;
        // Any other failure keeps what the person sees.
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, tick]);

  const running = state !== null && state.sessionId === sessionId && state.checks.some((c) => c.state === 'running');
  useEffect(() => {
    if (!running) return;
    const timer = setTimeout(refresh, RUNNING_POLL_MS);
    return () => clearTimeout(timer);
  }, [running, tick, refresh]);

  if (!sessionId || state === null || state.sessionId !== sessionId) return { api: null, refresh };
  return { api: { sessionId, enabled: true, checks: state.checks, paused: state.paused, refresh }, refresh };
}
