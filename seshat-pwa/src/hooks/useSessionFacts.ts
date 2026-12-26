/**
 * The facts of one conversation (FRE-2011): the checks of its answers, as the server holds them.
 *
 * `api` is null until the server answered with the switch on (`enabled: true`). With the switch off the answer
 * says `enabled: false` (or 404): then nothing of the facts check shows. The `fact_check` event of the stream
 * carries the whole check of one answer, and the newest event of an answer wins (`applyEvent`). While a check
 * runs, the hook also asks again every few seconds, as a fallback for a missed event.
 */

'use client';

import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';

import { FactsApiError, getSessionFacts, parseCheck, upsertCheck } from '@/lib/facts';
import type { FactCheck, Lookup } from '@/lib/facts';

/** How often the hook asks again while a check runs, in milliseconds. */
const RUNNING_POLL_MS = 4_000;

export interface SessionFactsApi {
  sessionId: string;
  /** True once the server answered, with the switch on. */
  enabled: boolean;
  checks: FactCheck[];
  /** The text for a pause (a limit of the day), or null. */
  paused: string | null;
  lookup: Lookup | null;
  /** Ask the server again. */
  refresh: () => void;
}

/** Null outside a conversation, or with the switch off: then no facts UI shows. */
export const FactsContext = createContext<SessionFactsApi | null>(null);

export function useFacts(): SessionFactsApi | null {
  return useContext(FactsContext);
}

interface State {
  sessionId: string;
  checks: FactCheck[];
  paused: string | null;
  lookup: Lookup | null;
}

/**
 * `api` is null until the server answered with the switch on. `refresh` and `applyEvent` always exist, so
 * that the stream can call them for the first `fact_check` event, before any answer came.
 */
export function useSessionFacts(sessionId: string | undefined): {
  api: SessionFactsApi | null;
  refresh: () => void;
  applyEvent: (value: unknown) => void;
} {
  const [state, setState] = useState<State | null>(null);
  const [tick, setTick] = useState(0);
  // A session with the switch off does not ask again.
  const offFor = useRef<string | null>(null);

  const refresh = useCallback(() => setTick((n) => n + 1), []);

  const applyEvent = useCallback(
    (value: unknown) => {
      const check = parseCheck(value);
      if (check === null || !sessionId || offFor.current === sessionId) return;
      setState((prev) =>
        prev !== null && prev.sessionId === sessionId
          ? { ...prev, checks: upsertCheck(prev.checks, check) }
          : { sessionId, checks: [check], paused: null, lookup: null },
      );
    },
    [sessionId],
  );

  useEffect(() => {
    if (!sessionId || offFor.current === sessionId) return;
    let cancelled = false;
    getSessionFacts(sessionId)
      .then((facts) => {
        if (cancelled) return;
        if (!facts.enabled) {
          offFor.current = sessionId;
          setState(null);
          return;
        }
        setState({ sessionId, checks: facts.checks, paused: facts.paused, lookup: facts.lookup });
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

  if (!sessionId || state === null || state.sessionId !== sessionId) return { api: null, refresh, applyEvent };
  return {
    api: { sessionId, enabled: true, checks: state.checks, paused: state.paused, lookup: state.lookup, refresh },
    refresh,
    applyEvent,
  };
}
