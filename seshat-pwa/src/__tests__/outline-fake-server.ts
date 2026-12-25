/**
 * A small fake of the outline routes for the tests of the outline page (FRE-2004, stage 2).
 *
 * It answers the routes of src/personal_agent/service/outline_router.py in the same shapes, and it keeps the
 * outline in memory. The rules are a short copy of the real ones: a stale version is refused with the
 * current entry, a retire hides an entry, a resolve closes a contradiction or a question. The real rules
 * are tested in tests/personal_agent/outline/ on the Python side. Invented data only.
 */

import { vi } from 'vitest';

import type { ChangeRecord, OutlineEntry, OutlineSummary, WholeOutline } from '@/lib/outlines';

export interface Call {
  method: string;
  path: string;
  body: unknown;
}

export interface FakeServer {
  whole: WholeOutline;
  calls: Call[];
  history: Map<number, ChangeRecord[]>;
  /** A function that runs before each change request, to make an entry stale. */
  beforeChange: (() => void) | null;
  exportText: string;
  enabled: boolean;
  summaries: OutlineSummary[];
}

export const OUTLINE_ID = '11111111-1111-4111-8111-111111111111';

export function entry(n: number, fields: Partial<OutlineEntry> = {}): OutlineEntry {
  return {
    id: `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`,
    n,
    kind: 'entry',
    section: 'Childhood',
    position: n,
    title: `Entry ${n}`,
    text: '',
    when_text: '',
    when_from: null,
    when_to: null,
    people: [],
    places: [],
    certainty: 'sure',
    state: 'active',
    links: [],
    version: 1,
    created_at: '2026-01-01T10:00:00Z',
    updated_at: '2026-01-01T10:00:00Z',
    ...fields,
  };
}

export function makeWhole(entries: OutlineEntry[], mine = true): WholeOutline {
  const sections: string[] = [];
  for (const e of entries) {
    if (e.kind === 'entry' && e.section && !sections.includes(e.section)) sections.push(e.section);
  }
  return {
    outline: {
      id: OUTLINE_ID,
      title: 'My life',
      visibility: mine ? 'private' : 'group',
      mine,
      created_at: '2026-01-01T10:00:00Z',
      updated_at: '2026-01-01T10:00:00Z',
    },
    sections,
    entries,
    possible: [],
  };
}

function view(e: OutlineEntry) {
  return {
    n: e.n,
    v: e.version,
    title: e.title,
    ...(e.text ? { text: e.text } : {}),
    ...(e.when_text ? { when: e.when_text } : {}),
    ...(e.section ? { section: e.section } : {}),
  };
}

function applyOp(server: FakeServer, raw: Record<string, unknown>, index: number) {
  const entries = server.whole.entries;
  const op = String(raw.op);
  if (op === 'add') {
    const n = Math.max(0, ...entries.map((e) => e.n)) + 1;
    const created = entry(n, {
      section: String(raw.section ?? ''),
      title: String(raw.title ?? ''),
      text: String(raw.text ?? ''),
      when_text: String(raw.when ?? ''),
      certainty: raw.certainty === 'to_check' ? 'to_check' : 'sure',
    });
    entries.push(created);
    if (created.section && !server.whole.sections.includes(created.section)) server.whole.sections.push(created.section);
    return { i: index, op, ok: true, n, v: 1, changed: ['added'], line: `#${n} added` };
  }
  if (op === 'contradict') {
    // The real server makes the contradiction entry; "Both can be true" (a note) stores it as settled.
    const n = Math.max(0, ...entries.map((e) => e.n)) + 1;
    const settled = typeof raw.note === 'string' && raw.note !== '';
    entries.push(
      entry(n, {
        kind: 'contradiction',
        section: '',
        title: String(raw.text ?? ''),
        text: String(raw.text ?? ''),
        links: [Number(raw.a), Number(raw.b)],
        state: settled ? 'resolved' : 'active',
      }),
    );
    server.whole.possible = (server.whole.possible ?? []).filter((p) => !(p.a === raw.a && p.b === raw.b));
    return { i: index, op, ok: true, n, v: 1, changed: ['added'], line: `#${n} contradiction` };
  }
  const target = entries.find((e) => e.n === raw.n);
  if (!target) return { i: index, op, ok: false, code: 'not_found', message: 'No such entry.' };
  if (target.version !== raw.v) {
    return {
      i: index,
      op,
      ok: false,
      code: 'stale_version',
      message: 'The entry changed.',
      current: view(target),
    };
  }
  const before = JSON.parse(JSON.stringify(target)) as OutlineEntry;
  if (op === 'correct') {
    if (raw.title !== undefined) target.title = String(raw.title);
    if (raw.text !== undefined) target.text = String(raw.text);
    if (raw.when !== undefined) target.when_text = String(raw.when);
    if (raw.certainty !== undefined) target.certainty = raw.certainty === 'to_check' ? 'to_check' : 'sure';
  } else if (op === 'move') {
    target.section = String(raw.section);
  } else if (op === 'retire') {
    target.state = 'retired';
  } else if (op === 'resolve') {
    target.state = 'resolved';
    target.text = `${target.text} Settled: ${String(raw.note)}.`.trim();
  }
  target.version += 1;
  const record: ChangeRecord = {
    id: `c-${target.n}-${target.version}`,
    n: target.n,
    op,
    old: before as unknown as Record<string, unknown>,
    new: { ...(target as unknown as Record<string, unknown>) },
    old_version: before.version,
    new_version: target.version,
    by: 'owner',
    session_id: null,
    trace_id: null,
    reason: String(raw.reason ?? ''),
    undoes: null,
    at: '2026-01-02T10:00:00Z',
  };
  server.history.set(target.n, [record, ...(server.history.get(target.n) ?? [])]);
  return { i: index, op, ok: true, n: target.n, v: target.version, changed: [op], line: `#${target.n} ${op}` };
}

/** Install the fake as `fetch`. Returns the server state, which the test can read and change. */
export function installFakeServer(entries: OutlineEntry[], mine = true): FakeServer {
  const server: FakeServer = {
    // A copy, so that one test never changes the entries of the next one.
    whole: makeWhole(JSON.parse(JSON.stringify(entries)) as OutlineEntry[], mine),
    calls: [],
    history: new Map(),
    beforeChange: null,
    exportText: '# My life\n',
    enabled: true,
    summaries: [],
  };
  const json = (body: unknown, status = 200) =>
    Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));

  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), 'http://localhost');
      const path = url.pathname + url.search;
      const method = init?.method ?? 'GET';
      const body = init?.body ? (JSON.parse(String(init.body)) as unknown) : undefined;
      server.calls.push({ method, path, body });
      if (path === '/api/outlines' && method === 'GET') return json({ enabled: server.enabled, outlines: server.summaries });
      if (path === '/api/outlines' && method === 'POST') {
        const { title } = body as { title: string };
        return json({ ...server.whole.outline, title }, 201);
      }
      if (path === `/api/outlines/${OUTLINE_ID}` && method === 'GET') return json(server.whole);
      if (path === `/api/outlines/${OUTLINE_ID}/changes` && method === 'POST') {
        server.beforeChange?.();
        server.beforeChange = null;
        const ops = (body as { ops: Record<string, unknown>[] }).ops;
        const results = ops.map((op, i) => applyOp(server, op, i));
        const applied = results.filter((r) => r.ok).length;
        return json({ applied, refused: results.length - applied, results });
      }
      const historyMatch = path.match(/\/entries\/(\d+)\/history$/);
      if (historyMatch && method === 'GET') {
        return json({ n: Number(historyMatch[1]), changes: server.history.get(Number(historyMatch[1])) ?? [] });
      }
      const undoMatch = path.match(/\/changes\/([^/]+)\/undo$/);
      if (undoMatch && method === 'POST') {
        for (const [n, list] of server.history) {
          const change = list.find((c) => c.id === undoMatch[1]);
          if (!change) continue;
          if (list[0].id !== change.id) {
            return json({ detail: { code: 'later_change', message: 'A later change exists.' } }, 409);
          }
          const target = server.whole.entries.find((e) => e.n === n)!;
          Object.assign(target, change.old, { version: target.version + 1 });
          return json({ entry: target });
        }
        return json({ detail: { code: 'not_found', message: 'No such change.' } }, 404);
      }
      if (path.includes('/export?format=md')) {
        return Promise.resolve(new Response(server.exportText, { status: 200 }));
      }
      return json({ detail: 'not found' }, 404);
    }),
  );
  return server;
}
