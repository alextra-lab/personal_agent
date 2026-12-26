/**
 * A small fake of the facts routes for the tests of the facts check (FRE-2011, FRE-2010).
 *
 * It answers in the shapes that `src/lib/facts.ts` documents, keeps the items in memory and records every
 * request. The real server is a separate build. Invented data only.
 */

import { vi } from 'vitest';

import type { FactItem, Lookup } from '@/lib/facts';

export interface FakeCall {
  method: string;
  path: string;
  body: unknown;
}

export interface FakeFacts {
  enabled: boolean;
  calls: FakeCall[];
  checks: { id: string; message_id: string; state: 'running' | 'done' | 'failed'; items: FactItem[] }[];
  /** Open items for the list of all conversations. */
  open: (FactItem & { session_id: string; session_title: string | null; message_id: string })[];
  lookup: Lookup;
  /** The answer of POST /check. */
  checkAnswer: FactItem | null;
  /** When set, POST /check answers this status with this message. */
  checkError: { status: number; message: string } | null;
}

export function item(id: string, fields: Partial<FactItem> = {}): FactItem {
  return {
    id,
    statement: `Statement ${id}`,
    quote: `quote ${id}`,
    start: null,
    end: null,
    verdict: 'wrong',
    found: `found ${id}`,
    sources: [{ title: `Source of ${id}`, url: `https://example.org/${id}`, site: 'example.org' }],
    decision: 'open',
    decided_at: null,
    correction: null,
    main: false,
    ...fields,
  };
}

export function makeFake(): FakeFacts {
  return { enabled: true, calls: [], checks: [], open: [], lookup: 'on', checkAnswer: null, checkError: null };
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

/** Replaces `fetch`. Any other URL answers 404, as an unmocked route would not be found. */
export function installFake(fake: FakeFacts): void {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url);
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as unknown) : null;
      if (!url.pathname.startsWith('/api/facts')) return json(404, {});
      fake.calls.push({ method, path: url.pathname + url.search, body });
      if (!fake.enabled) return json(404, { detail: 'not found' });

      const path = url.pathname.slice('/api/facts'.length);
      if (method === 'GET' && path === '') {
        return json(200, { checks: fake.checks.filter(() => true) });
      }
      if (method === 'GET' && path === '/open') {
        const sessions: Record<string, number> = {};
        for (const i of fake.open) {
          if (i.decision === 'open') sessions[i.session_id] = (sessions[i.session_id] ?? 0) + 1;
        }
        return json(200, {
          items: fake.open,
          sessions: Object.entries(sessions).map(([session_id, open]) => ({ session_id, open })),
        });
      }
      if (method === 'GET' && path === '/settings') return json(200, { lookup: fake.lookup });
      if (method === 'PUT' && path === '/settings') {
        fake.lookup = (body as { lookup: Lookup }).lookup;
        return json(200, { lookup: fake.lookup });
      }
      if (method === 'POST' && path === '/check') {
        if (fake.checkError) return json(fake.checkError.status, { detail: fake.checkError.message });
        return json(200, fake.checkAnswer);
      }
      const m = path.match(/^\/items\/([^/]+)\/decision$/);
      if (method === 'POST' && m) {
        const { decision, correction } = body as { decision: FactItem['decision']; correction?: string };
        const all = [...fake.checks.flatMap((c) => c.items), ...fake.open];
        const found = all.find((i) => i.id === m[1]);
        if (!found) return json(404, { detail: 'no such item' });
        found.decision = decision;
        found.correction = decision === 'corrected' ? (correction ?? found.found) : null;
        return json(200, found);
      }
      return json(404, {});
    }),
  );
}
