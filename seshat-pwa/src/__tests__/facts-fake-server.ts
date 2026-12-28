/**
 * A small fake of the facts routes for the tests of the facts check (FRE-2011, FRE-2010).
 *
 * It answers in the shapes of the server PR of FRE-2011 (see `src/lib/facts.ts`), keeps the items in memory and
 * records every request. The real server is a separate build. Invented data only.
 */

import { vi } from 'vitest';

import type { FactItem, Lookup } from '@/lib/facts';

export interface FakeCall {
  method: string;
  path: string;
  body: unknown;
}

export interface FakeCheck {
  id: string;
  message_id: string;
  state: 'running' | 'done' | 'failed';
  reason?: string;
  items: FactItem[];
  /** FRE-2031: statements that wait for a round. */
  pending?: number;
  listed?: number;
  rounds?: number;
}

export interface FakeFacts {
  enabled: boolean;
  calls: FakeCall[];
  checks: FakeCheck[];
  /** Open items for the list of all conversations, with the conversation of each. */
  open: { session_id: string; checks: FakeCheck[] }[];
  lookup: Lookup;
  paused: string | null;
  /** The item that POST /check adds to the check of the answer (origin ask). */
  checkAnswer: FactItem | null;
  /** The number of GET lists that still answer `running` after POST /check. */
  runningPolls: number;
  /** When set, POST /check answers this status with this detail. */
  checkError: { status: number; detail: unknown } | null;
  /** When true, POST /check answers 409 private_text until the body has confirm_private: true. */
  privateText: boolean;
  /** When set, POST decision answers this status with this detail. */
  decisionError: { status: number; detail: unknown } | null;
  /** Titles of the conversations, for GET /api/v1/sessions. */
  titles: Record<string, string>;
  /** Answers without a finished check (FRE-2017), and the highest cost of checking them. */
  unchecked: { count: number; max_usd: number };
  /** The run of "Check this conversation": the progress, or null. Each GET list advances an active run by one answer. */
  run: { total: number; done: number; stopped: string | null; active: boolean } | null;
  /** When set, POST /conversation answers this status with this detail. */
  conversationError: { status: number; detail: unknown } | null;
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
    relevance: null,
    round: null,
    origin: 'auto',
    ...fields,
  };
}

export function makeFake(): FakeFacts {
  return {
    enabled: true,
    calls: [],
    checks: [],
    open: [],
    lookup: 'on',
    paused: null,
    checkAnswer: null,
    runningPolls: 0,
    checkError: null,
    privateText: false,
    decisionError: null,
    titles: {},
    unchecked: { count: 0, max_usd: 0 },
    run: null,
    conversationError: null,
  };
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function wire(c: FakeCheck, sessionId = 's1') {
  return { session_id: sessionId, reason: '', searches: 1, icon: null, open_count: 0, pending: 0, listed: 0, rounds: 0, ...c };
}

/** Replaces `fetch`. Any other URL answers 404, as an unmocked route would not be found. */
export function installFake(fake: FakeFacts): void {
  let polls = 0;
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url);
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as unknown) : null;
      if (url.pathname === '/api/v1/sessions' && method === 'GET') {
        return json(
          200,
          Object.entries(fake.titles).map(([session_id, title]) => ({ session_id, title, turn_count: 1 })),
        );
      }
      if (!url.pathname.startsWith('/api/facts')) return json(404, {});
      fake.calls.push({ method, path: url.pathname + url.search, body });
      const path = url.pathname.slice('/api/facts'.length);
      const limits = { searches_per_answer: 12, daily_usd: null, spent_usd: 0, paused: fake.paused };
      if (!fake.enabled) {
        if (method === 'GET' && path === '') return json(200, { enabled: false, lookup: 'off', limits: null, checks: [] });
        if (method === 'GET' && path === '/open') return json(200, { enabled: false, lookup: 'off', limits: null, total_open: 0, sessions: [] });
        if (method === 'GET' && path === '/settings') return json(200, { enabled: false, lookup: 'off', options: [] });
        return json(404, { detail: 'not found' });
      }

      if (method === 'GET' && path === '') {
        let checks = fake.checks;
        if (polls > 0) {
          polls -= 1;
          checks = checks.map((c) => ({ ...c, state: 'running' as const }));
        }
        if (fake.run?.active) {
          fake.run = { ...fake.run, done: fake.run.done + 1 };
          fake.run.active = fake.run.done < fake.run.total;
          fake.unchecked = { ...fake.unchecked, count: Math.max(0, fake.unchecked.count - 1) };
        }
        return json(200, {
          enabled: true,
          lookup: fake.lookup,
          limits,
          checks: checks.map((c) => wire(c)),
          unchecked: fake.unchecked,
          run: fake.run,
        });
      }
      if (method === 'GET' && path === '/open') {
        const sessions = fake.open.map((s) => ({
          session_id: s.session_id,
          open_count: s.checks.flatMap((c) => c.items).filter((i) => i.decision === 'open' && (i.verdict === 'wrong' || i.verdict === 'values_differ')).length,
          checks: s.checks.map((c) => wire(c, s.session_id)),
        }));
        return json(200, { enabled: true, lookup: fake.lookup, limits, total_open: sessions.reduce((n, s) => n + s.open_count, 0), sessions });
      }
      if (method === 'GET' && path === '/settings') {
        return json(200, { enabled: true, lookup: fake.lookup, options: ['on', 'on_demand', 'off'] });
      }
      if (method === 'POST' && path === '/settings') {
        fake.lookup = (body as { lookup: Lookup }).lookup;
        return json(200, { enabled: true, lookup: fake.lookup, options: ['on', 'on_demand', 'off'] });
      }
      if (method === 'POST' && path === '/conversation') {
        if (fake.conversationError) return json(fake.conversationError.status, { detail: fake.conversationError.detail });
        fake.run = { total: fake.unchecked.count, done: 0, stopped: null, active: true };
        return json(202, { run: fake.run, unchecked: fake.unchecked });
      }
      if (method === 'POST' && path === '/check') {
        if (fake.checkError) return json(fake.checkError.status, { detail: fake.checkError.detail });
        const { message_id, confirm_private } = body as { message_id: string; confirm_private?: boolean };
        if (fake.privateText && confirm_private !== true) {
          return json(409, { detail: { code: 'private_text', message: 'Looks private.' } });
        }
        let check = fake.checks.find((c) => c.message_id === message_id);
        if (!check) {
          check = { id: `chk-${message_id}`, message_id, state: 'done', items: [] };
          fake.checks.push(check);
        }
        if (fake.checkAnswer) check.items.push(fake.checkAnswer);
        polls = fake.runningPolls;
        return json(202, { check: wire({ ...check, state: 'running' }) });
      }
      const m = path.match(/^\/items\/([^/]+)\/decision$/);
      if (method === 'POST' && m) {
        if (fake.decisionError) return json(fake.decisionError.status, { detail: fake.decisionError.detail });
        const { decision, correction } = body as { decision: FactItem['decision']; correction: string | null };
        const all = [...fake.checks.flatMap((c) => c.items), ...fake.open.flatMap((s) => s.checks.flatMap((c) => c.items))];
        const found = all.find((i) => i.id === m[1]);
        if (!found) return json(404, { detail: 'Item not found' });
        if (decision === 'corrected' && !correction) {
          return json(422, { detail: { code: 'correction_needed', message: 'A correction text is needed.' } });
        }
        found.decision = decision;
        found.correction = decision === 'corrected' ? correction : null;
        return json(200, { item: found });
      }
      return json(404, {});
    }),
  );
}
