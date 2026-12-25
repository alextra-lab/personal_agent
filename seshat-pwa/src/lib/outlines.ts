/**
 * The living outline: types, the API client and the small pure helpers of the page (FRE-2004, stage 2).
 *
 * The server holds the outline (`/api/outlines`, src/personal_agent/service/outline_router.py). This file
 * keeps nothing: no localStorage, no sessionStorage, no IndexedDB and no Cache API. Every request is
 * `no-store`, and the service worker does not touch `/api/` (public/sw.js).
 */

import { SESHAT_API, authHeaders } from './agui-client';

export type EntryKind = 'entry' | 'question' | 'contradiction';
export type EntryState = 'active' | 'retired' | 'resolved';
export type Certainty = 'sure' | 'to_check';
export type Visibility = 'private' | 'group';

/** One entry, as the whole-outline route and the history give it. */
export interface OutlineEntry {
  id: string;
  n: number;
  kind: EntryKind;
  section: string;
  position: number;
  title: string;
  text: string;
  when_text: string;
  when_from: string | null;
  when_to: string | null;
  people: string[];
  places: string[];
  certainty: Certainty;
  state: EntryState;
  /** For a contradiction: the numbers of the two entries. */
  links: number[];
  version: number;
  created_at: string;
  updated_at: string;
}

/** One outline of the list. `mine` is false for the group outline of another person. */
export interface OutlineSummary {
  id: string;
  title: string;
  visibility: Visibility;
  mine: boolean;
  created_at: string;
  updated_at: string;
  entries: number;
  open_questions: number;
  open_contradictions: number;
}

export interface OutlineHead {
  id: string;
  title: string;
  visibility: Visibility;
  mine: boolean;
  created_at: string;
  updated_at: string;
}

export interface WholeOutline {
  outline: OutlineHead;
  /** The sections in order. */
  sections: string[];
  entries: OutlineEntry[];
  /** Pairs of entries that may disagree and that nobody answered yet (computed by the server). */
  possible?: { a: number; b: number }[];
}

/** The entry that a refused operation shows (the short form of the server). */
export interface CurrentEntry {
  n: number;
  v: number;
  title: string;
  kind?: EntryKind;
  state?: EntryState;
  section?: string;
  text?: string;
  when?: string;
  from?: string;
  to?: string;
  people?: string[];
  places?: string[];
  links?: number[];
  certainty?: Certainty;
}

export type OpResult =
  | { i: number; op: string; ok: true; n: number; v: number; changed: string[]; line: string }
  | {
      i: number;
      op: string;
      ok: false;
      code: string;
      message: string;
      current?: CurrentEntry;
    };

export interface ChangeResponse {
  applied: number;
  refused: number;
  results: OpResult[];
}

/** One operation that the owner sends. `reason` is added by `sendOps`. */
export type OutlineOp = Record<string, unknown> & { op: string };

export interface ChangeRecord {
  id: string;
  n: number;
  op: string;
  old: Record<string, unknown> | null;
  new: Record<string, unknown>;
  old_version: number | null;
  new_version: number;
  by: 'owner' | 'assistant';
  session_id: string | null;
  trace_id: string | null;
  reason: string;
  undoes: string | null;
  at: string;
}

/** Raised on a non-2xx answer. `code` is the code of the server when it sends one. */
export class OutlineApiError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(status: number, message: string, code: string | null = null) {
    super(message);
    this.name = 'OutlineApiError';
    this.status = status;
    this.code = code;
  }
}

const JSON_HEADERS = { 'Content-Type': 'application/json' };

async function fail(resp: Response): Promise<OutlineApiError> {
  let message = `The server answered ${resp.status}.`;
  let code: string | null = null;
  try {
    const body = (await resp.json()) as { detail?: unknown };
    const detail = body.detail;
    if (typeof detail === 'string') {
      message = detail;
    } else if (detail && typeof detail === 'object') {
      const d = detail as { code?: unknown; message?: unknown };
      if (typeof d.message === 'string') message = d.message;
      if (typeof d.code === 'string') code = d.code;
    }
  } catch {
    // not JSON: keep the generic text
  }
  return new OutlineApiError(resp.status, message, code);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const resp = await fetch(`${SESHAT_API}/api/outlines${path}`, {
    ...init,
    headers: { ...authHeaders(), ...(init.body ? JSON_HEADERS : {}) },
    cache: 'no-store',
  });
  if (!resp.ok) throw await fail(resp);
  return (await resp.json()) as T;
}

/** The list. `enabled` is false when the server switch is off. */
export async function listOutlines(): Promise<{ enabled: boolean; outlines: OutlineSummary[] }> {
  return request('');
}

export async function createOutline(title: string, visibility: Visibility = 'private'): Promise<OutlineHead> {
  return request('', { method: 'POST', body: JSON.stringify({ title, visibility }) });
}

export async function updateOutline(
  id: string,
  fields: { title?: string; visibility?: Visibility },
): Promise<OutlineHead> {
  return request(`/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(fields) });
}

export async function getOutline(id: string): Promise<WholeOutline> {
  return request(`/${encodeURIComponent(id)}`);
}

/** Send operations as the owner. Each one gets the reason `Changed in the app.` unless it has one. */
export async function sendOps(id: string, ops: OutlineOp[]): Promise<ChangeResponse> {
  const withReason = ops.map((op) => ({ reason: 'Changed in the app.', ...op }));
  return request(`/${encodeURIComponent(id)}/changes`, {
    method: 'POST',
    body: JSON.stringify({ ops: withReason }),
  });
}

export async function getHistory(id: string, n: number): Promise<ChangeRecord[]> {
  const body = await request<{ n: number; changes: ChangeRecord[] }>(
    `/${encodeURIComponent(id)}/entries/${n}/history`,
  );
  return body.changes;
}

export async function undoChange(id: string, changeId: string): Promise<OutlineEntry> {
  const body = await request<{ entry: OutlineEntry }>(
    `/${encodeURIComponent(id)}/changes/${encodeURIComponent(changeId)}/undo`,
    { method: 'POST' },
  );
  return body.entry;
}

/** Fetch the Markdown export as text. The caller saves it as a file. */
export async function fetchMarkdownExport(id: string): Promise<string> {
  const resp = await fetch(`${SESHAT_API}/api/outlines/${encodeURIComponent(id)}/export?format=md`, {
    headers: authHeaders(),
    cache: 'no-store',
  });
  if (!resp.ok) throw await fail(resp);
  return resp.text();
}

// ---------------------------------------------------------------------------
// Pure helpers
// ---------------------------------------------------------------------------

/** The first refused result of a response, or null when every operation was applied. */
export function firstRefusal(response: ChangeResponse): Extract<OpResult, { ok: false }> | null {
  for (const result of response.results) {
    if (!result.ok) return result;
  }
  return null;
}

/** Group the active entries by section, in the order of `sections`. Entries of kind `entry` only. */
export function entriesBySection(
  whole: WholeOutline,
  showRetired: boolean,
): { section: string; entries: OutlineEntry[] }[] {
  return whole.sections
    .map((section) => ({
      section,
      entries: whole.entries
        .filter(
          (e) =>
            e.kind === 'entry' &&
            e.section === section &&
            (showRetired ? e.state !== 'resolved' : e.state === 'active'),
        )
        .sort((a, b) => a.position - b.position || a.n - b.n),
    }))
    .filter((group) => group.entries.length > 0);
}

export function openQuestions(whole: WholeOutline): OutlineEntry[] {
  return whole.entries.filter((e) => e.kind === 'question' && e.state === 'active');
}

export function openContradictions(whole: WholeOutline): OutlineEntry[] {
  return whole.entries.filter((e) => e.kind === 'contradiction' && e.state === 'active');
}

/** The pairs that may disagree and wait for an answer. */
export function possiblePairs(whole: WholeOutline): { a: number; b: number }[] {
  return whole.possible ?? [];
}

/** The one-line date text of an entry: the words of the person, then the exact period when it differs. */
export function whenLabel(entry: Pick<OutlineEntry, 'when_text' | 'when_from' | 'when_to'>): string {
  const exact =
    entry.when_from && entry.when_to
      ? entry.when_from.slice(0, 4) === entry.when_to.slice(0, 4) &&
        entry.when_from.endsWith('-01-01') &&
        entry.when_to.endsWith('-12-31')
        ? entry.when_from.slice(0, 4)
        : `${entry.when_from} to ${entry.when_to}`
      : entry.when_from
        ? `from ${entry.when_from}`
        : entry.when_to
          ? `to ${entry.when_to}`
          : '';
  if (entry.when_text && exact && !entry.when_text.includes(exact)) return `${entry.when_text} (${exact})`;
  return entry.when_text || exact;
}

export interface EntryForm {
  section: string;
  title: string;
  text: string;
  when: string;
  from: string;
  to: string;
  people: string;
  places: string;
  toCheck: boolean;
}

export function entryToForm(entry: OutlineEntry): EntryForm {
  return {
    section: entry.section,
    title: entry.title,
    text: entry.text,
    when: entry.when_text,
    from: entry.when_from ?? '',
    to: entry.when_to ?? '',
    people: entry.people.join(', '),
    places: entry.places.join(', '),
    toCheck: entry.certainty === 'to_check',
  };
}

export const EMPTY_FORM: EntryForm = {
  section: '',
  title: '',
  text: '',
  when: '',
  from: '',
  to: '',
  people: '',
  places: '',
  toCheck: false,
};

function names(text: string): string[] {
  return text
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

/** The `add` operation of a filled form. Empty optional fields are left out. */
export function addOp(form: EntryForm): OutlineOp {
  const op: OutlineOp = { op: 'add', section: form.section.trim(), title: form.title.trim() };
  if (form.text.trim()) op.text = form.text.trim();
  if (form.when.trim()) op.when = form.when.trim();
  if (form.from.trim()) op.from = form.from.trim();
  if (form.to.trim()) op.to = form.to.trim();
  if (names(form.people).length) op.people = names(form.people);
  if (names(form.places).length) op.places = names(form.places);
  if (form.toCheck) op.certainty = 'to_check';
  return op;
}

/**
 * The operations that turn `before` into `after`: a `correct` for the changed fields, and a `move` when the
 * section changed (it follows the `correct`, so it sends the next version). An empty list means no change.
 */
export function editOps(entry: { n: number; version: number }, before: EntryForm, after: EntryForm): OutlineOp[] {
  const fields: Record<string, unknown> = {};
  if (before.title.trim() !== after.title.trim()) fields.title = after.title.trim();
  if (before.text.trim() !== after.text.trim()) fields.text = after.text.trim();
  if (before.when.trim() !== after.when.trim()) fields.when = after.when.trim();
  if (before.from.trim() !== after.from.trim()) fields.from = after.from.trim();
  if (before.to.trim() !== after.to.trim()) fields.to = after.to.trim();
  if (names(before.people).join('|') !== names(after.people).join('|')) fields.people = names(after.people);
  if (names(before.places).join('|') !== names(after.places).join('|')) fields.places = names(after.places);
  if (before.toCheck !== after.toCheck) fields.certainty = after.toCheck ? 'to_check' : 'sure';
  const ops: OutlineOp[] = [];
  let version = entry.version;
  if (Object.keys(fields).length > 0) {
    ops.push({ op: 'correct', n: entry.n, v: version, ...fields });
    version += 1;
  }
  if (before.section.trim() !== after.section.trim()) {
    ops.push({ op: 'move', n: entry.n, v: version, section: after.section.trim() });
  }
  return ops;
}

/** The operation that answers a possible contradiction: both can be true (stored as settled), or they disagree. */
export function answerPossibleOp(pair: { a: number; b: number }, bothTrue: boolean): OutlineOp {
  return bothTrue
    ? { op: 'contradict', a: pair.a, b: pair.b, text: 'Both can be true.', note: 'Both can be true.' }
    : { op: 'contradict', a: pair.a, b: pair.b, text: 'The two statements disagree.' };
}

/** The operations that answer a contradiction: close it, and retire the entry that is wrong. */
export function settleOps(
  contradiction: { n: number; version: number },
  keep: { n: number },
  wrong: { n: number; version: number },
  note: string,
): OutlineOp[] {
  return [
    {
      op: 'resolve',
      n: contradiction.n,
      v: contradiction.version,
      note: note.trim() || 'Settled in the app.',
      keep: keep.n,
    },
    { op: 'retire', n: wrong.n, v: wrong.version },
  ];
}

/** Save text as a file. Safari on iPhone can lose the blob when the URL is revoked at once. */
export function saveTextFile(text: string, filename: string, mime = 'text/markdown;charset=utf-8'): void {
  const url = URL.createObjectURL(new Blob([text], { type: mime }));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** A file name for the export: letters, digits, dot, dash. */
export function exportFileName(title: string): string {
  const stem = title.replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
  return `${stem || 'outline'}.md`;
}
